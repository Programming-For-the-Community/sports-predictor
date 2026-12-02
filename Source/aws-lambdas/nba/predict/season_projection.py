"""
Season-long standings/leaderboard/Cup orchestration -- builds the payload
Terraform/scheduler-nba-season-projection.tf's weekly EventBridge
Scheduler invoke writes to S3 for GET /nba/season (see handler.py for why
that route can't compute this live per-request). Pulls season-wide data
once via FeatureStorage, derives Elo ratings and remaining-schedule
inputs (_season_standings_inputs), runs season_simulation's pure Monte
Carlo logic (play-in-aware playoff bracket plus the NBA Cup in-season
tournament), and scores each tracked player-prop leaderboard using the
same model-loading helpers event_prediction.py uses for a single live
request.
"""
import logging
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import event_prediction
import live_features
import season_simulation
from library.features.elo import sport_elo_ratings
from library.features.nba_teams import TEAM_DIVISIONS, is_real_franchise_matchup
from library.serving import bracket_projection
from library.serving.bracket_simulation import BracketSimulation, RealPostseason, elo_rules, measured_home_edge
from library.serving import season_projection_common
from library.serving.common import enrich_bracket_team_names, enrich_team_standings
from library.serving.nba_reads import _actual_result, _home_and_away
from library.storage.feature_storage import FeatureStorage
from library.storage.season_projections import season_projection_key

logger = logging.getLogger("nba-predict")

# ESPN's season.type convention: 3 is postseason, 5 is the play-in
# tournament, its own distinct type, not folded into postseason. Both
# count as "real playoff bracket" games for the bracket simulation
# below; a coincidental regular-season rematch between the same two teams
# never collides since neither type is 2 (regular season).
POSTSEASON_TYPE = 3
POSTSEASON_TYPES = {POSTSEASON_TYPE, 5}

SPORT = "nba"

# Source of truth is Terraform/scheduler-nba-train-player-prop-model.tf's
# nba_player_prop_stats map, duplicated here as a plain list. Only
# points/rebounds/assists have a season-wide depth-chart-style candidate
# search behind them (see _season_wide_candidate_rows/
# event_prediction.LEADER_CATEGORY_STATS) -- steals/blocks/
# three_pointers_made leaderboards are seeded only from players who've
# already recorded at least one stat line this season.
PLAYER_PROP_STATS = ["points", "rebounds", "assists", "steals", "blocks", "three_pointers_made"]

# Group-play games only; knockout games carry their own round's note (see
# _is_cup_knockout_game).
CUP_GROUP_PLAY_NOTE = "NBA Cup - Group Play"
CUP_CHAMPIONSHIP_NOTE = "NBA Cup Championship"


def _current_season_events(storage: FeatureStorage) -> tuple[list[dict], list[dict], list[dict], int | None]:
    return season_projection_common.current_season_events(storage, SPORT, is_real_franchise_matchup)


def _record_game_result(
    event: dict, entity_id: str, opponent_id: str, is_cup_group_game: bool,
    wins: dict[str, int], losses: dict[str, int], point_differential: dict[str, int],
    cup_wins: dict[str, int], cup_losses: dict[str, int],
) -> None:
    """Credits entity_id's own side of one completed game into
    wins/losses/point_differential (and cup_wins/cup_losses, if this was a
    Cup group-play game) -- no-op if either side's own score is missing."""
    participant = next(p for p in event["participants"] if p.get("entity_id") == entity_id)
    opponent = next(p for p in event["participants"] if p.get("entity_id") == opponent_id)
    score = (participant.get("result") or {}).get("score")
    opponent_score = (opponent.get("result") or {}).get("score")
    if score is None or opponent_score is None:
        return
    won = score > opponent_score
    wins[entity_id] = wins.get(entity_id, 0) + (1 if won else 0)
    losses[entity_id] = losses.get(entity_id, 0) + (0 if won else 1)
    point_differential[entity_id] = point_differential.get(entity_id, 0) + (score - opponent_score)
    if is_cup_group_game:
        cup_wins[entity_id] = cup_wins.get(entity_id, 0) + (1 if won else 0)
        cup_losses[entity_id] = cup_losses.get(entity_id, 0) + (0 if won else 1)


