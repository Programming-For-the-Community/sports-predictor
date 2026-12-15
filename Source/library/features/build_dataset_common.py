"""
Shared feature-engineering build_dataset.py boilerplate (nfl/nba/ncaafb/
ncaambb -- confirmed byte-identical before sharing here, aside from
ncaafb's own build_player_dataset, which additionally threads team
coordinates through build_player_features and stays local for that
reason). Each sport's own build_event_features stays per-sport;
build_team_event_rows drives all four, with NFL/NCAAFB also passing
`leaders` for their QB/RB/WR leader histories.

Each sport's own build_dataset.py keeps `build_player_dataset`/
`_write_parquet`/`_lookback_since_date` under their original, tested
names (called directly by each sport's own test_build_dataset.py, no
attribute-patching involved), delegating to the functions below via thin
wrappers with their own SPORT/build_player_features/logger baked in.
"""
import io
import json
import os
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta

import pandas as pd

from library.features import elo, matchup
from library.features.box_history import paired_row
from library.features.common import TEAM_HISTORY_GAMES

LOG_INTERVAL = 20000  # rows between progress log lines


@dataclass
class _PlayerRowContext:
    """Per-dataset context shared across all players' rows in get_player_rows."""
    events_by_key: dict[str, dict]
    elo_ratings: dict[str, dict[str, float]]
    previous_event_dates: dict[tuple[str, str], str | None]
    window: int
    build_player_features_fn: Callable
    logger: object
    total: int
    sport: str
    matchup_lookup: matchup.MatchupLookup


def group_player_games_by_player(player_games: list[dict]) -> dict[str, list[dict]]:
    by_player: dict[str, list[dict]] = defaultdict(list)
    for game in player_games:
        by_player[game["entity_id"]].append(game)
    for games in by_player.values():
        games.sort(key=lambda g: g.get("event_date", ""))
    return by_player


def team_previous_event_dates(events: list[dict]) -> dict[tuple[str, str], str | None]:
    """Maps (team_id, event_key) -> that team's previous event's date."""
    by_team: dict[str, list[dict]] = defaultdict(list)
    for event in events:
        for participant in event.get("participants", []):
            by_team[participant["entity_id"]].append(event)

    previous_dates: dict[tuple[str, str], str | None] = {}
    for team_id, team_events in by_team.items():
        team_events.sort(key=lambda e: e.get("event_date", ""))
        previous_date = None
        for event in team_events:
            previous_dates[(team_id, event["event_key"])] = previous_date
            previous_date = event.get("event_date")
    return previous_dates


def index_team_game_stats(team_game_stats: list[dict]) -> dict[tuple[str, str], dict]:
    # One row per (event, team), keyed for direct lookup.
    return {(row["event_key"], row["team_id"]): row for row in team_game_stats}


def group_player_games_by_event_and_team(player_games: list[dict]) -> dict[tuple[str, str], list[dict]]:
    by_event_team: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for game in player_games:
        by_event_team[(game["event_key"], game["team_id"])].append(game)
    return by_event_team


def _leader_position_games(
    team_games: list[dict], leaders: dict[str, Callable], leader_history: dict[str, dict[str, list[dict]]],
    window: int, identified: list[tuple[str, dict]],
) -> dict[str, list[dict]]:
    """{position: that team's leader's prior games, most-recent-first},
    empty for a position with no identifiable leader. Each identified
    leader game is appended to `identified`."""
    position_games = {}
    for position, identify in leaders.items():
        game = identify(team_games)
        if game:
            identified.append((position, game))
            position_games[position] = leader_history[position][game["entity_id"]][-window:][::-1]
        else:
            position_games[position] = []
    return position_games


def _home_away_ids(event: dict) -> tuple[str, str] | None:
    participants = event.get("participants", [])
    home = next((p for p in participants if p.get("role") == "home"), None)
    away = next((p for p in participants if p.get("role") == "away"), None)
    return (home["entity_id"], away["entity_id"]) if home is not None and away is not None else None


