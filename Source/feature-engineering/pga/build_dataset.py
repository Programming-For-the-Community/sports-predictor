"""
PGA feature engineering. Pulls every completed PGA tournament from
DynamoDB (via FeatureStorage), builds each golfer's own rolling
performance history incrementally in a single chronological pass, and
writes FIVE Parquet training datasets to S3 for the training Fargate
tasks to read: golfer_features.parquet (tournament grain -- top-10/top-5/
projected-score-to-par), round_features.parquet (golfer-round grain --
per-round score projection), cutline_features.parquet (tournament grain,
no golfer dimension -- projected cut line), match_features.parquet
(individual-match grain -- match win probability, Ryder Cup/Presidents
Cup/WGC Match Play), and cup_features.parquet (Cup grain -- team win
probability, Ryder Cup/Presidents Cup only). Also reads raw season-stats
snapshots directly from the raw data lake (RAW_BUCKET_NAME), the only one
of the datasets that needs it -- the same "read a raw non-DynamoDB S3
prefix at feature-engineering time" pattern NCAA MBB's own AP-poll-based
ranking dataset already uses.

Genuinely simpler than every head-to-head sport's own build_dataset.py:
there's no player_game_stats table to pull from -- a golfer's own past
results already live directly in events.participants (design/
DATA_SCHEMA.md), so this walks FeatureStorage.get_all_events("pga")
alone, the same call every head-to-head sport's build_player_dataset
makes to get PLAYER history, except here it doubles as the EVENT history
too, for every dataset (see build_match_and_cup_datasets' own docstring
for how match_play/cup events read that same history without feeding it).

Not scheduled -- run manually via `aws ecs run-task`. Safe to re-run at
any time: it always rebuilds all five datasets from the current DynamoDB/
raw-bucket contents and overwrites the same five S3 keys.

Required environment variables:
    EVENTS_TABLE_NAME
    AWS_REGION
    MODEL_ARTIFACTS_BUCKET_NAME
    RAW_BUCKET_NAME

Optional environment variables:
    ROLLING_WINDOW (default 5) -- tournaments of history each rolling
    average covers, see library.features.pga.DEFAULT_ROLLING_WINDOW.
    COURSE_HISTORY_WINDOW (default 5) -- past appearances AT THE SAME
    COURSE each course-fit/cut-line rolling average covers, see
    library.features.pga.DEFAULT_COURSE_HISTORY_WINDOW.
    TRAINING_LOOKBACK_SEASONS -- caps how far back FeatureStorage reads,
    via a since_date computed as roughly that many seasons before today.
    Unset (the default) reads full history, same as before this existed.

Usage:
    python build_dataset.py
"""
import io
import logging
import os
from collections import defaultdict
from datetime import date, timedelta

import pandas as pd

from library.aws import xray
from library.aws.s3_manager import S3Manager
from library.features import build_dataset_common
from library.features.pga import (
    DEFAULT_COURSE_HISTORY_WINDOW,
    build_cup_event_features,
    build_cutline_event_features,
    build_golfer_event_features,
    field_results,
    build_match_event_features,
    build_round_event_features,
    course_scoring_average,
)
from library.features.pga_form import SkillTracker, WeekBoard, completed_rounds, golfer_context, round_context
from library.storage.feature_storage import FeatureStorage
from library.storage.pga_season_stats import load_season_stat_snapshots, resolve_season_stats

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("pga-feature-engineering")

SPORT = "pga"
GOLFER_FEATURES_KEY = "pga/training-data/golfer_features.parquet"
ROUND_FEATURES_KEY = "pga/training-data/round_features.parquet"
CUTLINE_FEATURES_KEY = "pga/training-data/cutline_features.parquet"
MATCH_FEATURES_KEY = "pga/training-data/match_features.parquet"
CUP_FEATURES_KEY = "pga/training-data/cup_features.parquet"