def _is_regular_season_game(event: dict) -> bool:
    """A game that counts in the standings: not the postseason, and not the
    Cup championship."""
    return event.get("season_type") not in POSTSEASON_TYPES and event.get("tournament_note") != CUP_CHAMPIONSHIP_NOTE


def _head_to_head(completed: list[dict]) -> Counter:
    """(winner, loser) -> games."""
    games: Counter = Counter()
    for event in completed:
        home_away, result = _home_and_away(event), _actual_result(event)
        if home_away is not None and result is not None:
            games[home_away if result["home_won"] else home_away[::-1]] += 1
    return games


def _completed_game_records(completed: list[dict]) -> tuple[dict, dict, dict, dict, dict]:
    """(wins, losses, point_differential, cup_wins, cup_losses) derived
    from this season's own completed games."""
    wins: dict[str, int] = {}
    losses: dict[str, int] = {}
    point_differential: dict[str, int] = {}
    cup_wins: dict[str, int] = {}
    cup_losses: dict[str, int] = {}
    for event in completed:
        home_away = _home_and_away(event)
        if home_away is None:
            continue
        is_cup_group_game = event.get("tournament_note") == CUP_GROUP_PLAY_NOTE
        for entity_id, opponent_id in (home_away, home_away[::-1]):
            _record_game_result(
                event, entity_id, opponent_id, is_cup_group_game, wins, losses, point_differential,
                cup_wins, cup_losses,
            )
    return wins, losses, point_differential, cup_wins, cup_losses


def _cup_group_tiebreaks(completed: list[dict]) -> tuple[set[tuple[str, str]], dict[str, int]]:
    """Group play's real (winner, loser) pairs and each team's net points in it."""
    head_to_head: set[tuple[str, str]] = set()
    point_differential: dict[str, int] = {}
    for event in completed:
        home_away = _home_and_away(event)
        result = _actual_result(event)
        if event.get("tournament_note") != CUP_GROUP_PLAY_NOTE or home_away is None or result is None:
            continue
        home_id, away_id = home_away
        margin = result["home_score"] - result["away_score"]
        head_to_head.add((home_id, away_id) if margin > 0 else (away_id, home_id))
        point_differential[home_id] = point_differential.get(home_id, 0) + margin
        point_differential[away_id] = point_differential.get(away_id, 0) - margin
    return head_to_head, point_differential


def _remaining_game_inputs(scheduled: list[dict]) -> tuple[list[tuple[str, str]], list[tuple[str, str]], dict[str, str]]:
    """(remaining_games, remaining_cup_games, team_next_event) from this
    season's own still-scheduled games, earliest first."""
    scheduled_sorted = sorted(scheduled, key=lambda e: e.get("event_date", ""))
    remaining_games = []
    remaining_cup_games = []
    team_next_event: dict[str, str] = {}
    for event in scheduled_sorted:
        home_away = _home_and_away(event)
        if home_away is None:
            continue
        home_id, away_id = home_away
        if _is_regular_season_game(event):
            remaining_games.append((home_id, away_id))
        if event.get("tournament_note") == CUP_GROUP_PLAY_NOTE:
            remaining_cup_games.append((home_id, away_id))
        team_next_event.setdefault(home_id, event["event_key"])
        team_next_event.setdefault(away_id, event["event_key"])
    return remaining_games, remaining_cup_games, team_next_event


