"""
Sport-agnostic feature-computation functions, shared by every head-to-head
sport's adapter. These operate purely on the generic event/participant
shape library.normalize.espn produces (participants[].{entity_id,role,
result.score}) and on the generic stat_line dict shape player_game_stats/
team_game_stats rows carry, with no football-only field names. Kept
separate from library.features.nfl so a second sport's adapter can import
these without also importing NFL-only names (identify_starting_qb,
build_event_features, etc.).
"""
import math
from datetime import date, datetime
from typing import NamedTuple

from library.features import coach_history
from library.normalize.pregame import pregame_injuries

DEFAULT_ROLLING_WINDOW = 5
# A longer gap between two games is an off-season.
OFFSEASON_GAP_DAYS = 60
# Prior games an event builder receives per team, for the season-to-date averages.
TEAM_HISTORY_GAMES = 40
RECENT_GAMES = 3
EWM_HALF_LIFE_GAMES = 3
DEFAULT_STARTING_RATING = 1500.0
DEFAULT_K_FACTOR = 20.0
DEFAULT_HOME_ADVANTAGE = 55.0
# Fraction of a team's rating DEVIATION from starting_rating that survives
# a season boundary -- see compute_elo_ratings' own docstring. 2/3 matches
# FiveThirtyEight's published NFL Elo methodology (revert ratings 1/3 of
# the way back to the league-average baseline between seasons).
DEFAULT_SEASON_CARRYOVER = 2 / 3
# FiveThirtyEight's NFL Elo margin-of-victory constant -- see _mov_multiplier.
# These are NFL-tuned defaults; a second sport's adapter should pass its own
# tuned overrides rather than inherit NFL's silently.
DEFAULT_MOV_BASE = 2.2
DEFAULT_MOV_DIVISOR = 0.001


def expected_score(rating: float, opponent_rating: float, rating_advantage: float = 0.0) -> float:
    """Standard Elo expected-score formula: probability `rating` (plus
    any home-field rating_advantage) beats opponent_rating. Extracted out
    of compute_elo_ratings so other callers needing the same win
    probability (e.g. aws-lambdas/nfl/predict/season_simulation.py's
    Monte Carlo season simulation) share the exact formula rather than
    risking a second copy drifting from what actually updates ratings."""
    return 1 / (1 + 10 ** ((opponent_rating - (rating + rating_advantage)) / 400))


MOV_LOG = "log"
MOV_POWER = "power"


def _mov_multiplier(point_diff: int, winner_elo_diff: float, base: float, divisor: float, formula: str = MOV_LOG) -> float:
    """Scales a rating update by how many points a game was decided by,
    dampened, and further dampened by winner_elo_diff (the winner's
    pre-game rating edge, home-field advantage included) so a big
    favorite winning big moves ratings less than a big underdog winning
    by the same margin. MOV_LOG: ln(|margin|+1) * base/(diff*divisor+base),
    for low-scoring sports. MOV_POWER: (|margin|+3)^0.8 / (base+divisor*diff),
    for basketball's larger margins.
    """
    if formula == MOV_POWER:
        return (abs(point_diff) + 3) ** 0.8 / (base + divisor * winner_elo_diff)
    return math.log(abs(point_diff) + 1) * (base / (winner_elo_diff * divisor + base))


