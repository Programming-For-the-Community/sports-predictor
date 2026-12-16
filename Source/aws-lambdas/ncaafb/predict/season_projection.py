"""
Builds the season projection (standings, bowl/CFP/championship
probabilities) that Terraform/scheduler-ncaafb-season-projection.tf's
weekly EventBridge Scheduler invoke writes to S3 for GET /ncaafb/season.
Team outcomes only -- no player-prop leaderboard here.

Pulls this season's data once via FeatureStorage, derives Elo ratings and
each team's conference/record/scoring/strength-of-schedule snapshot
(_season_standings_inputs), and runs season_simulation's Monte Carlo
logic with a ranking-model-backed score_teams callable
(_batch_score_teams).
"""
import logging
from collections import Counter
from datetime import UTC, datetime, timezone

import event_prediction
import season_simulation

from library.features.elo import sport_elo_ratings
from library.serving import bracket_projection, model_loader, season_projection_common
from library.serving.bracket_simulation import BracketSimulation, RealPostseason, elo_rules, seeded_rounds
from library.serving.common import enrich_bracket_team_names, enrich_team_standings
from library.serving.ncaafb_reads import _actual_result, _home_and_away
from library.storage.feature_storage import FeatureStorage
from library.storage.ncaafb_rankings import latest_committee_ranks, season_rankings_key
from library.storage.season_projections import season_projection_key

logger = logging.getLogger("ncaafb-predict")

SPORT = "ncaafb"
RANKING_MODEL_NAME = "national-ranking"
POSTSEASON = "postseason"


def _current_season_events(storage: FeatureStorage) -> tuple[list[dict], list[dict], list[dict], int | None]:
    return season_projection_common.current_season_events(storage, SPORT, lambda _event: True)


_record_game_result = season_projection_common.record_game_result_with_ties


def _completed_game_records(completed: list[dict]) -> tuple[dict, dict, dict, dict, dict, dict, dict]:
    """(wins, losses, ties, point_differential, team_last_completed_date,
    team_conference, completed_by_team) derived from this season's own
    completed games -- team_conference comes from each event's own
    home_conference/away_conference."""
    wins: dict[str, int] = {}
    losses: dict[str, int] = {}
    ties: dict[str, int] = {}
    point_differential: dict[str, int] = {}
    team_last_completed_date: dict[str, str] = {}
    team_conference: dict[str, str] = {}
    completed_by_team: dict[str, list[dict]] = {}
    for event in completed:
        home_away = _home_and_away(event)
        if home_away is None:
            continue
        home_id, away_id = home_away
        if event.get("home_conference"):
            team_conference[home_id] = event["home_conference"]
        if event.get("away_conference"):
            team_conference[away_id] = event["away_conference"]
        completed_by_team.setdefault(home_id, []).append(event)
        completed_by_team.setdefault(away_id, []).append(event)

        for entity_id, opponent_id in (home_away, home_away[::-1]):
            _record_game_result(event, entity_id, opponent_id, wins, losses, ties, point_differential, team_last_completed_date)

    for team_events in completed_by_team.values():
        team_events.sort(key=lambda e: e.get("event_date", ""), reverse=True)

    return wins, losses, ties, point_differential, team_last_completed_date, team_conference, completed_by_team


_team_rolling_stats = season_projection_common.team_rolling_stats


def _remaining_game_inputs(
    scheduled: list[dict], team_conference: dict[str, str],
) -> tuple[list[tuple[str, str]], dict[str, str]]:
    """(remaining_games, team_next_event) from this season's own
    still-scheduled games, earliest first -- mutates team_conference in
    place with any scheduled-only team not already known from a completed
    game. remaining_games only keeps a regular-season pairing when both
    sides have a known conference (excludes FCS buy games)."""
    scheduled_sorted = sorted(scheduled, key=lambda e: e.get("event_date", ""))
    remaining_games = []
    team_next_event: dict[str, str] = {}
    for event in scheduled_sorted:
        home_away = _home_and_away(event)
        if home_away is None:
            continue
        home_id, away_id = home_away
        if event.get("home_conference"):
            team_conference.setdefault(home_id, event["home_conference"])
        if event.get("away_conference"):
            team_conference.setdefault(away_id, event["away_conference"])
        if event.get("season_type") != POSTSEASON and home_id in team_conference and away_id in team_conference:
            remaining_games.append((home_id, away_id))
        team_next_event.setdefault(home_id, event["event_key"])
        team_next_event.setdefault(away_id, event["event_key"])
    return remaining_games, team_next_event