def build_golfer_dataset(
    storage: FeatureStorage, window: int, course_window: int = DEFAULT_COURSE_HISTORY_WINDOW,
    season_stat_snapshots: list[dict] | None = None, since_date: str | None = None,
) -> list[dict]:
    """Walks completed tournaments in chronological order, growing each
    golfer's own result history one tournament at a time, capped to the
    last `window` starts -- plus a SEPARATE course-fit history keyed by
    (golfer, course_id), capped to the last `course_window` appearances
    specifically at that course (see library.features.pga.build_golfer_
    event_features's own docstring for why the same averaging function
    works unchanged for either input).

    Every participant's row is built from the SAME snapshot of history --
    a tournament's own field never sees any other golfer's result from
    that same tournament, only strictly earlier ones -- so this event's
    results are only folded into each golfer's history (both the overall
    one and the course-specific one) after every row for this event has
    already been built (the two loops below), not interleaved
    participant-by-participant.

    A course_id-less event (e.g. raw data captured before course_id was
    added to the schema -- design/DATA_SCHEMA.md) simply isn't folded
    into any course history and gets no course-fit signal of its own
    (course_results=None) -- it still gets full overall-history
    treatment, this only affects the course_* columns. season_stat_
    snapshots defaults to None (not []) so a caller with none loaded
    yet still gets every season_* column, just as an explicit missing
    value (resolve_season_stats(None or [], ...) skipped entirely,
    same effect as an empty snapshot list).

    Emits one in-tournament-progress snapshot row per already-played round
    boundary (0 rounds played i.e. pre-tournament, 1 round played, 2, ...
    up to however many rounds this golfer actually has -- a cut golfer
    stops at 2), all predicting toward the same real final outcome:
    top-10/top-5 share one literal label across every snapshot, while
    label_remaining_score_to_par shrinks per snapshot (final minus
    whatever's already been shot -- see build_golfer_event_features'
    docstring). Without this, in_tournament_progress_features' rounds_
    completed_this_week/score_to_par_this_week_so_far columns would exist
    in every row but always read 0/None, since a live serving call is the
    only place that ever passed anything else. Multiplies this dataset's
    row count by roughly (rounds played + 1) per golfer per tournament --
    expected and intentional."""
    # event_type == "field" only -- get_all_events(SPORT) now also
    # returns "match_play"/"cup" rows (library/normalize/pga_matchplay.py)
    # once any Ryder Cup/Presidents Cup/WGC Match Play data has been
    # normalized. Those don't carry stroke scores/cut fields/a real
    # golfer-count participants list at all, so processing them here
    # unfiltered would silently corrupt this dataset (e.g. a "cup" event's
    # 2-team participants list would read as a 2-golfer field_size).
    events = [e for e in storage.get_all_events(SPORT, since_date=since_date) if e.get("event_type") == "field"]
    events_ascending = sorted(events, key=lambda e: e.get("event_date", ""))
    logger.info("Loaded %d completed PGA tournaments", len(events_ascending))

    history: dict[str, list[dict]] = defaultdict(list)  # entity_id -> ascending list of result dicts
    course_history: dict[tuple[str, str], list[dict]] = defaultdict(list)  # (entity_id, course_id) -> ascending result dicts
    course_events: dict[str, list[dict]] = defaultdict(list)  # course_id -> ascending past events there
    snapshots = season_stat_snapshots or []
    tracker = SkillTracker()
    total = len(events_ascending)
    rows = []
    for i, event in enumerate(events_ascending, start=1):
        participants = event.get("participants", [])
        course_scoring = _course_scoring(event, course_events, course_window)
        week = _EventWeek(event, tracker)
        for participant in participants:
            rows.extend(_build_golfer_rows(
                event, participant, window, course_window, history, course_history, snapshots, course_scoring, week,
            ))
        for entity_id, result in field_results(event).items():
            _update_golfer_history(event, entity_id, result, history, course_history)
        _add_course_event(event, course_events)
        tracker.add_event(event)

        if i % 50 == 0 or i == total:
            logger.info("Built golfer features: %d/%d tournaments", i, total)

    return rows


def _course_scoring(
    event: dict, course_events: dict[str, list[dict]], course_window: int, round_number: int | None = None,
) -> float | None:
    """course_scoring_average over the last course_window events already
    played at this event's course."""
    course_id = event.get("course_id")
    if course_id is None:
        return None
    return course_scoring_average(course_events[course_id][-course_window:], round_number)


def _add_course_event(event: dict, course_events: dict[str, list[dict]]) -> None:
    if event.get("course_id") is not None:
        course_events[event["course_id"]].append(event)