def compute_elo_ratings(
    events: list[dict],
    k_factor: float = DEFAULT_K_FACTOR,
    home_advantage: float = DEFAULT_HOME_ADVANTAGE,
    starting_rating: float = DEFAULT_STARTING_RATING,
    mov_base: float = DEFAULT_MOV_BASE,
    mov_divisor: float = DEFAULT_MOV_DIVISOR,
    season_carryover: float = DEFAULT_SEASON_CARRYOVER,
    as_of_season: int | None = None,
    mov_formula: str = MOV_LOG,
) -> tuple[dict[str, dict[str, float]], dict[str, float]]:
    """Walks head-to-head events in chronological order, updating a running
    Elo-style rating per team. Returns (pre_game_ratings, current_ratings):
    pre_game_ratings is each event's PRE-game ratings, keyed by event_key --
    using the post-game rating would leak that event's own outcome into its
    own features, which is what every training-time caller uses.
    current_ratings is each team's rating after every event passed in has
    been processed, keyed by entity_id -- for a team with no upcoming event
    to look up a pre-game rating from yet, e.g. a live inference request
    for a game that hasn't happened.

    Margin-of-victory-scaled (see _mov_multiplier) -- a blowout moves
    ratings more than a one-score win. Ties count as a 0.5 result for both
    teams with no MOV scaling applied (there's no winner to measure a
    margin from). Events without both a home/away role or a final score
    still get a pre-game rating recorded, they just don't produce a
    rating update.

    A neutral-site event (event["neutral_site"]) gets no home advantage.

    Crossing a season boundary (detected from each event's own `season`
    field) regresses every existing rating toward starting_rating by
    season_carryover. Events with no `season` field never trigger this,
    so a caller that already scopes its own events to one season is
    unaffected.

    as_of_season applies one more trailing regression after the loop if
    the season it names differs from the last event actually processed --
    covers a caller whose `events` has no completed game yet in the new
    season for the loop to ever see.
    """
    ratings: dict[str, float] = {}
    pre_game_ratings: dict[str, dict[str, float]] = {}
    current_season = None

    def _regress(ratings: dict[str, float]) -> dict[str, float]:
        return {
            team_id: starting_rating + season_carryover * (rating - starting_rating)
            for team_id, rating in ratings.items()
        }

    for event in sorted(events, key=lambda e: e["event_date"]):
        event_season = event.get("season")
        if event_season is not None and current_season is not None and event_season != current_season:
            ratings = _regress(ratings)
        current_season = event_season

        _process_elo_event(
            event, ratings, pre_game_ratings, starting_rating, 0.0 if event.get("neutral_site") else home_advantage,
            k_factor, (mov_base, mov_divisor, mov_formula),
        )

    if as_of_season is not None and current_season is not None and as_of_season != current_season:
        ratings = _regress(ratings)

    for event_key, scoring in compute_pre_game_scoring(events).items():
        if event_key in pre_game_ratings:
            pre_game_ratings[event_key].update(scoring)
    return pre_game_ratings, ratings


def _side(event: dict, role: str) -> dict:
    return next((p for p in event.get("participants", []) if p.get("role") == role), {})


def compute_pre_game_scoring(events: list[dict], window: int = DEFAULT_ROLLING_WINDOW) -> dict[str, dict[str, float | None]]:
    """event_key -> each side's average points scored and allowed over its
    previous `window` scored games, as {home,away}_pre_avg_points_{scored,allowed}."""
    history: dict[str, list[tuple[float, float]]] = {}
    pre_game: dict[str, dict[str, float | None]] = {}
    for event in sorted(events, key=lambda e: e["event_date"]):
        record = {}
        for role in ("home", "away"):
            recent = history.get(_side(event, role).get("entity_id"), [])[-window:]
            record.update({f"{role}_pre_{key}": value for key, value in _scoring_means(recent).items()})
        pre_game[event["event_key"]] = record
        for role in ("home", "away"):
            team_id = _side(event, role).get("entity_id")
            scores = _own_and_opponent_scores(event, team_id) if team_id is not None else None
            if scores is not None:
                history.setdefault(team_id, []).append(scores)
    return pre_game


def _process_elo_event(
    event: dict, ratings: dict[str, float], pre_game_ratings: dict[str, dict[str, float]],
    starting_rating: float, home_advantage: float, k_factor: float, mov: tuple[float, float, str],
) -> None:
    """Records this event's own pre-game ratings and, if it has a final
    score, applies its margin-of-victory-scaled rating update -- mutates
    ratings/pre_game_ratings in place."""
    participants = event.get("participants", [])
    home = next((p for p in participants if p.get("role") == "home"), None)
    away = next((p for p in participants if p.get("role") == "away"), None)
    if home is None or away is None:
        return

    home_id, away_id = home["entity_id"], away["entity_id"]
    home_rating = ratings.setdefault(home_id, starting_rating)
    away_rating = ratings.setdefault(away_id, starting_rating)

    pre_game_ratings[event["event_key"]] = {
        "home_pre_rating": home_rating,
        "away_pre_rating": away_rating,
    }

    home_score = home.get("result", {}).get("score")
    away_score = away.get("result", {}).get("score")
    if home_score is None or away_score is None:
        return

    point_diff = home_score - away_score
    if home_score > away_score:
        home_actual, away_actual = 1.0, 0.0
        winner_elo_diff = (home_rating + home_advantage) - away_rating
    elif home_score < away_score:
        home_actual, away_actual = 0.0, 1.0
        winner_elo_diff = away_rating - (home_rating + home_advantage)
    else:
        home_actual = away_actual = 0.5
        winner_elo_diff = 0.0

    mov_multiplier = _mov_multiplier(point_diff, winner_elo_diff, *mov) if point_diff != 0 else 1.0

    expected_home = expected_score(home_rating, away_rating, home_advantage)
    expected_away = 1 - expected_home

    ratings[home_id] = home_rating + k_factor * mov_multiplier * (home_actual - expected_home)
    ratings[away_id] = away_rating + k_factor * mov_multiplier * (away_actual - expected_away)