def _title_games(events: list[dict], team_conference: dict[str, str]) -> dict[str, tuple[str, ...]]:
    """Each conference's title game: (winner,) once played, else its two teams."""
    games = {}
    for event in events:
        home_away = _home_and_away(event) if event.get("conference_title_game") else None
        if home_away is None:
            continue
        result = _actual_result(event) if event.get("status") == "completed" else None
        if result is None:
            teams = home_away
        else:
            winner = home_away[0] if result["home_won"] else home_away[1]
            teams = (winner,)
        games[team_conference.get(home_away[0])] = teams
    return games


def _committee_ranks(raw_bucket, season: int | None) -> dict[str, int]:
    """The CFP committee's latest ranking this season, from the rankings
    NCAAFB ingest saves; empty before its first release or without
    raw_bucket."""
    if raw_bucket is None or season is None:
        return {}
    try:
        rankings = raw_bucket.get_json_or_none(season_rankings_key(season))
    except Exception:
        logger.exception("Couldn't read season %s rankings -- CFP field selection uses the model alone", season)
        return {}
    return latest_committee_ranks(rankings or [])


def _season_standings_inputs(storage: FeatureStorage, raw_bucket=None) -> dict:
    """Fetches this season's completed+scheduled events once and derives
    everything simulate_season and the ranking feature rows need."""
    scheduled, all_completed, completed, current_season = _current_season_events(storage)
    wins, losses, ties, point_differential, team_last_completed_date, team_conference, completed_by_team = (
        _completed_game_records(completed)
    )
    pre_game_ratings, current_ratings = sport_elo_ratings("ncaafb", all_completed, as_of_season=current_season)
    avg_points_scored, avg_points_allowed, win_streak, strength_of_schedule = _team_rolling_stats(
        completed_by_team, pre_game_ratings,
    )
    remaining_games, team_next_event = _remaining_game_inputs(scheduled, team_conference)

    return {
        "current_season": current_season,
        "completed_event_keys": {e["event_key"] for e in completed},
        "wins": wins,
        "losses": losses,
        "ties": ties,
        "point_differential": point_differential,
        "current_ratings": current_ratings,
        "team_conference": team_conference,
        "remaining_games": remaining_games,
        "title_games": _title_games(scheduled + completed, team_conference),
        "team_next_event": team_next_event,
        "team_last_completed_date": team_last_completed_date,
        "real_current_rank": _real_current_ranks(completed + scheduled),
        "committee_rank": _committee_ranks(raw_bucket, current_season),
        "games_remaining": Counter(team_id for pair in remaining_games for team_id in pair),
        "avg_points_scored": avg_points_scored,
        "avg_points_allowed": avg_points_allowed,
        "win_streak": win_streak,
        "strength_of_schedule": strength_of_schedule,
    }


def _ranking_feature_row(team_id: str, wins: dict, losses: dict, ratings: dict, season_inputs: dict) -> dict:
    """One team-week row for the ranking model, matching
    build_team_week_features' column set. wins/losses/elo/games_played
    are this Monte Carlo iteration's simulated values; avg_points_scored/
    allowed, win_streak, and strength_of_schedule stay at today's real
    season-to-date value (simulate_season never generates real scores to
    derive them from)."""
    games_played = wins.get(team_id, 0) + losses.get(team_id, 0)
    return {
        "elo": ratings.get(team_id),
        "wins": wins.get(team_id, 0),
        "losses": losses.get(team_id, 0),
        "games_played": games_played,
        "avg_points_scored": season_inputs["avg_points_scored"].get(team_id),
        "avg_points_allowed": season_inputs["avg_points_allowed"].get(team_id),
        "win_streak": season_inputs["win_streak"].get(team_id, 0),
        "strength_of_schedule": season_inputs["strength_of_schedule"].get(team_id),
        "week": season_inputs["current_season"],
    }