class _EventWeek:
    """One event's skill tracker state, field strength and completed rounds,
    read before the event is folded into the tracker."""

    def __init__(self, event: dict, tracker: SkillTracker):
        participants = event.get("participants", [])
        self.tracker = tracker
        self.field_strength = tracker.field_strength(p["entity_id"] for p in participants)
        self.board = WeekBoard({p["entity_id"]: completed_rounds(p.get("result")) for p in participants})


def _build_golfer_rows(
    event: dict, participant: dict, window: int, course_window: int,
    history: dict[str, list[dict]], course_history: dict[tuple[str, str], list[dict]], snapshots: list[dict],
    course_scoring: float | None, week: _EventWeek,
) -> list[dict]:
    """This participant's own in-tournament-progress snapshot rows (one per
    already-played round boundary, k=0 pre-tournament through
    k=len(played_rounds)), built from history snapshots taken BEFORE this
    event -- see build_golfer_dataset's own docstring for why the fold-in
    happens in a separate pass, after every row for this event is built."""
    entity_id = participant["entity_id"]
    course_id = event.get("course_id")
    prior_results = history[entity_id][-window:][::-1]  # most-recent-first, capped at window
    course_results = course_history[(entity_id, course_id)][-course_window:][::-1] if course_id is not None else None
    season_stats = resolve_season_stats(snapshots, entity_id, event["event_date"]) if snapshots else None
    played_rounds = completed_rounds(participant.get("result"))
    return [
        build_golfer_event_features(
            event, participant, prior_results, window, course_results, course_window, season_stats,
            played_rounds[:k] or None, course_field_avg_per_round=course_scoring,
            context=golfer_context(week.tracker, week.board, entity_id, k, week.field_strength, course_scoring),
        )
        for k in range(len(played_rounds) + 1)
    ]


def _update_golfer_history(
    event: dict, entity_id: str, result: dict, history: dict[str, list[dict]], course_history: dict[tuple[str, str], list[dict]],
) -> None:
    """Folds this golfer's own now-final result (see field_results) into
    history/course_history in place, once every row for this event has
    already been built."""
    course_id = event.get("course_id")
    history[entity_id].append(result)
    if course_id is not None:
        course_history[(entity_id, course_id)].append(result)


def build_round_dataset(
    storage: FeatureStorage, window: int, since_date: str | None = None,
    course_window: int = DEFAULT_COURSE_HISTORY_WINDOW,
) -> list[dict]:
    """Round-level grain: per golfer per round ACTUALLY PLAYED, one row per
    point it could be forecast from (see _build_round_rows)
    (design/DATA_SCHEMA.md's participants[].result.rounds -- a cut
    golfer naturally contributes only rounds 1-2, never 3-4, no
    conditional cut-logic needed here, see library.features.pga.
    build_round_event_features's own docstring). Tracks a SECOND,
    round-number-scoped history (library.features.pga.rolling_round_
    averages) alongside the same overall per-golfer history build_golfer_
    dataset builds -- e.g. this golfer's own average ROUND 1 score across
    past tournaments, a genuinely different signal from their overall
    average (fast/slow starters, strong/weak closers).

    Same two-loop-per-tournament ordering discipline as build_golfer_
    dataset: every row for this tournament is built from history strictly
    BEFORE it, then this tournament's own rounds are folded into both
    histories only after every row is already built."""
    # event_type == "field" only -- get_all_events(SPORT) now also
    # returns "match_play"/"cup" rows (library/normalize/pga_matchplay.py)
    # once any Ryder Cup/Presidents Cup/WGC Match Play data has been
    # normalized. Those don't carry stroke scores/cut fields/a real
    # golfer-count participants list at all, so processing them here
    # unfiltered would silently corrupt this dataset (e.g. a "cup" event's
    # 2-team participants list would read as a 2-golfer field_size).
    events = [e for e in storage.get_all_events(SPORT, since_date=since_date) if e.get("event_type") == "field"]
    events_ascending = sorted(events, key=lambda e: e.get("event_date", ""))
    logger.info("Loaded %d completed PGA tournaments for round-level features", len(events_ascending))

    history: dict[str, list[dict]] = defaultdict(list)  # entity_id -> ascending result dicts (tournament-level)
    round_history: dict[tuple[str, int], list[dict]] = defaultdict(list)  # (entity_id, round_number) -> ascending round dicts
    course_history: dict[tuple[str, str], list[dict]] = defaultdict(list)  # (entity_id, course_id) -> ascending result dicts
    course_events: dict[str, list[dict]] = defaultdict(list)  # course_id -> ascending past events there
    tracker = SkillTracker()
    total = len(events_ascending)
    rows = []
    for i, event in enumerate(events_ascending, start=1):
        participants = event.get("participants", [])
        course_scoring = {n: _course_scoring(event, course_events, course_window, n) for n in range(1, 5)}
        week = _EventWeek(event, tracker)
        for participant in participants:
            course_results = _course_results(event, participant["entity_id"], course_history, course_window)
            rows.extend(_build_round_rows(
                event, participant, window, history, round_history, course_scoring, week, course_results,
            ))
        for entity_id, result in field_results(event).items():
            _update_round_history(entity_id, result, history, round_history)
            if event.get("course_id") is not None:
                course_history[(entity_id, event["course_id"])].append(result)
        _add_course_event(event, course_events)
        tracker.add_event(event)

        if i % 50 == 0 or i == total:
            logger.info("Built round features: %d/%d tournaments", i, total)

    return rows