def kickoff_hour_utc(kickoff_time: str | None) -> int | None:
    """UTC hour (0-23) parsed from an ISO 8601 kickoff timestamp -- both
    ESPN's and CFBD's own kickoff_time fields use this format. None for a
    missing or unparseable timestamp."""
    if not kickoff_time:
        return None
    try:
        return datetime.fromisoformat(kickoff_time.replace("Z", "+00:00")).hour
    except ValueError:
        return None


def rest_days(event_date: str, previous_event_date: str | None) -> int | None:
    """Days between a team's previous game and this one. None if there's no
    previous game in the given history (e.g. a team's first game in the
    dataset)."""
    if previous_event_date is None:
        return None
    return (date.fromisoformat(event_date) - date.fromisoformat(previous_event_date)).days


def _own_and_opponent_scores(event: dict, entity_id: str) -> tuple[float, float] | None:
    """(own_score, opp_score) for entity_id's own side of `event`, or None
    if either side/score is missing -- shared by rolling_team_scoring_
    averages and current_streak, both of which need the same own-vs-
    opponent score lookup before doing anything else with it."""
    participants = event.get("participants", [])
    own = next((p for p in participants if p.get("entity_id") == entity_id), None)
    opponent = next((p for p in participants if p.get("entity_id") != entity_id), None)
    if own is None or opponent is None:
        return None
    own_score = own.get("result", {}).get("score")
    opp_score = opponent.get("result", {}).get("score")
    if own_score is None or opp_score is None:
        return None
    return own_score, opp_score


def games_this_season(games: list[dict], as_of: str | None) -> int | None:
    """How many of `games` (most recent first) came after the last off-season
    gap before `as_of`, stopping at a game with no event_date; None without
    `as_of`."""
    if as_of is None:
        return None
    count, later = 0, as_of
    for game in games:
        played = game.get("event_date")
        if played is None or rest_days(later, played) > OFFSEASON_GAP_DAYS:
            break
        count += 1
        later = played
    return count


def _scoring_means(scores: list[tuple[float, float]], suffix: str = "") -> dict:
    return {
        f"avg_points_scored{suffix}": sum(own for own, _ in scores) / len(scores) if scores else None,
        f"avg_points_allowed{suffix}": sum(opp for _, opp in scores) / len(scores) if scores else None,
    }


def _scored_events(events: list[dict], entity_id: str) -> list[tuple[dict, tuple[float, float]]]:
    return [(event, scores) for event in events if (scores := _own_and_opponent_scores(event, entity_id)) is not None]


def _ewm_means(scores: list[tuple[float, float]], suffix: str) -> dict:
    """Recency-weighted _scoring_means: each older game counts half as much
    every EWM_HALF_LIFE_GAMES games."""
    weights = [0.5 ** (age / EWM_HALF_LIFE_GAMES) for age in range(len(scores))]
    total = sum(weights)
    return {
        f"avg_points_scored{suffix}": sum(w * own for w, (own, _) in zip(weights, scores)) / total if scores else None,
        f"avg_points_allowed{suffix}": sum(w * opp for w, (_, opp) in zip(weights, scores)) / total if scores else None,
    }


def _vs_opponent(event: dict, entity_id: str, scores: tuple[float, float], pre_game: dict) -> tuple[float, float] | None:
    """(points scored minus what the opponent usually allowed, points allowed
    minus what the opponent usually scored), from the opponent's pre-game averages."""
    opponent = next((p for p in event.get("participants", []) if p.get("entity_id") != entity_id), {})
    context = pre_game.get(event.get("event_key"), {})
    usually_allowed = context.get(f"{opponent.get('role')}_pre_avg_points_allowed")
    usually_scored = context.get(f"{opponent.get('role')}_pre_avg_points_scored")
    if usually_allowed is None or usually_scored is None:
        return None
    return scores[0] - usually_allowed, scores[1] - usually_scored