def _season_standings_inputs(storage: FeatureStorage) -> dict:
    """Fetches this season's completed+scheduled events once and derives
    everything season_simulation.simulate_season/simulate_cup need, plus
    each team's next scheduled event_key (reused by _leaderboards below)."""
    scheduled, all_completed, completed, current_season = _current_season_events(storage)
    # Wins/losses/point-differential are scoped to just this season --
    # standings reset every year regardless of Elo. compute_elo_ratings
    # below gets the FULL (unscoped) history instead, since it does its
    # own season-boundary regression (see that function's docstring).
    regular_season = [e for e in completed if _is_regular_season_game(e)]
    wins, losses, point_differential, cup_wins, cup_losses = _completed_game_records(regular_season)
    cup_head_to_head, cup_point_differential = _cup_group_tiebreaks(completed)
    _, current_ratings = sport_elo_ratings("nba", all_completed, as_of_season=current_season)
    remaining_games, remaining_cup_games, team_next_event = _remaining_game_inputs(scheduled)

    return {
        "current_season": current_season,
        "completed_event_keys": {e["event_key"] for e in regular_season},
        "head_to_head": _head_to_head(regular_season),
        "home_edge": measured_home_edge(all_completed),
        "wins": wins,
        "losses": losses,
        "point_differential": point_differential,
        "cup_wins": cup_wins,
        "cup_losses": cup_losses,
        "cup_head_to_head": cup_head_to_head,
        "cup_point_differential": cup_point_differential,
        "current_ratings": current_ratings,
        "remaining_games": remaining_games,
        "remaining_cup_games": remaining_cup_games,
        "team_next_event": team_next_event,
        "games_remaining": Counter(team_id for pair in remaining_games for team_id in pair),
    }


def _season_wide_candidate_rows(storage: FeatureStorage, season_inputs: dict) -> dict[str, list[dict]]:
    """Every candidate likely to lead at least one team in a tracked stat
    category (scoring/rebounding/assists), sourced from each team's own
    next scheduled event's recent-volume search via
    live_features.build_live_event_leader_candidates -- run once per
    unique next event, not per team, since the two teams playing each
    other share one."""
    next_event_keys = {key for key in season_inputs["team_next_event"].values() if key}
    rows_by_category: dict[str, list[dict]] = {"scoring": [], "rebounding": [], "assists": []}

    # The sport's full event history, read once and shared -- each call
    # would otherwise re-read it.
    events = storage.get_all_events(SPORT, status="completed") if next_event_keys else []

    def _candidates_for_event(event_key: str) -> dict | None:
        try:
            return live_features.build_live_event_leader_candidates(storage, SPORT, event_key, events=events)
        except Exception:
            logger.exception("Failed building season-wide candidates for %s", event_key)
            return None

    with ThreadPoolExecutor(max_workers=max(1, min(len(next_event_keys), 10))) as executor:
        for candidates in executor.map(_candidates_for_event, next_event_keys):
            if candidates is None:
                continue
            for side in ("home", "away"):
                team_candidates = candidates[side]
                for category in rows_by_category:
                    rows_by_category[category].extend(team_candidates[category])

    return rows_by_category


def _current_season_totals(season_player_stats: list[dict]) -> tuple[dict[str, str], dict[str, dict[str, float]]]:
    return season_projection_common.current_season_totals(season_player_stats, PLAYER_PROP_STATS)


def _season_wide_feature_rows(
    storage: FeatureStorage, season_inputs: dict, current_totals_by_stat: dict[str, dict[str, float]],
    player_team: dict[str, str],
) -> tuple[dict[str, dict], dict[str, set[str]]]:
    """(feature_row_cache, stat_candidates) pre-populated from the
    season-wide recent-volume search. Mutates player_team in place."""
    return season_projection_common.season_wide_feature_rows(
        _season_wide_candidate_rows(storage, season_inputs), PLAYER_PROP_STATS, event_prediction.LEADER_CATEGORY_STATS,
        current_totals_by_stat, player_team,
    )


def _fill_remaining_feature_rows(
    storage: FeatureStorage, season_inputs: dict, player_team: dict[str, str],
    feature_row_cache: dict[str, dict], remaining: set[str],
) -> None:
    """Live feature rows for candidates the season-wide pass didn't cover
    -- mutates feature_row_cache in place."""
    # Read once for every row -- each row would otherwise re-read the
    # sport's full event history (see the NFL projection's own fix).
    events = storage.get_all_events(SPORT, status="completed") if remaining else []

    def build_row(next_event_key: str, entity_id: str) -> dict:
        return live_features.build_live_player_features(
            storage, SPORT, next_event_key, entity_id, current_ratings=season_inputs["current_ratings"], events=events,
        )

    season_projection_common.fill_remaining_feature_rows(
        season_inputs, player_team, feature_row_cache, remaining, build_row, live_features.EventNotFoundError, logger,
    )


