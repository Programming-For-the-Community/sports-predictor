"""
Coach/ranking enrichment for ingest/handler.py's game writes. No injury
or depth-chart equivalent exists for college football, so enrich_games
below only attaches coach info and current AP rank on top of what
attach_venue_indoor already provides.

CFBD's /coaches and /rankings responses key teams by school name, not a
numeric id, while /games only has numeric home_id/away_id --
ncaafb_team_cache.get_cached_teams' season-scoped /teams list bridges
the two (school name <-> id) for both lookups below. The lookup builders
and coach cache themselves live in library/storage/ncaafb_coach_cache.py;
this module keeps only the per-week orchestration.
"""
import logging

from library.http.cfbd import CFBDClient
from library.storage.ncaafb_coach_cache import coach_lookup_by_school, get_cached_coaches, rank_lookup_by_school
from library.storage.ncaafb_rankings import save_season_rankings, week_rankings
from library.storage.ncaafb_team_cache import attach_venue_indoor, get_cached_teams, teams_by_id

logger = logging.getLogger("ncaafb-ingest")


def _week_rank_by_school(season: int, week: int, client: CFBDClient, s3, bucket: str) -> dict[str, int]:
    """{school: AP rank} for `week`, from one season-wide /rankings call that
    is also saved to S3 whole."""
    try:
        season_rankings = client.get_rankings(season)
    except Exception:
        logger.exception("Failed fetching rankings for season %s -- rank fields will be omitted", season)
        return {}
    if season_rankings:
        try:
            save_season_rankings(s3, bucket, season, season_rankings)
        except Exception:
            logger.exception("Failed saving season %s rankings to S3", season)
    return rank_lookup_by_school(week_rankings(season_rankings, week))


def enrich_games(games: list[dict], season: int, week: int, client: CFBDClient, s3, bucket: str) -> None:
    """Attaches venue_indoor, home_coach/away_coach, and
    home_current_rank/away_current_rank to each game dict in place,
    before that week's games are written to S3. Best-effort: a
    coach/ranking fetch failure is logged and those fields are simply
    omitted.

    Rankings are fetched fresh every call -- one bulk call for the whole
    season, saved to S3 (library.storage.ncaafb_rankings) for the season
    projection's committee rankings, with this week's AP poll taken from
    it -- while teams and coaches use the season-scoped cache."""
    try:
        attach_venue_indoor(games, season, client, s3, bucket)
    except Exception:
        logger.exception("Failed fetching season teams for %s -- venue_indoor will be omitted", season)

    try:
        by_id = teams_by_id(get_cached_teams(s3, bucket, client, season))
    except Exception:
        logger.exception("Failed fetching season teams for %s -- coach/rank fields will be omitted", season)
        by_id = {}

    try:
        coach_by_school = coach_lookup_by_school(get_cached_coaches(s3, bucket, client, season), season)
    except Exception:
        logger.exception("Failed fetching season coaches for %s -- coach fields will be omitted", season)
        coach_by_school = {}

    rank_by_school = _week_rank_by_school(season, week, client, s3, bucket)

    for game in games:
        home_id = str(game["homeId"]) if game.get("homeId") is not None else None
        away_id = str(game["awayId"]) if game.get("awayId") is not None else None
        home_school = by_id.get(home_id, {}).get("school") if home_id else None
        away_school = by_id.get(away_id, {}).get("school") if away_id else None

        # A finished game keeps the pre-game coach record already on file
        # (see library.normalize.pregame); today's record includes its result.
        if not game.get("completed"):
            game["home_coach"] = coach_by_school.get(home_school)
            game["away_coach"] = coach_by_school.get(away_school)
        game["home_current_rank"] = rank_by_school.get(home_school)
        game["away_current_rank"] = rank_by_school.get(away_school)