def rolling_team_scoring_averages(
    team_events: list[dict], entity_id: str, window: int = DEFAULT_ROLLING_WINDOW, as_of: str | None = None,
    pre_game: dict | None = None,
) -> dict:
    """team_events: a team's own completed events, most recent first (see
    FeatureStorage.get_team_events), NOT including the event being scored.
    Averages points scored/allowed over up to the last `window` games;
    None for either average if the team has no qualifying history yet. With
    `as_of` (the scored event's date), also the same averages over only this
    season's games in the window, and over this season's games in all of
    team_events; with `pre_game` (compute_elo_ratings' pre-game map), also
    the averages relative to each opponent's usual. The last-RECENT_GAMES
    and recency-weighted averages use all of team_events."""
    all_scored = _scored_events(team_events, entity_id)
    scored_events = _scored_events(team_events[:window], entity_id)
    all_scores = [score for _, score in all_scored]
    scores = [score for _, score in scored_events]
    this_season = games_this_season([event for event, _ in scored_events], as_of)
    season_to_date = games_this_season([event for event, _ in all_scored], as_of)
    vs_opponent = [
        adjusted for event, score in scored_events
        if (adjusted := _vs_opponent(event, entity_id, score, pre_game or {})) is not None
    ]
    return {
        **_scoring_means(scores),
        "games_played": len(scores),
        **_scoring_means(scores[:this_season or 0], "_this_season"),
        "games_this_season": this_season,
        **_scoring_means(vs_opponent, "_vs_opponent"),
        **_scoring_means(all_scores[:RECENT_GAMES], f"_last{RECENT_GAMES}"),
        **_ewm_means(all_scores, "_ewm"),
        **_scoring_means(all_scores[:season_to_date or 0], "_season_to_date"),
    }


def team_scoring_columns(home_scoring: dict, away_scoring: dict) -> dict:
    """rolling_team_scoring_averages for both sides, as home_/away_ columns."""
    return {f"{side}_{key}": value for side, scoring in (("home", home_scoring), ("away", away_scoring)) for key, value in scoring.items()}


def current_streak(team_events: list[dict], entity_id: str) -> int:
    """team_events: a team's own completed events, most recent first, NOT
    including the event being scored. Positive = current win streak
    length, negative = current loss streak length, 0 if there's no
    history yet or the most recent game was a tie.

    Compares scores directly rather than reading each participant's
    `won` flag -- scoreboard_event_to_event_item sets `won=False` for
    BOTH sides on a tie, so the flag alone can't distinguish a tie from a
    loss the way a direct score comparison can.
    """
    streak = 0
    for event in team_events:
        scores = _own_and_opponent_scores(event, entity_id)
        if scores is None:
            break
        own_score, opp_score = scores
        if own_score == opp_score:
            break
        won = own_score > opp_score
        if streak == 0:
            streak = 1 if won else -1
        elif (streak > 0) == won:
            streak += 1 if won else -1
        else:
            break
    return streak


def rolling_player_stat_averages(
    player_games: list[dict], window: int = DEFAULT_ROLLING_WINDOW, as_of: str | None = None,
) -> dict:
    """player_games: a player's own completed games, most recent first (see
    FeatureStorage.get_player_game_stats), NOT including the game being
    scored. For every stat_line key that appears in at least one of the
    last `window` games, averages it over only the games that have that
    key -- a QB's passing keys and a kicker's field-goal keys never appear
    on the same player, so this generically covers every position's stat
    categories without a per-position list.

    Usage rate (share of team volume, e.g. target share) is NOT computed
    here -- that needs every player on the team's stat line for the same
    game to compute a team total, which this function doesn't have. Raw
    per-game volume counts (attempts, targets, carries) are covered as
    ordinary stat_line keys above; a true share metric is a follow-up.
    """
    windowed = player_games[:window]
    totals: dict[str, float] = {}
    counts: dict[str, int] = {}

    for game in windowed:
        for key, value in game.get("stat_line", {}).items():
            if not isinstance(value, (int, float)):
                continue
            totals[key] = totals.get(key, 0) + value
            counts[key] = counts.get(key, 0) + 1

    averages = {f"avg_{key}": totals[key] / counts[key] for key in totals}
    # How many of the windowed games actually had this key, not just the
    # blanket games_played/starts below -- lets a caller distinguish a
    # real, established stat (e.g. a starting QB's passing_yards) from
    # one a player recorded once by fluke (see
    # train_player_prop_model.py's MIN_PRIOR_GAMES_WITH_STAT).
    averages.update({f"games_with_{key}": counts[key] for key in counts})
    averages["games_played"] = len(windowed)
    averages["starts"] = sum(1 for game in windowed if game.get("started"))
    averages["games_this_season"] = games_this_season(windowed, as_of)
    return averages