def _project_stat_leaderboard(
    storage: FeatureStorage, s3, model_cache: dict, season_inputs: dict, stat: str, candidates: set[str],
    current_totals_by_stat: dict[str, dict[str, float]], feature_row_cache: dict[str, dict],
    player_team: dict[str, str],
) -> list[dict]:
    return season_projection_common.project_stat_leaderboard(
        storage, SPORT, s3, model_cache, season_inputs, stat, candidates, current_totals_by_stat, feature_row_cache,
        player_team, event_prediction=event_prediction, project_leaderboard=season_simulation.project_leaderboard,
    )


def _leaderboards(storage: FeatureStorage, s3, model_cache: dict, season_inputs: dict) -> dict:
    """Top-10 season-long leaderboard per tracked player-prop stat -- see
    _project_stat_leaderboard's own docstring for the projection shape."""
    season_player_stats = [
        row for row in storage.get_all_player_game_stats(SPORT)
        if row.get("event_key") in season_inputs["completed_event_keys"]
    ]
    player_team, current_totals_by_stat = _current_season_totals(season_player_stats)
    feature_row_cache, stat_candidates = _season_wide_feature_rows(
        storage, season_inputs, current_totals_by_stat, player_team,
    )

    all_candidates = {entity_id for entity_ids in stat_candidates.values() for entity_id in entity_ids}
    remaining = all_candidates - feature_row_cache.keys()
    _fill_remaining_feature_rows(storage, season_inputs, player_team, feature_row_cache, remaining)

    return {
        stat: _project_stat_leaderboard(
            storage, s3, model_cache, season_inputs, stat, stat_candidates[stat],
            current_totals_by_stat, feature_row_cache, player_team,
        )
        for stat in PLAYER_PROP_STATS
    }


def _cup_payload(storage: FeatureStorage, season_inputs: dict) -> dict | None:
    """Groups the NBA Cup simulation's flat team->probabilities map (see
    season_simulation.simulate_cup) into {"groups": {"Eastern A": [row,
    ...], ...}}. None if this season's groups aren't in
    library.features.nba_cup_groups.CUP_GROUPS yet."""
    cup_simulation = season_simulation.simulate_cup(
        season_inputs["current_season"], season_inputs["cup_wins"], season_inputs["cup_losses"],
        season_inputs["remaining_cup_games"], season_inputs["current_ratings"],
        head_to_head=season_inputs["cup_head_to_head"], point_differential=season_inputs["cup_point_differential"],
    )
    if cup_simulation is None:
        return None

    rows = [{"team_id": team_id, **data} for team_id, data in cup_simulation.items()]
    rows = enrich_team_standings(storage, SPORT, rows)

    groups: dict[str, list[dict]] = {}
    for row in rows:
        group = row.pop("group")
        groups.setdefault(group, []).append(row)
    for group_rows in groups.values():
        group_rows.sort(key=lambda r: (r["group_wins"], -r["group_losses"]), reverse=True)

    return {"groups": groups}


CUP_QUARTERFINALS_NOTE = "NBA Cup - Quarterfinals"
CUP_ROUND_ODDS_COLUMNS = [
    ("Conf final", season_simulation.CUP_KNOCKOUT_ROUNDS[1]), ("Final", season_simulation.CUP_CHAMPIONSHIP_ROUND),
    ("Title", None),
]


def _is_cup_knockout_game(event: dict) -> bool:
    note = event.get("tournament_note") or ""
    return note.startswith("NBA Cup") and note != CUP_GROUP_PLAY_NOTE