def _course_results(
    event: dict, entity_id: str, course_history: dict[tuple[str, str], list[dict]], course_window: int,
) -> list[dict] | None:
    course_id = event.get("course_id")
    return course_history[(entity_id, course_id)][-course_window:][::-1] if course_id is not None else None


def _build_round_rows(
    event: dict, participant: dict, window: int,
    history: dict[str, list[dict]], round_history: dict[tuple[str, int], list[dict]],
    course_scoring: dict[int, float | None], week: _EventWeek, course_results: list[dict] | None,
) -> list[dict]:
    """This participant's round-level rows: for each round actually played,
    one row per point it could be forecast from (before the tournament, then
    after each earlier round), all labelled with that round's score. Built
    from history snapshots taken BEFORE this tournament -- see
    build_round_dataset's own docstring for the two-loop ordering
    discipline."""
    entity_id = participant["entity_id"]
    prior_overall = history[entity_id][-window:][::-1]
    played = completed_rounds(participant.get("result"))
    rows = []
    for index, round_result in enumerate(played):
        round_number = round_result["round"]
        prior_same_round = round_history[(entity_id, round_number)][-window:][::-1]
        for rounds_played in range(index + 1):
            rows.append(build_round_event_features(
                event, participant, round_result, prior_overall, prior_same_round, window,
                course_scoring.get(round_number), course_results,
                context=round_context(
                    week.tracker, week.board, entity_id, rounds_played, week.field_strength, course_scoring.get(round_number),
                ),
            ))
    return rows


def _update_round_history(
    entity_id: str, result: dict, history: dict[str, list[dict]], round_history: dict[tuple[str, int], list[dict]],
) -> None:
    """Folds this golfer's own now-final tournament + round results (see
    field_results) into history/round_history in place, once every row for
    this tournament has already been built."""
    history[entity_id].append(result)
    for round_result in result.get("rounds", []):
        round_history[(entity_id, round_result["round"])].append(round_result)


def build_cutline_dataset(
    storage: FeatureStorage, course_window: int = DEFAULT_COURSE_HISTORY_WINDOW, since_date: str | None = None,
) -> list[dict]:
    """Tournament-level grain (no golfer dimension at all -- a cut line
    is a property of the whole field). Includes every completed Medal-
    scoring tournament, cut or not -- train_cutline_model.py filters to
    cut_count > 0 at TRAIN time, same "filter at train time, keep the raw
    dataset complete" convention NCAAFB's own national-ranking model uses
    for its own not-every-row-is-ranked case.

    Tracks course-level cut-score history (library.features.pga.
    build_cutline_event_features's own course_avg_cut_score) -- the one
    rolling signal that makes sense at this grain, since there's no
    golfer to build a per-golfer history from here."""
    # event_type == "field" only -- get_all_events(SPORT) now also
    # returns "match_play"/"cup" rows (library/normalize/pga_matchplay.py)
    # once any Ryder Cup/Presidents Cup/WGC Match Play data has been
    # normalized. Those don't carry stroke scores/cut fields/a real
    # golfer-count participants list at all, so processing them here
    # unfiltered would silently corrupt this dataset (e.g. a "cup" event's
    # 2-team participants list would read as a 2-golfer field_size).
    events = [e for e in storage.get_all_events(SPORT, since_date=since_date) if e.get("event_type") == "field"]
    events_ascending = sorted(events, key=lambda e: e.get("event_date", ""))
    logger.info("Loaded %d completed PGA tournaments for cut-line features", len(events_ascending))

    course_history: dict[str, list[float]] = defaultdict(list)  # course_id -> ascending cut_score values
    rows = []
    for event in events_ascending:
        course_id = event.get("course_id")
        prior_course_cut_scores = course_history[course_id][-course_window:][::-1] if course_id is not None else None
        rows.append(build_cutline_event_features(event, prior_course_cut_scores, course_window))
        if course_id is not None and event.get("cut_score") is not None:
            course_history[course_id].append(event["cut_score"])

    logger.info("Built cut-line features for %d tournaments", len(rows))
    return rows