def _identify_leader(team_player_games: list[dict], volume_stat: str) -> dict | None:
    """Given one team's player_game_stats rows for a single event, returns
    whoever had the most of `volume_stat`. Returns the full
    player_game_stats row (not just an ID) so the caller can use it
    directly as one entry of that player's own rolling history, or None
    if nobody on the team recorded that stat."""
    candidates = [row for row in team_player_games if volume_stat in row.get("stat_line", {})]
    if not candidates:
        return None
    return max(candidates, key=lambda row: row["stat_line"][volume_stat])


def _identify_top_leaders(team_player_games: list[dict], volume_stat: str, n: int) -> list[dict]:
    """Same shape as _identify_leader but returns the top n rows instead
    of just the single leader -- used where a live prediction needs
    several candidates per team (e.g. the top 3 receivers), not just one."""
    candidates = [row for row in team_player_games if volume_stat in row.get("stat_line", {})]
    return sorted(candidates, key=lambda row: row["stat_line"][volume_stat], reverse=True)[:n]


def rank_by_average_stat(histories: dict[str, list[dict]], stat: str, n: int) -> list[str]:
    """Given each candidate's own recent player_game_stats rows (most
    recent first, e.g. from FeatureStorage.get_player_game_stats), ranks
    by their average of `stat` over that window and returns the top n
    entity_ids.

    Unlike _identify_leader/_identify_top_leaders (which pick by volume
    WITHIN ONE GAME's roster), this ranks by each candidate's OWN rolling
    performance across their own history. Needed for defensive_sacks --
    sacks are rare, bursty events, so "who had the most sacks in the last
    game" is a much noisier signal than "who has the highest average"
    the way passing_attempts/receiving_targets/rushing_attempts reliably
    identify a starter within a single game.
    """
    averages = []
    for entity_id, games in histories.items():
        values = [game["stat_line"][stat] for game in games if stat in game.get("stat_line", {})]
        if values:
            averages.append((entity_id, sum(values) / len(values)))
    averages.sort(key=lambda pair: pair[1], reverse=True)
    return [entity_id for entity_id, _ in averages[:n]]


def estimate_possessions(
    field_goal_attempts: float | None,
    offensive_rebounds: float | None,
    turnovers: float | None,
    free_throw_attempts: float | None,
) -> float | None:
    """Dean Oliver's standard possessions-per-game estimate:
    FGA - OREB + TOV + 0.44*FTA. Sport-agnostic basketball math -- the
    same formula applies to any basketball box score, not just NBA's
    (promoted here from library/features/nba.py, 2026-08-20, when NCAA
    MBB's own feature module needed the identical formula -- see
    project-ncaambb-onboarding memory). None if any input is missing
    (e.g. a team with no rolling box-score history yet) -- same "missing,
    not fabricated" rule as every other None-propagating helper in this
    module, rather than silently treating a missing input as 0 (which
    would understate every possessions estimate that hits this path, not
    just flag it as unknown).

    Takes plain numbers, not a stat_line/averages dict, so the same
    formula works whether the caller has a single game's raw stat_line or
    an already-rolling-averaged avg_field_goal_attempts-style figure --
    the arithmetic is identical either way, only the caller's own field
    naming differs.
    """
    if None in (field_goal_attempts, offensive_rebounds, turnovers, free_throw_attempts):
        return None
    return field_goal_attempts - offensive_rebounds + turnovers + 0.44 * free_throw_attempts


def _efficiency_per_100(points: float | None, possessions: float | None) -> float | None:
    """Points per 100 possessions -- basketball-generic (promoted here
    2026-08-20 alongside estimate_possessions, same reasoning). None if
    points or possessions is missing, or possessions is 0 (a team with no
    rolling history at all still resolves its own rolling averages to
    None, not 0, but this guard is cheap insurance against a literal
    0-possession estimate ever dividing by zero)."""
    if points is None or not possessions:
        return None
    return (points / possessions) * 100