def _with_real_quarterfinals(fields: dict[str, list[str]], events: list[dict], record) -> dict[str, list[str]]:
    """Each conference's seeds from its two real quarterfinals once both
    are set: the better seed hosts, so the better host is seed 1 against
    its visitor (seed 4), the other host seed 2 against seed 3."""
    quarterfinals = [_home_and_away(e) for e in events if e.get("tournament_note") == CUP_QUARTERFINALS_NOTE]
    teams_by_conference = season_simulation._teams_by_conference()
    result = {}
    for conference, field in fields.items():
        teams = set(teams_by_conference.get(conference, ()))
        games = [pair for pair in quarterfinals if pair is not None and set(pair) <= teams]
        if len(games) != 2:
            result[conference] = field
            continue
        (host_one, seed_four), (host_two, seed_three) = sorted(games, key=lambda pair: record(pair[0]), reverse=True)
        result[conference] = [host_one, host_two, seed_three, seed_four]
    return result


def _cup_bracket_payload(storage: FeatureStorage, s3, predictions_table, season_inputs: dict) -> dict | None:
    """The NBA Cup knockout as one simulated run (library.serving.
    bracket_simulation), started from the real knockout games so far.
    Seeded from the real quarterfinals once they're set, else from each
    team's projected group record. None if this season's groups aren't in
    CUP_GROUPS yet."""
    season = season_inputs["current_season"]
    cup_wins, cup_losses = season_inputs["cup_wins"], season_inputs["cup_losses"]
    fields = season_simulation.project_cup_knockout_field(
        season, cup_wins, cup_losses, season_inputs["remaining_cup_games"], season_inputs["current_ratings"],
        head_to_head=season_inputs["cup_head_to_head"], point_differential=season_inputs["cup_point_differential"],
    )
    if fields is None:
        return None

    def record(team: str) -> tuple[int, int, int]:
        return (cup_wins.get(team, 0), -cup_losses.get(team, 0), season_inputs["cup_point_differential"].get(team, 0))

    def tiebreak(team_a: str, team_b: str) -> str | None:
        if record(team_a) == record(team_b):
            return None
        return team_a if record(team_a) > record(team_b) else team_b

    events = bracket_projection.real_postseason_events(storage, SPORT, season, _is_cup_knockout_game)
    fields = _with_real_quarterfinals(fields, events, record)
    real = RealPostseason(events, bracket_projection.logged_home_probability(event_prediction, storage, s3, predictions_table, logger))
    engine = BracketSimulation(
        real, elo_rules(season_inputs["current_ratings"]), tiebreak=tiebreak, home_edge=season_inputs["home_edge"],
    )
    conference_of = {team: conference for conference, field in fields.items() for team in field}
    topology = season_simulation.cup_bracket_topology(fields, season_simulation.DEFAULT_HOME_ADVANTAGE)
    bracket = engine.run(topology, CUP_ROUND_ODDS_COLUMNS, group_of=conference_of.get)
    return enrich_bracket_team_names(storage, SPORT, bracket)


# Single games; every other round is best-of-7.
SINGLE_GAME_ROUNDS = {"Play-In", "Play-In Elimination"}
FINALS_ROUND = "NBA Finals"
ROUND_ODDS_COLUMNS = [
    ("Playoffs", "Conference Quarterfinals"), ("2nd round", "Conference Semifinals"),
    ("Conf finals", "Conference Finals"), ("Finals", FINALS_ROUND), ("Title", None),
]


def _matchup_rules(ratings: dict[str, float]):
    return elo_rules(ratings, lambda round_name: 1 if round_name in SINGLE_GAME_ROUNDS else 4)