def build_match_and_cup_datasets(
    storage: FeatureStorage, window: int, since_date: str | None = None,
) -> tuple[list[dict], list[dict]]:
    """Match win-probability rows (event_type "match_play") and Cup
    (team) win-probability rows (event_type "cup") -- built together
    because they share one chronological history walk.

    PASS 1 derives each Cup's own FULL roster (every golfer who played
    ANY session, not just one match) by scanning every match_play event's
    own golfer_entity_ids, grouped by (parent_event_id, role) -- a Cup
    event's own participants only carry the two teams' final point
    totals (library/normalize/pga_matchplay.py), not a player list, so
    this is the only way to know who to average form over for the Cup
    dataset. Independent of chronological order -- a roster is fixed
    before the tournament starts regardless of which session's matches
    get walked first.

    PASS 2 is a SINGLE walk over field ("regular" stroke-play, including
    Zurich Classic) + match_play + cup events together, sorted by
    event_date, growing each golfer's own STROKE-PLAY history exactly
    the way build_golfer_dataset does (only field events feed it --
    match/Cup RESULTS are never folded in, since a won/lost/halved match
    isn't a stroke score and there isn't enough match-play history per
    golfer for a separate "match-play form" signal to mean anything
    yet). A match_play or cup event READS the current history snapshot
    for its own participants' golfers (build_match_event_features/
    build_cup_event_features average across 1+ golfers per side) but
    never WRITES into it.

    A cup event sorts at its own tournament-level start date -- the same
    date as its OWN Thursday session, i.e. strictly BEFORE any of that
    Cup's own matches are walked -- which is the correct behavior for a
    Cup-outcome prediction (pre-tournament form only, not results that
    happened mid-tournament)."""
    events = storage.get_all_events(SPORT, since_date=since_date)
    field_events = [e for e in events if e.get("event_type") == "field"]
    match_events = [e for e in events if e.get("event_type") == "match_play"]
    cup_events = [e for e in events if e.get("event_type") == "cup"]
    logger.info(
        "Loaded %d field, %d match-play, and %d cup event(s) for match/cup features",
        len(field_events), len(match_events), len(cup_events),
    )

    cup_rosters = _build_cup_rosters(match_events)

    timeline = sorted(field_events + match_events + cup_events, key=lambda e: e.get("event_date", ""))
    history: dict[str, list[dict]] = defaultdict(list)
    match_rows, cup_rows = [], []
    for event in timeline:
        _process_timeline_event(event, cup_rosters, history, window, match_rows, cup_rows)

    logger.info("Built %d match rows and %d cup rows", len(match_rows), len(cup_rows))
    return match_rows, cup_rows


def _build_cup_rosters(match_events: list[dict]) -> dict[str, dict[str, set]]:
    """{parent_event_id: {"home": {golfer_id, ...}, "away": {...}}} -- a
    Cup's own full roster (every golfer who played ANY session), derived
    from scanning every match_play event's own golfer_entity_ids -- see
    build_match_and_cup_datasets' own docstring for why this is the only
    way to know a Cup's own roster."""
    cup_rosters: dict[str, dict[str, set]] = defaultdict(lambda: defaultdict(set))
    for match_event in match_events:
        parent_id = match_event.get("parent_event_id")
        if parent_id is None:
            continue
        for participant in match_event.get("participants", []):
            role = participant.get("role")
            if role is None:
                continue
            cup_rosters[parent_id][role].update(participant.get("golfer_entity_ids", []))
    return cup_rosters