def _season_record(team_events: list[dict], team_id: str) -> tuple[int, int]:
    """(wins, losses) from a team's own completed events -- ties count
    toward neither, same tie-handling current_streak already uses.
    Sport-agnostic (promoted here from library.features.ncaafb 2026-08-20
    when NCAA MBB's own national-ranking feature builder needed the
    identical record-tallying logic -- see project-ncaambb-onboarding
    memory)."""
    wins = losses = 0
    for event in team_events:
        participants = event.get("participants", [])
        own = next((p for p in participants if p.get("entity_id") == team_id), None)
        opponent = next((p for p in participants if p.get("entity_id") != team_id), None)
        if own is None or opponent is None:
            continue
        own_score = own.get("result", {}).get("score")
        opp_score = opponent.get("result", {}).get("score")
        if own_score is None or opp_score is None or own_score == opp_score:
            continue
        if own_score > opp_score:
            wins += 1
        else:
            losses += 1
    return wins, losses



class PlayerPerspective(NamedTuple):
    home_id: str
    away_id: str
    team_id: str
    is_home: bool
    opponent_id: str
    own_elo: float | None
    opponent_elo: float | None


def player_perspective(event: dict, player_game: dict, elo_ratings: dict[str, dict[str, float]]) -> PlayerPerspective:
    """player_game's own side of event: its team, opponent and each side's
    pre-game Elo."""
    participants = event["participants"]
    home_id = next(p for p in participants if p.get("role") == "home")["entity_id"]
    away_id = next(p for p in participants if p.get("role") == "away")["entity_id"]
    team_id = player_game["team_id"]
    is_home = team_id == home_id
    ratings = elo_ratings.get(event["event_key"], {})
    home_elo, away_elo = ratings.get("home_pre_rating"), ratings.get("away_pre_rating")
    return PlayerPerspective(
        home_id, away_id, team_id, is_home, away_id if is_home else home_id,
        home_elo if is_home else away_elo, away_elo if is_home else home_elo,
    )

def average_opponent_elo(
    team_events: list[dict], team_id: str, elo_ratings: dict[str, dict[str, float]]
) -> float | None:
    """Strength of schedule -- average pre-game Elo each opponent carried
    into their game against team_id, over team_id's season-to-date games.
    None if no opponent rating is resolvable yet. Sport-agnostic (promoted
    here alongside _season_record, same reasoning)."""
    values = []
    for event in team_events:
        participants = event.get("participants", [])
        home = next((p for p in participants if p.get("role") == "home"), None)
        away = next((p for p in participants if p.get("role") == "away"), None)
        if home is None or away is None:
            continue
        ratings = elo_ratings.get(event["event_key"], {})
        if home["entity_id"] == team_id:
            opponent_elo = ratings.get("away_pre_rating")
        elif away["entity_id"] == team_id:
            opponent_elo = ratings.get("home_pre_rating")
        else:
            continue
        if opponent_elo is not None:
            values.append(opponent_elo)
    return sum(values) / len(values) if values else None


def _rate(averages: dict, numerator_key: str, denominator_key: str) -> float | None:
    denominator = averages.get(denominator_key)
    if not denominator:
        return None
    return averages[numerator_key] / denominator


# Ordinal, not one-hot -- these statuses form a real severity order (a
# tree model can split on "status >= Doubtful" directly). Any status
# string that isn't one of these three falls back to 1, a conservative
# "something's reported" floor rather than treating it as healthy.
_INJURY_STATUS_ORDINAL = {"Questionable": 1, "Doubtful": 2, "Out": 3}
_TEAM_INJURY_COUNT_STATUSES = {"Doubtful", "Out"}


def _injury_status_ordinal(injuries: list[dict] | None, entity_id: str | None) -> int | None:
    """0=no report (checked, this player's healthy), 1=Questionable,
    2=Doubtful, 3=Out. None specifically means "never checked" (the event
    has no injuries data at all -- either older than this feature, or a
    fetch failure) -- distinct from 0, and left as None (not coerced to
    0) so it reaches training as a real missing value a tree model can
    treat as such, rather than a false "definitely healthy" signal for
    every pre-existing historical row."""
    if injuries is None or entity_id is None:
        return None
    for injury in injuries:
        if injury.get("entity_id") == entity_id:
            return _INJURY_STATUS_ORDINAL.get(injury.get("status"), 1)
    return 0


def _team_injury_count(injuries: list[dict] | None) -> int | None:
    """Count of players Doubtful or Out -- Questionable isn't counted
    here since most Questionable players do play. None (not 0) when
    injuries data is entirely absent."""
    if injuries is None:
        return None
    return sum(1 for injury in injuries if injury.get("status") in _TEAM_INJURY_COUNT_STATUSES)