def _batch_score_teams(estimator, model_card: dict, teams: list[str], season_inputs: dict, wins: dict, losses: dict, ratings: dict) -> dict[str, float]:
    """Scores every team in one batched adapter.predict call (not one call per team)."""
    return season_projection_common.score_rows(
        estimator, model_card,
        {team_id: _ranking_feature_row(team_id, wins, losses, ratings, season_inputs) for team_id in teams},
    )


def _current_model_scores(estimator, model_card: dict, teams: list[str], season_inputs: dict) -> dict[str, float]:
    """Today's actual (not simulated) ranking-model score per team --
    the SAME model/feature row simulate_season's own score_teams callable
    uses to pick each simulated season's CFP field, scored once against
    real current wins/losses/ratings instead of a simulated future. Lower
    is better (see _batch_score_teams). Used both by _model_rankings
    (below, for the standings table's model_rank column) and by
    _bracket_payload (for real bracket seeding)."""
    return _batch_score_teams(
        estimator, model_card, teams, season_inputs,
        season_inputs["wins"], season_inputs["losses"], season_inputs["current_ratings"],
    )


def _selection_score_teams(score_teams, season_inputs: dict):
    """score_teams for picking and seeding the CFP field. Once the committee
    has ranked teams, a team's score is its committee rank (an unranked team
    just below the last ranked one, or the model's own score if that is
    lower) moved by the change in its model score from today's record to the
    one being scored -- so once no games are left, the committee's order."""
    committee = season_inputs["committee_rank"]
    if not committee:
        return score_teams
    today = score_teams(season_inputs["wins"], season_inputs["losses"], season_inputs["current_ratings"])
    unranked = max(committee.values()) + 1
    base = {team: committee.get(team, max(score, unranked)) for team, score in today.items()}

    def score(wins: dict, losses: dict, ratings: dict) -> dict[str, float]:
        return {team: base[team] + value - today[team] for team, value in score_teams(wins, losses, ratings).items()}

    return score


def _model_rankings(estimator, model_card: dict, teams: list[str], season_inputs: dict) -> dict[str, int]:
    """The national-ranking model's own opinion of today's ranking --
    rank is each team's 1-based position once sorted by
    _current_model_scores, not limited to the top 25, standings itself
    displays whatever's meaningful per row. Shown alongside the real
    polled rank (_real_current_ranks) for comparison, not in place of
    it."""
    return season_projection_common.rank_by_score(teams, _current_model_scores(estimator, model_card, teams, season_inputs))


def _real_current_ranks(events: list[dict]) -> dict[str, int]:
    """Each team's real current national ranking -- CFBD's own weekly
    poll, stamped onto a game's home_current_rank/away_current_rank at
    ingest time (see ingest/enrichment.py), not computed here. The most
    recently dated event carrying a rank wins per team; a team with no
    ranked game this season is simply absent (unranked, not an error)."""
    latest: dict[str, tuple[str, int]] = {}
    for event in events:
        home_away = _home_and_away(event)
        if home_away is None:
            continue
        home_id, away_id = home_away
        event_date = event.get("event_date", "")
        for team_id, rank in ((home_id, event.get("home_current_rank")), (away_id, event.get("away_current_rank"))):
            if rank is None:
                continue
            if team_id not in latest or event_date > latest[team_id][0]:
                latest[team_id] = (event_date, rank)
    return {team_id: rank for team_id, (_, rank) in latest.items()}


CFP_GROUP = "College Football Playoff"
TITLE_COLUMN = "Title"


def _round_odds_columns(fmt: season_simulation.CfpFormat) -> list[tuple[str, str | None]]:
    short = {"Second Round": "2nd round", "National Championship": "Final"}
    return [(short.get(name, name), name) for name in fmt.round_names[1:]] + [(TITLE_COLUMN, None)]