def _fold_into_team_history(
    event: dict, team_ids: tuple[str, str], team_history: dict[str, list[dict]],
    team_box_history: dict[str, list[dict]], box_by_event_team: dict,
) -> None:
    """Appends the event, and each side's box row paired with its opponent's."""
    for team_id, opponent_id in (team_ids, team_ids[::-1]):
        team_history[team_id].append(event)
        box_row = box_by_event_team.get((event["event_key"], team_id))
        if box_row:
            team_box_history[team_id].append(paired_row(event, box_row, box_by_event_team.get((event["event_key"], opponent_id))))


def build_team_event_rows(
    events: list[dict], team_game_stats: list[dict], window: int, build_event_features: Callable, logger,
    *, sport: str, player_games: list[dict] = (), leaders: dict[str, Callable] | None = None,
) -> list[dict]:
    """One event-feature row per event with both a home and an away side,
    built in a single chronological pass: each team's own game and box-score
    histories grow one game at a time rather than being re-filtered from the
    full history for every game.

    `leaders` ({position: identify_fn}) also passes each side's identified
    leader's prior games as home_position_games/away_position_games. Leader
    history is keyed by player entity_id, so it follows a player across a
    trade. Box histories are paired with each game's opponent row
    (library.features.box_history) and run TEAM_HISTORY_GAMES deep.

    Also logs the sport's Elo constant sweep (library.features.elo)."""
    elo.log_sweep(sport, events, logger)
    team_game_stats_by_event_team = index_team_game_stats(team_game_stats)
    player_games_by_event_team = group_player_games_by_event_and_team(player_games) if leaders else {}
    leader_history: dict[str, dict[str, list[dict]]] = {position: defaultdict(list) for position in leaders or {}}
    elo_ratings, _ = elo.sport_elo_ratings(sport, events)  # only the pre-game side is used here
    events_ascending = sorted(events, key=lambda e: e.get("event_date", ""))

    team_history: dict[str, list[dict]] = defaultdict(list)  # ascending, grows as we go
    team_box_history: dict[str, list[dict]] = defaultdict(list)
    total = len(events_ascending)
    rows = []
    for i, event in enumerate(events_ascending, start=1):
        ids = _home_away_ids(event)
        if ids is None:
            logger.debug("Skipping event %s -- missing home/away role", event.get("event_key"))
            continue

        home_id, away_id = ids
        identified: list[tuple[str, dict]] = []
        leader_kwargs = {
            f"{side}_position_games": _leader_position_games(
                player_games_by_event_team.get((event["event_key"], team_id), []), leaders, leader_history, window,
                identified,
            )
            for side, team_id in (("home", home_id), ("away", away_id))
        } if leaders else {}
        # Most-recent-first, capped at TEAM_HISTORY_GAMES.
        rows.append(build_event_features(
            event, elo_ratings, team_history[home_id][-TEAM_HISTORY_GAMES:][::-1], team_history[away_id][-TEAM_HISTORY_GAMES:][::-1], window,
            home_team_box_stats=team_box_history[home_id][-TEAM_HISTORY_GAMES:][::-1],
            away_team_box_stats=team_box_history[away_id][-TEAM_HISTORY_GAMES:][::-1],
            **leader_kwargs,
        ))

        _fold_into_team_history(event, ids, team_history, team_box_history, team_game_stats_by_event_team)
        for position, game in identified:
            leader_history[position][game["entity_id"]].append(game)

        if i % 500 == 0 or i == total:
            logger.info("Built event features: %d/%d", i, total)

    return rows


def build_player_dataset(
    storage, sport: str, window: int, build_player_features_fn, logger,
    since_date: str | None = None, filter_fn=None, events: list[dict] | None = None,
) -> list[dict]:
    """Same incremental-history approach as each sport's own
    build_event_dataset, per player instead of per team. filter_fn (e.g.
    is_real_franchise_matchup) is optional -- nba/nfl exclude exhibition
    games this way, ncaambb doesn't need to (no exhibition concept).
    `events` skips loading them when the caller already has them."""
    if events is None:
        events = storage.get_all_events(sport, since_date=since_date)
    if filter_fn is not None:
        events = [e for e in events if filter_fn(e)]
    events_by_key = {event["event_key"]: event for event in events}
    elo_ratings, _ = elo.sport_elo_ratings(sport, events)  # only the pre-game side is used here
    previous_event_dates = team_previous_event_dates(events)

    player_games = storage.get_all_player_game_stats(sport, since_date=since_date)
    logger.info("Loaded %d player-game rows", len(player_games))

    games_by_player = group_player_games_by_player(player_games)

    context = _PlayerRowContext(
        events_by_key, elo_ratings, previous_event_dates, window,
        build_player_features_fn, logger, len(player_games),
        sport, matchup.InMemoryMatchupLookup(events, player_games),
    )
    rows: list[dict] = []
    seen = 0  # rows examined, including skipped ones
    skipped = 0
    for games in games_by_player.values():
        history: list[dict] = []  # ascending, grows as we go
        seen, skipped = get_player_rows(games, history, rows, context, seen, skipped)

    return rows