def build_basketball_event_features(
    event: dict,
    elo_ratings: dict[str, dict[str, float]],
    home_team_events: list[dict],
    away_team_events: list[dict],
    window: int = DEFAULT_ROLLING_WINDOW,
    home_team_box_stats: list[dict] | None = None,
    away_team_box_stats: list[dict] | None = None,
    *,
    rebounds_fn,
    extra_fields_fn,
) -> dict:
    """Shared nba/ncaambb build_event_features body (confirmed ~90%
    identical before sharing here). rebounds_fn(box_stats) -> float | None
    resolves home_avg_rebounds/away_avg_rebounds (NBA derives it as
    offensive+defensive since ESPN's NBA box score has no raw combined
    stat; NCAA MBB reads avg_total_rebounds directly, a stat ESPN does
    expose there). extra_fields_fn(event, home_id, away_id) -> dict
    returns the sport-specific fields merged in right after
    away_box_games_played (NBA: is_divisional_game/is_international_game/
    home_travel_km/away_travel_km; NCAA MBB: is_conference_game only --
    the caller's own dict controls exactly which keys appear, so a sport
    without a given field never gets it at all, not just a null value)."""
    participants = event["participants"]
    home = next(p for p in participants if p.get("role") == "home")
    away = next(p for p in participants if p.get("role") == "away")
    home_id, away_id = home["entity_id"], away["entity_id"]

    ratings = elo_ratings.get(event["event_key"], {})
    home_elo = ratings.get("home_pre_rating")
    away_elo = ratings.get("away_pre_rating")

    home_scoring = rolling_team_scoring_averages(home_team_events, home_id, window, as_of=event["event_date"], pre_game=elo_ratings)
    away_scoring = rolling_team_scoring_averages(away_team_events, away_id, window, as_of=event["event_date"], pre_game=elo_ratings)

    home_box_stats = rolling_player_stat_averages(home_team_box_stats or [], window)
    away_box_stats = rolling_player_stat_averages(away_team_box_stats or [], window)

    home_possessions = estimate_possessions(
        home_box_stats.get("avg_field_goal_attempts"), home_box_stats.get("avg_offensive_rebounds"),
        home_box_stats.get("avg_turnovers"), home_box_stats.get("avg_free_throw_attempts"),
    )
    away_possessions = estimate_possessions(
        away_box_stats.get("avg_field_goal_attempts"), away_box_stats.get("avg_offensive_rebounds"),
        away_box_stats.get("avg_turnovers"), away_box_stats.get("avg_free_throw_attempts"),
    )
    home_offensive_efficiency = _efficiency_per_100(home_scoring["avg_points_scored"], home_possessions)
    home_defensive_efficiency = _efficiency_per_100(home_scoring["avg_points_allowed"], home_possessions)
    away_offensive_efficiency = _efficiency_per_100(away_scoring["avg_points_scored"], away_possessions)
    away_defensive_efficiency = _efficiency_per_100(away_scoring["avg_points_allowed"], away_possessions)

    home_field_goal_pct = _rate(home_box_stats, "avg_field_goals_made", "avg_field_goal_attempts")
    away_field_goal_pct = _rate(away_box_stats, "avg_field_goals_made", "avg_field_goal_attempts")
    home_three_point_pct = _rate(home_box_stats, "avg_three_pointers_made", "avg_three_point_attempts")
    away_three_point_pct = _rate(away_box_stats, "avg_three_pointers_made", "avg_three_point_attempts")
    home_free_throw_pct = _rate(home_box_stats, "avg_free_throws_made", "avg_free_throw_attempts")
    away_free_throw_pct = _rate(away_box_stats, "avg_free_throws_made", "avg_free_throw_attempts")

    home_win_streak = current_streak(home_team_events[:window], home_id)
    away_win_streak = current_streak(away_team_events[:window], away_id)

    return {
        "event_key": event["event_key"],
        "event_date": event["event_date"],
        "home_entity_id": home_id,
        "away_entity_id": away_id,
        "kickoff_hour_utc": kickoff_hour_utc(event.get("kickoff_time")),
        "home_elo": home_elo,
        "away_elo": away_elo,
        "elo_diff": (home_elo - away_elo) if home_elo is not None and away_elo is not None else None,
        "home_rest_days": rest_days(event["event_date"], home_team_events[0]["event_date"]) if home_team_events else None,
        "away_rest_days": rest_days(event["event_date"], away_team_events[0]["event_date"]) if away_team_events else None,
        **team_scoring_columns(home_scoring, away_scoring),
        "home_avg_rebounds": rebounds_fn(home_box_stats),
        "home_avg_offensive_rebounds": home_box_stats.get("avg_offensive_rebounds"),
        "home_avg_defensive_rebounds": home_box_stats.get("avg_defensive_rebounds"),
        "home_avg_assists": home_box_stats.get("avg_assists"),
        "home_avg_steals": home_box_stats.get("avg_steals"),
        "home_avg_blocks": home_box_stats.get("avg_blocks"),
        "home_avg_turnovers": home_box_stats.get("avg_turnovers"),
        "home_avg_fouls": home_box_stats.get("avg_fouls"),
        "home_field_goal_pct": home_field_goal_pct,
        "home_three_point_pct": home_three_point_pct,
        "home_free_throw_pct": home_free_throw_pct,
        "home_offensive_efficiency": home_offensive_efficiency,
        "home_defensive_efficiency": home_defensive_efficiency,
        "home_box_games_played": home_box_stats["games_played"],
        "away_avg_rebounds": rebounds_fn(away_box_stats),
        "away_avg_offensive_rebounds": away_box_stats.get("avg_offensive_rebounds"),
        "away_avg_defensive_rebounds": away_box_stats.get("avg_defensive_rebounds"),
        "away_avg_assists": away_box_stats.get("avg_assists"),
        "away_avg_steals": away_box_stats.get("avg_steals"),
        "away_avg_blocks": away_box_stats.get("avg_blocks"),
        "away_avg_turnovers": away_box_stats.get("avg_turnovers"),
        "away_avg_fouls": away_box_stats.get("avg_fouls"),
        "away_field_goal_pct": away_field_goal_pct,
        "away_three_point_pct": away_three_point_pct,
        "away_free_throw_pct": away_free_throw_pct,
        "away_offensive_efficiency": away_offensive_efficiency,
        "away_defensive_efficiency": away_defensive_efficiency,
        "away_box_games_played": away_box_stats["games_played"],
        **extra_fields_fn(event, home_id, away_id),
        "home_win_streak": home_win_streak,
        "away_win_streak": away_win_streak,
        "home_team_injury_count": _team_injury_count(pregame_injuries(event, "home")),
        "away_team_injury_count": _team_injury_count(pregame_injuries(event, "away")),
        # Filled by callers from the full game history (library.features.coach_history).
        **coach_history.empty_columns(),
        "label_home_won": home.get("result", {}).get("won"),
        "label_home_score": home.get("result", {}).get("score"),
        "label_away_score": away.get("result", {}).get("score"),
    }