def _real_cfp_field(events: list[dict], projected: list[str], ranks: dict[str, int]) -> list[str] | None:
    """The real field's seeds, best first, once every first-round game is
    set -- the number of seeds says how big the field is. A bye seed not yet
    in a game is filled by `ranks` (the committee's, else the AP poll), then
    the projected order."""
    by_seed = _seeded_teams(events)
    if not by_seed:
        return None
    size = max(by_seed)
    fmt = _format_for_size(size)
    if fmt is None or any(seed not in by_seed for seed in range(fmt.byes + 1, size + 1)):
        return None
    taken = set(by_seed.values())
    order = {team: i for i, team in enumerate(projected)}
    byes = sorted(
        {*projected, *ranks} - taken, key=lambda t: (ranks.get(t, float("inf")), order.get(t, float("inf"))),
    )
    for seed in range(1, fmt.byes + 1):
        if seed not in by_seed:
            if not byes:
                return None
            by_seed[seed] = byes.pop(0)
    return [by_seed[seed] for seed in range(1, size + 1)]


def _seeded_teams(events: list[dict]) -> dict[int, str]:
    """Each seed already placed in a game, by seed number."""
    by_seed: dict[int, str] = {}
    for event in events:
        home_away = _home_and_away(event)
        if home_away is None:
            continue
        for team, seed in zip(home_away, (event.get("home_seed"), event.get("away_seed"))):
            if seed is not None:
                by_seed[int(seed)] = team
    return by_seed


def _format_for_size(size: int) -> season_simulation.CfpFormat | None:
    return next((fmt for fmt in season_simulation.CFP_FORMATS.values() if fmt.size == size), None)


def _bracket_payload(
    storage: FeatureStorage, s3, predictions_table, season_inputs: dict,
    estimator, model_card: dict, teams: list[str], simulation: dict[str, dict],
) -> dict | None:
    """The CFP bracket as one simulated run -- see library.serving.
    bracket_simulation. Once the real field is out, its own seeds. Before
    that, seeds from the season simulation's projected end-of-year wins
    while the regular season still has games left, else real wins, scored
    against the committee's ranking once it has one (_selection_score_teams).
    point_differential/ratings stay at today's real value either way --
    simulate_season doesn't project either forward. None if fewer teams
    are tracked than the season's field holds. "real_field" says which."""
    fmt = season_simulation.cfp_format(season_inputs["current_season"])
    if len(teams) < fmt.size:
        return None

    regular_season_over = not season_inputs["remaining_games"]
    if regular_season_over:
        wins, losses = season_inputs["wins"], season_inputs["losses"]
    else:
        wins = {team_id: projection["projected_wins"] for team_id, projection in simulation.items()}
        losses = {team_id: projection["projected_losses"] for team_id, projection in simulation.items()}

    def score_teams(wins: dict, losses: dict, ratings: dict) -> dict[str, float]:
        return _batch_score_teams(estimator, model_card, teams, season_inputs, wins, losses, ratings)

    model_scores = _selection_score_teams(score_teams, season_inputs)(wins, losses, season_inputs["current_ratings"])
    conferences = season_simulation._group_by_conference(season_inputs["team_conference"])
    champions = {
        conference: season_simulation._conference_champion(
            members, wins, season_inputs["point_differential"], season_inputs["title_games"].get(conference, ()),
        )
        for conference, members in conferences.items()
    }
    projected = season_simulation._select_cfp_field(model_scores, champions, season_inputs["team_conference"], fmt)
    events = bracket_projection.real_postseason_events(
        storage, SPORT, season_inputs["current_season"], lambda event: bool(event.get("is_playoff_game")),
    )
    real_seeds = _real_cfp_field(events, projected, season_inputs["committee_rank"] or season_inputs["real_current_rank"])
    seeds = real_seeds or projected
    if real_seeds:
        fmt = _format_for_size(len(real_seeds))
    home_advantages = fmt.home_advantages(season_simulation.DEFAULT_HOME_ADVANTAGE)

    def topology(play_round) -> dict:
        rounds, champion = seeded_rounds(play_round, seeds, list(fmt.round_names), home_advantages)
        return {"rounds": rounds, "champion": champion}

    real = RealPostseason(events, bracket_projection.logged_home_probability(event_prediction, storage, s3, predictions_table, logger))
    engine = BracketSimulation(real, elo_rules(season_inputs["current_ratings"]))
    bracket = engine.run(topology, _round_odds_columns(fmt), group_of=lambda team: CFP_GROUP)
    return {**enrich_bracket_team_names(storage, SPORT, bracket), "real_field": real_seeds is not None}