def _conference_rounds(play_round, direct_seeds: list[str], play_in_seeds: list[str], home_advantage: float):
    """One conference: the Play-In (7v8 and 9v10, then 7v8's loser against
    9v10's winner), then the fixed, no-reseed 8-team bracket. Returns
    (rounds, champion)."""
    seed_7, seed_8, seed_9, seed_10 = play_in_seeds
    game1, (game1_advancing,) = play_round("Play-In", [(seed_7, seed_8, 7, 8)], home_advantage)
    game2, (game2_advancing,) = play_round("Play-In", [(seed_9, seed_10, 9, 10)], home_advantage)
    seven = game1_advancing[0]
    game1_loser, game1_loser_seed = (seed_8, 8) if seven == seed_7 else (seed_7, 7)
    game3, (game3_advancing,) = play_round(
        "Play-In Elimination", [(game1_loser, game2_advancing[0], game1_loser_seed, game2_advancing[1])], home_advantage,
    )
    field = direct_seeds + [seven, game3_advancing[0]]
    number = {team: rank + 1 for rank, team in enumerate(field)}
    one, two, three, four, five, six, seven, eight = field

    def pair(a: str, b: str):
        return (a, b, number[a], number[b])

    quarterfinals, qf = play_round(
        "Conference Quarterfinals", [pair(one, eight), pair(four, five), pair(three, six), pair(two, seven)], home_advantage,
    )
    semifinals, sf = play_round(
        "Conference Semifinals", [(qf[0][0], qf[1][0], qf[0][1], qf[1][1]), (qf[2][0], qf[3][0], qf[2][1], qf[3][1])], home_advantage,
    )
    final, (champion,) = play_round("Conference Finals", [(sf[0][0], sf[1][0], sf[0][1], sf[1][1])], home_advantage)
    # Play-In's game 2 sits above game 1: game 1's winner skips to the 2v7
    # quarterfinal at the bottom, while game 2 feeds the elimination game.
    play_in = {"round": "Play-In", "matchups": [game2["matchups"][0], game1["matchups"][0]]}
    return [play_in, game3, quarterfinals, semifinals, final], champion[0]


PLAY_IN_TYPE = 5
_PLAY_IN_SEEDS = {"7th Place vs 8th Place": (7, 8), "9th Place vs 10th Place": (9, 10)}


def _games_by_pair(events: list[dict], teams: set[str]) -> dict[frozenset, list[dict]]:
    """One conference's real games, by pair, in order."""
    pairs: dict[frozenset, list[dict]] = {}
    for event in sorted(events, key=lambda e: e.get("kickoff_time") or e.get("event_date") or ""):
        home_away = _home_and_away(event)
        if home_away is not None and set(home_away) <= teams:
            pairs.setdefault(frozenset(home_away), []).append(event)
    return pairs


def _play_in_seeds(events: list[dict], teams: set[str]) -> dict[int, str]:
    """Seeds 7-10 from the play-in games' own headlines, the better seed at home."""
    seeds = {}
    for event in events:
        home_away = _home_and_away(event)
        numbers = next((n for label, n in _PLAY_IN_SEEDS.items() if label in (event.get("tournament_note") or "")), None)
        if event.get("season_type") == PLAY_IN_TYPE and numbers is not None and home_away is not None and set(home_away) <= teams:
            seeds.update(zip(numbers, home_away))
    return seeds


def _pair_winner(games: list[dict]) -> str | None:
    for event in games:
        if event.get("status") == "completed":
            home_id, away_id = _home_and_away(event)
            return home_id if _actual_result(event)["home_won"] else away_id
    return None


def _place_series(series: list[tuple[str, str]], seeds: dict[int, str], order: list[str], later_pairs: list[frozenset]) -> dict[int, tuple[str, str]]:
    """{host seed: (host, visitor)}. A host facing the 7 or 8 seed is 2 or 1;
    the other two are 3 and 4 by who they meet next once that's known, else
    by `order`."""
    visitors = {seeds[n]: 9 - n for n in (7, 8) if n in seeds}
    placed = {visitors[visitor]: (host, visitor) for host, visitor in series if visitor in visitors}
    rest = sorted((s for s in series if s not in placed.values()), key=lambda s: order.index(s[0]) if s[0] in order else len(order))
    if len(rest) != 2:
        return placed

    def meet(host_seed: int, series_: tuple[str, str]) -> bool:
        return host_seed in placed and any(pair & set(placed[host_seed]) and pair & set(series_) for pair in later_pairs)

    # The winner of 1v8 meets 4v5's, 2v7's meets 3v6's.
    if meet(1, rest[0]) or meet(2, rest[1]):
        rest.reverse()
    return placed | {3: rest[0], 4: rest[1]}