def _process_timeline_event(
    event: dict, cup_rosters: dict[str, dict[str, set]], history: dict[str, list[dict]], window: int,
    match_rows: list[dict], cup_rows: list[dict],
) -> None:
    """One timeline entry -- folds a field event's own results into
    history, or builds+appends a match_play/cup row from the current
    history snapshot (never folding match/Cup results back in -- see
    build_match_and_cup_datasets' own docstring). Mutates history/
    match_rows/cup_rows in place."""
    event_type = event.get("event_type")
    if event_type == "field":
        for entity_id, result in field_results(event).items():
            history[entity_id].append(result)
        return

    participants = event.get("participants", [])
    home = next((p for p in participants if p.get("role") == "home"), None)
    away = next((p for p in participants if p.get("role") == "away"), None)
    if home is None or away is None:
        return

    if event_type == "match_play":
        home_prior = {gid: history[gid][-window:][::-1] for gid in home.get("golfer_entity_ids", [])}
        away_prior = {gid: history[gid][-window:][::-1] for gid in away.get("golfer_entity_ids", [])}
        match_rows.append(build_match_event_features(event, home_prior, away_prior, window))
    elif event_type == "cup":
        roster = cup_rosters.get(event["event_id"], {})
        home_prior = {gid: history[gid][-window:][::-1] for gid in roster.get("home", set())}
        away_prior = {gid: history[gid][-window:][::-1] for gid in roster.get("away", set())}
        cup_rows.append(build_cup_event_features(event, home_prior, away_prior, window))


def _write_parquet(rows: list[dict]) -> bytes:
    if not rows:
        return b""
    df = pd.DataFrame(rows)
    buffer = io.BytesIO()
    df.to_parquet(buffer, engine="pyarrow", index=False)
    return buffer.getvalue()


def _write_dataset(s3: S3Manager, key: str, rows: list[dict], label: str) -> None:
    build_dataset_common.write_dataset(s3, key, rows, label, logger, serialize=_write_parquet)


def _lookback_since_date() -> str | None:
    """Converts TRAINING_LOOKBACK_SEASONS (a season count) into an
    approximate since_date FeatureStorage's GSI queries can filter on --
    unset (the common case today) means unbounded, same as before this
    existed. 366 days/season is deliberately generous (never trims a
    genuinely in-window season for being a day short)."""
    lookback = os.environ.get("TRAINING_LOOKBACK_SEASONS")
    if not lookback:
        return None
    return (date.today() - timedelta(days=int(lookback) * 366)).isoformat()


def main() -> None:
    window = int(os.environ.get("ROLLING_WINDOW", 5))
    course_window = int(os.environ.get("COURSE_HISTORY_WINDOW", DEFAULT_COURSE_HISTORY_WINDOW))
    bucket = os.environ["MODEL_ARTIFACTS_BUCKET_NAME"]
    raw_bucket = os.environ["RAW_BUCKET_NAME"]
    region = os.environ.get("AWS_REGION")
    since_date = _lookback_since_date()

    logger.info(
        "Starting PGA feature engineering (rolling window=%d tournaments, course history window=%d appearances, "
        "since_date=%s)", window, course_window, since_date or "unbounded",
    )

    storage = FeatureStorage()
    s3 = S3Manager(bucket, region=region)
    raw_s3 = S3Manager(raw_bucket, region=region)

    snapshots = load_season_stat_snapshots(raw_s3)
    logger.info("Loaded %d season-stats snapshot(s)", len(snapshots))

    golfer_rows = build_golfer_dataset(storage, window, course_window, snapshots, since_date=since_date)
    _write_dataset(s3, GOLFER_FEATURES_KEY, golfer_rows, "golfer")

    round_rows = build_round_dataset(storage, window, since_date=since_date, course_window=course_window)
    _write_dataset(s3, ROUND_FEATURES_KEY, round_rows, "round")

    cutline_rows = build_cutline_dataset(storage, course_window, since_date=since_date)
    _write_dataset(s3, CUTLINE_FEATURES_KEY, cutline_rows, "cutline")

    match_rows, cup_rows = build_match_and_cup_datasets(storage, window, since_date=since_date)
    _write_dataset(s3, MATCH_FEATURES_KEY, match_rows, "match")
    _write_dataset(s3, CUP_FEATURES_KEY, cup_rows, "cup")

    logger.info("Feature engineering complete.")


if __name__ == "__main__":
    with xray.linked_segment_from_env(f"{SPORT}-feature-engineering"):
        main()