def postseason_active(storage: FeatureStorage) -> bool:
    """Whether the daily schedule should rebuild the projection today."""
    return bracket_projection.postseason_active(storage, SPORT, lambda event: bool(event.get("is_playoff_game")))


def build_season_projection(storage: FeatureStorage, s3, predictions_table, raw_bucket=None) -> dict:
    """raw_bucket holds the committee rankings (_committee_ranks); without it
    the CFP field comes from the ranking model alone."""
    season_inputs = _season_standings_inputs(storage, raw_bucket)
    teams = list(season_inputs["team_conference"])

    simulation: dict[str, dict] = {}
    model_rankings: dict[str, int] = {}
    bracket = None
    if len(teams) >= season_simulation.cfp_format(season_inputs["current_season"]).size:
        try:
            estimator, model_card = model_loader.load_current_model(s3, SPORT, RANKING_MODEL_NAME)

            def model_score_teams(wins: dict, losses: dict, ratings: dict) -> dict[str, float]:
                return _batch_score_teams(estimator, model_card, teams, season_inputs, wins, losses, ratings)

            score_teams = _selection_score_teams(model_score_teams, season_inputs)
            simulation = season_simulation.simulate_season(
                season_inputs["wins"], season_inputs["losses"], season_inputs["point_differential"],
                season_inputs["remaining_games"], season_inputs["current_ratings"],
                season_inputs["team_conference"], score_teams,
                fmt=season_simulation.cfp_format(season_inputs["current_season"]), title_games=season_inputs["title_games"],
            )
        except model_loader.NoPromotedModelError:
            logger.warning("No promoted %s model -- season simulation and ranking skipped this run", RANKING_MODEL_NAME)
        else:
            # Separate try/except from simulate_season above -- a bug here
            # shouldn't cost the whole run its already-computed simulation.
            try:
                model_rankings = _model_rankings(estimator, model_card, teams, season_inputs)
            except Exception:
                logger.exception("Failed to compute model_rank for %s -- standings will omit it this run", SPORT)

            try:
                bracket = _bracket_payload(storage, s3, predictions_table, season_inputs, estimator, model_card, teams, simulation)
            except Exception:
                logger.exception("Failed to build season bracket")

    standings = sorted(
        (
            {
                "team_id": team_id,
                "conference": season_inputs["team_conference"].get(team_id),
                "wins": season_inputs["wins"].get(team_id, 0),
                "losses": season_inputs["losses"].get(team_id, 0),
                "ties": season_inputs["ties"].get(team_id, 0),
                "current_rank": season_inputs["real_current_rank"].get(team_id),
                "model_rank": model_rankings.get(team_id),
                **simulation.get(team_id, {}),
            }
            for team_id in teams
        ),
        key=lambda row: row.get("projected_wins", row["wins"]),
        reverse=True,
    )
    standings = enrich_team_standings(storage, SPORT, standings)
    if bracket and bracket["real_field"]:
        bracket_projection.apply_bracket_odds(standings, bracket, {TITLE_COLUMN: "championship_probability"}, "playoff_probability")

    return {
        "sport": SPORT,
        "season": season_inputs["current_season"],
        "standings": standings,
        "bracket": bracket,
        "generated_at": datetime.now(UTC).isoformat(),
    }


def run_scheduled(storage: FeatureStorage, model_bucket, predictions_table, raw_bucket=None) -> dict:
    """Entry point for the weekly EventBridge Scheduler invoke -- computes the projection
    once and writes it to S3. predictions_table is used by _bracket_payload to
    read/write real CFP games' logged predictions; raw_bucket holds the
    committee rankings."""
    result = build_season_projection(storage, model_bucket, predictions_table, raw_bucket)
    model_bucket.put_json(season_projection_key(SPORT), result)
    logger.info("Wrote season projection for %s to S3", SPORT)
    return {"status": "ok"}