def get_player_rows(
    games: list[dict], history: list[dict], rows: list[dict], context: _PlayerRowContext,
    seen: int, skipped: int,
) -> tuple[int, int]:
    """Appends one player's feature rows (in chronological order) to rows.
    Returns the updated (seen, skipped) counters."""
    for game in games:
        event = context.events_by_key.get(game["event_key"])
        participants = event.get("participants", []) if event else []
        has_home_and_away = any(p.get("role") == "home" for p in participants) and any(
            p.get("role") == "away" for p in participants
        )
        if not has_home_and_away:
            context.logger.debug(
                "Skipping player-game %s -- event missing or missing home/away role", game["event_key"],
            )
            skipped += 1
        else:
            prior = history[-context.window:][::-1]  # most-recent-first, capped at window
            own_previous_event_date = context.previous_event_dates.get((game["team_id"], game["event_key"]))
            row = context.build_player_features_fn(
                game, prior, event, context.elo_ratings, own_previous_event_date, context.window,
            )
            row.update(matchup.matchup_columns(
                context.sport, game, matchup.opponent_in(event, game["team_id"]), prior, context.matchup_lookup, context.window,
                event=event,
            ))
            rows.append(row)
            history.append(game)

        seen += 1
        if seen % LOG_INTERVAL == 0 or seen == context.total:
            context.logger.info("Built player features: %d/%d (%d skipped)", seen, context.total, skipped)

    return seen, skipped


def write_parquet(rows: list[dict]) -> bytes:
    """JSON-encodes dict-valued columns (e.g. label_stat_line) before
    writing, since Parquet doesn't support raw dict values."""
    if not rows:
        return b""
    df = pd.DataFrame(rows)
    dict_columns = [key for key, value in rows[0].items() if isinstance(value, dict)]
    for col in dict_columns:
        df[col] = df[col].apply(json.dumps)
    buffer = io.BytesIO()
    df.to_parquet(buffer, engine="pyarrow", index=False)
    return buffer.getvalue()


def write_dataset(s3, key: str, rows: list[dict], label: str, logger, serialize: Callable[[list[dict]], bytes] = write_parquet) -> None:
    """Serializes rows and uploads them to s3://{s3.bucket}/{key}, raising
    instead of overwriting the existing dataset with an empty one. Clears
    `rows` once serialized so a large row list isn't held in memory during
    the upload."""
    if not rows:
        raise RuntimeError(f"{label} produced 0 rows -- refusing to overwrite s3://{s3.bucket}/{key} with an empty dataset")
    row_count = len(rows)
    logger.info("Writing %d %s rows to Parquet...", row_count, label)
    body = serialize(rows)
    rows.clear()
    s3.put_bytes(key, body, content_type="application/octet-stream")
    logger.info("Wrote %d %s rows to s3://%s/%s", row_count, label, s3.bucket, key)


def lookback_since_date() -> str | None:
    """Converts TRAINING_LOOKBACK_SEASONS (a season count) into an
    approximate since_date FeatureStorage's GSI queries can filter on --
    unset (the common case today) means unbounded, same as before this
    existed. 366 days/season is deliberately generous (never trims a
    genuinely in-window season for being a day short)."""
    lookback = os.environ.get("TRAINING_LOOKBACK_SEASONS")
    if not lookback:
        return None
    return (date.today() - timedelta(days=int(lookback) * 366)).isoformat()