def _real_seeds(order: list[str], events: list[dict], teams: set[str]) -> list[str]:
    """`order`'s ten seeds with the real ones in place: 7-10 from the
    play-in, 1-6 from the first-round series (Game 1's host is the better
    seed)."""
    seeds = _play_in_seeds(events, teams)
    play_in = _games_by_pair([e for e in events if e.get("season_type") == PLAY_IN_TYPE], teams)
    series = _games_by_pair([e for e in events if e.get("season_type") == POSTSEASON_TYPE], teams)
    first_round = [_home_and_away(games[0]) for games in list(series.values())[:4]]
    first_round = [pair for i, pair in enumerate(first_round) if not any(set(pair) & set(other) for other in first_round[:i])]

    winner_78 = _pair_winner(play_in.get(frozenset(filter(None, (seeds.get(7), seeds.get(8)))), []))
    if winner_78 is not None and len(first_round) == 4:
        eight = next((v for _, v in first_round if v in seeds.values() and v != winner_78), None)
        bracket_seeds = {7: winner_78, **({8: eight} if eight else {})}
        for host_seed, (host, visitor) in _place_series(first_round, bracket_seeds, order, list(series)[4:]).items():
            seeds[host_seed] = host
            if host_seed > 2:
                seeds[9 - host_seed] = visitor
    spare = [team for team in order if team not in seeds.values()]
    return [seeds[n] if n in seeds else spare.pop(0) for n in range(1, len(order) + 1)]


def _bracket_payload(
    storage: FeatureStorage, s3, predictions_table, season_inputs: dict, simulation: dict[str, dict],
) -> dict:
    """The full NBA playoff bracket (both conferences, play-in included,
    plus the Finals) as one simulated run -- see library.serving.
    bracket_simulation. Seeds from the real play-in and first-round games
    where they're set (_real_seeds), else from real wins once the regular
    season is over, else from simulate_season's projected_wins."""
    if not season_inputs["remaining_games"]:
        wins = season_inputs["wins"]
    else:
        wins = {team_id: projection["projected_wins"] for team_id, projection in simulation.items()}
    point_differential = season_inputs["point_differential"]
    conferences = season_simulation._teams_by_conference()
    conference_of = {team: conference for conference, teams in conferences.items() for team in teams}
    home_advantage = season_simulation.DEFAULT_HOME_ADVANTAGE
    events = bracket_projection.real_postseason_events(
        storage, SPORT, season_inputs["current_season"], lambda event: event.get("season_type") in POSTSEASON_TYPES,
    )
    seeded = {}
    for conference, teams in conferences.items():
        seeds = season_simulation._seed_conference(teams, wins, point_differential, season_inputs.get("head_to_head"))
        seeds = _real_seeds(seeds[:season_simulation.PLAY_IN_FIELD_SIZE], events, set(teams))
        seeded[conference] = (seeds[:season_simulation.DIRECT_PLAYOFF_SEEDS], seeds[season_simulation.DIRECT_PLAYOFF_SEEDS:season_simulation.PLAY_IN_FIELD_SIZE])

    def record(team: str) -> tuple:
        return (wins.get(team, 0), point_differential.get(team, 0))

    def topology(play_round) -> dict:
        rounds_by_conference, champions = {}, []
        for conference, (direct_seeds, play_in_seeds) in seeded.items():
            rounds_by_conference[conference], champion = _conference_rounds(play_round, direct_seeds, play_in_seeds, home_advantage)
            champions.append(champion)
        # Home court in the Finals goes to the better regular-season record.
        home, away = sorted(champions, key=record, reverse=True)
        finals, (winner,) = play_round(FINALS_ROUND, [(home, away, None, None)], home_advantage)
        return {"conferences": rounds_by_conference, "finals": finals["matchups"][0], "champion": winner[0]}

    def tiebreak(team_a: str, team_b: str) -> str | None:
        if record(team_a) == record(team_b):
            return None
        return team_a if record(team_a) > record(team_b) else team_b

    real = RealPostseason(events, bracket_projection.logged_home_probability(event_prediction, storage, s3, predictions_table, logger))
    engine = BracketSimulation(
        real, _matchup_rules(season_inputs["current_ratings"]), tiebreak=tiebreak, home_edge=season_inputs["home_edge"],
    )
    bracket = engine.run(topology, ROUND_ODDS_COLUMNS, group_of=conference_of.get)
    return enrich_bracket_team_names(storage, SPORT, bracket)