def build_basketball_player_features(
    player_game: dict,
    prior_games: list[dict],
    event: dict,
    elo_ratings: dict[str, dict[str, float]],
    own_previous_event_date: str | None,
    window: int = DEFAULT_ROLLING_WINDOW,
    *,
    extra_fields_fn,
) -> dict:
    """Shared nba/ncaambb build_player_features body. extra_fields_fn(
    event, home_id, away_id, is_home) -> dict mirrors
    build_basketball_event_features' own extra_fields_fn (NBA: is_
    divisional_game/is_international_game/travel_km; NCAA MBB: is_
    conference_game only)."""
    home_id, away_id, team_id, is_home, opponent_id, own_elo, opponent_elo = player_perspective(
        event, player_game, elo_ratings,
    )

    averages = rolling_player_stat_averages(prior_games, window, as_of=player_game["event_date"])
    return {
        "event_key": player_game["event_key"],
        "player_key": player_game["player_key"],
        "entity_id": player_game["entity_id"],
        "team_id": team_id,
        "opponent_id": opponent_id,
        "event_date": player_game["event_date"],
        **averages,
        "is_home": is_home,
        "kickoff_hour_utc": kickoff_hour_utc(event.get("kickoff_time")),
        "rest_days": rest_days(player_game["event_date"], own_previous_event_date),
        "own_elo": own_elo,
        "opponent_elo": opponent_elo,
        "elo_diff": (own_elo - opponent_elo) if own_elo is not None and opponent_elo is not None else None,
        **extra_fields_fn(event, home_id, away_id, is_home),
        "label_stat_line": player_game.get("stat_line", {}),
        "label_started": player_game.get("started"),
    }