def _is_bracket_event(event: dict) -> bool:
    """A playoff/play-in game or any NBA Cup game (group play or knockout)."""
    return event.get("season_type") in POSTSEASON_TYPES or (event.get("tournament_note") or "").startswith("NBA Cup")


def postseason_active(storage: FeatureStorage) -> bool:
    """Whether the daily schedule should rebuild the projection today -- during the playoffs or the NBA Cup."""
    return bracket_projection.postseason_active(storage, SPORT, _is_bracket_event)


def build_season_projection(storage: FeatureStorage, s3, predictions_table) -> dict:
    model_cache: dict = {}

    season_inputs = _season_standings_inputs(storage)
    simulation = season_simulation.simulate_season(
        season_inputs["wins"], season_inputs["losses"], season_inputs["point_differential"],
        season_inputs["remaining_games"], season_inputs["current_ratings"],
    )

    # division lets the frontend group standings by division (see
    # season_page.dart) -- informational only for NBA, no seeding benefit
    # (see simulate_season). Sorted by projected_wins descending BEFORE
    # grouping, so each division's own teams are already best-to-worst
    # within their group.
    standings = sorted(
        (
            {
                "team_id": team_id,
                "division": TEAM_DIVISIONS.get(team_id),
                "wins": season_inputs["wins"].get(team_id, 0),
                "losses": season_inputs["losses"].get(team_id, 0),
                **projection,
            }
            for team_id, projection in simulation.items()
        ),
        key=lambda row: row["projected_wins"],
        reverse=True,
    )
    standings = enrich_team_standings(storage, SPORT, standings)

    try:
        cup = _cup_payload(storage, season_inputs)
    except Exception:
        logger.exception("Failed to build NBA Cup projection")
        cup = None

    try:
        cup_bracket = _cup_bracket_payload(storage, s3, predictions_table, season_inputs)
    except Exception:
        logger.exception("Failed to build NBA Cup bracket")
        cup_bracket = None

    try:
        leaderboards = _leaderboards(storage, s3, model_cache, season_inputs)
    except Exception:
        logger.exception("Failed to build season leaderboards")
        leaderboards = None

    try:
        bracket = _bracket_payload(storage, s3, predictions_table, season_inputs, simulation)
    except Exception:
        logger.exception("Failed to build season bracket")
        bracket = None
    if not season_inputs["remaining_games"]:
        bracket_projection.apply_bracket_odds(
            standings, bracket, {"Playoffs": "playoff_probability", "Title": "championship_probability"},
        )

    return {
        "sport": SPORT,
        "season": season_inputs["current_season"],
        "standings": standings,
        "cup": cup,
        "cup_bracket": cup_bracket,
        "leaderboards": leaderboards,
        "bracket": bracket,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def run_scheduled(storage: FeatureStorage, model_bucket, predictions_table) -> dict:
    """Entry point for Terraform/scheduler-nba-season-projection.tf's
    weekly EventBridge Scheduler -> Lambda direct invoke -- computes
    build_season_projection() once and writes it to S3 instead of
    returning it through API Gateway. Not wrapped in the same try/except
    handler.py's API-Gateway-triggered routes use: there's no HTTP caller
    waiting on a status code here, so a real failure should propagate and
    show up as a Lambda error/CloudWatch alarm, not get silently reshaped
    into a 500 nobody reads.

    _bracket_payload reads/writes real playoff/play-in games' logged
    predictions through predictions_table, the same table
    event_prediction.py's own compute_and_cache_event uses."""
    result = build_season_projection(storage, model_bucket, predictions_table)
    model_bucket.put_json(season_projection_key(SPORT), result)
    logger.info("Wrote season projection for %s to S3", SPORT)
    return {"status": "ok"}
