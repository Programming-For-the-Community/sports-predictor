"""
Shared live score/status cache logic for a UTC-scoreboard-per-day, ESPN-
sourced head-to-head sport (nfl/nba/ncaafb/ncaambb -- confirmed byte-for-
byte identical across all 4 before sharing here). Never writes to
DynamoDB -- this is a short-lived, UI-display-only cache in S3, refreshed
on each sport's own EventBridge schedule and read back by that sport's own
GET /{sport}/live-scores.

PGA and F1 are NOT consolidated here -- confirmed genuinely different
shapes (PGA has no boxscore-equivalent endpoint and polls on tee/match-time
signals; F1 does a cross-provider ESPN<->Jolpica join by name/date), see
each sport's own live_scores.py docstring.

Each per-sport live_scores.py keeps its own `LIVE_SCORES_CACHE_KEY`/
`_COMPOUND_KEY_SPLITS`/`BOXSCORE_MAX_WORKERS` config plus thin `refresh`/
`get_live_scores`/`_live_player_stats`/`_get_cache`/`_put_cache` wrappers
that pass that config in here -- `refresh`/`get_live_scores` stay real,
independently patchable module-level functions on each sport's own module
(handler.py tests patch them by attribute), rather than being collapsed
into one shared callable.
"""
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

from botocore.exceptions import ClientError

from library.aws.account import get_account_id
from library.http.espn import espn_scoreboard_date
from library.normalize.espn import boxscore_to_player_game_stats
from library.parsing import parse_number, us_eastern_date
from library.serving.live_window import POLL_SAFETY_CAP_AFTER_KICKOFF, parse_kickoff

logger = logging.getLogger("library.serving.live_scores_common")

# How early before a scheduled kickoff to start polling -- catches a game
# that goes live a few minutes early/on time without waiting for the
# scheduled kickoff_time to have technically arrived.
POLL_START_BEFORE_KICKOFF = timedelta(minutes=15)

# How stale the cache is allowed to look before a reader should treat it
# as "unknown" rather than trust it. Read by get_live_scores below.
STALE_AFTER = timedelta(minutes=5)

# An unchanged cache with no game in progress is rewritten this often, not
# every tick -- soon enough to miss a tick or two before STALE_AFTER.
IDLE_REWRITE_AFTER = timedelta(minutes=3)

# Eastern event dates refresh reads scheduled events for, around today -- a
# game started last night or not yet ingested as final, through one that
# starts just after midnight.
SCHEDULED_DAYS_BACK = 2
SCHEDULED_DAYS_AHEAD = 1


def get_cache(s3, bucket: str, cache_key: str) -> dict | None:
    try:
        response = s3.get_object(Bucket=bucket, Key=cache_key, ExpectedBucketOwner=get_account_id())
        return json.loads(response["Body"].read())
    except (ClientError, json.JSONDecodeError):
        return None  # cache miss or malformed entry -- treat as "nothing cached yet"


def put_cache(s3, bucket: str, cache_key: str, payload: dict) -> None:
    s3.put_object(
        Bucket=bucket, Key=cache_key,
        Body=json.dumps(payload), ContentType="application/json",
        ExpectedBucketOwner=get_account_id(),
    )


def _put_if_due(s3, bucket: str, cache_key: str, events: dict, previous: dict, now: datetime) -> None:
    """Writes the cache unless no game is in progress, nothing changed and
    the stored copy is younger than IDLE_REWRITE_AFTER."""
    idle = not any(state.get("live") for state in events.values())
    if idle and events == previous.get("events") and "fetched_at" in previous:
        if now - datetime.fromisoformat(previous["fetched_at"]) < IDLE_REWRITE_AFTER:
            return
    put_cache(s3, bucket, cache_key, {"fetched_at": now.isoformat(), "events": events})


def candidate_events(scheduled_events: list[dict], now: datetime, already_completed: set[str]) -> list[dict]:
    """Events worth checking against ESPN's live scoreboard this cycle --
    status "scheduled" per the once-daily batch ingest (not literally
    "hasn't started"), within the plausible live window, and not already
    confirmed completed by a prior refresh cycle (already_completed)."""
    candidates = []
    for event in scheduled_events:
        event_id = event["event_id"]
        if event_id in already_completed:
            continue
        kickoff_time = event.get("kickoff_time")
        if kickoff_time is None:
            continue
        kickoff = parse_kickoff(kickoff_time)
        if kickoff - POLL_START_BEFORE_KICKOFF <= now <= kickoff + POLL_SAFETY_CAP_AFTER_KICKOFF:
            candidates.append(event)
    return candidates


def extract_live_state(espn_event: dict) -> dict:
    competition = espn_event["competitions"][0]
    status_type = competition.get("status", {}).get("type", {})
    scores = {c.get("homeAway"): parse_number(c.get("score")) for c in competition.get("competitors", [])}
    state = {
        "live": status_type.get("state") == "in",
        "completed": bool(status_type.get("completed")),
        "detail": status_type.get("shortDetail"),
        "home_score": scores.get("home"),
        "away_score": scores.get("away"),
    }
    situation = _football_situation(competition) if state["live"] else None
    if situation is not None:
        state["situation"] = situation
    return state


def _football_situation(competition: dict) -> dict | None:
    """Which side has the ball, and the down, from ESPN's `situation` block
    -- football only, and only while a play is pending (absent pre-game, at
    breaks, during reviews and after the game). `possession` is ESPN's team
    id, mapped here to "home"/"away"."""
    situation = competition.get("situation")
    if not isinstance(situation, dict):
        return None
    sides = {}
    for competitor in competition.get("competitors", []):
        team_id = competitor.get("id") or (competitor.get("team") or {}).get("id")
        if team_id is not None:
            sides[str(team_id)] = competitor.get("homeAway")
    possession_id = situation.get("possession")
    possession = sides.get(str(possession_id)) if possession_id is not None else None
    down_distance = situation.get("shortDownDistanceText")
    field_position = situation.get("possessionText")
    if possession not in ("home", "away"):
        possession = None
    if possession is None and not down_distance:
        return None
    return {
        "possession": possession,
        "down_distance": down_distance if isinstance(down_distance, str) and down_distance else None,
        "field_position": field_position if isinstance(field_position, str) and field_position else None,
        "red_zone": situation.get("isRedZone") is True,
    }


def _numeric_stats(stat_line: dict) -> dict:
    """Only the numeric values -- ESPN sends placeholders like "--" for some
    rows, which the app can't read as a stat."""
    return {key: value for key, value in stat_line.items() if isinstance(value, (int, float)) and not isinstance(value, bool)}


def live_player_stats(
    client, sport: str, event_id: str, compound_key_splits: dict[str, tuple[str, str]], parse_boxscore=None,
) -> dict[str, dict]:
    """Best-effort entity_id -> stat_line for one currently-live event,
    from ESPN's own boxscore/summary endpoint. Empty on any fetch/parse
    failure rather than raising, so one bad event doesn't cost every
    other live event its own score/stat refresh this tick.
    `parse_boxscore(summary, sport)` replaces the shared ESPN box-score
    parser for a sport with its own (NHL)."""
    try:
        summary = client.get_summary(event_id)
        if parse_boxscore is not None:
            stats_items, _ = parse_boxscore(summary, sport)
        else:
            stats_items, _ = boxscore_to_player_game_stats(summary, sport, compound_key_splits)
        lines = {item["entity_id"]: _numeric_stats(item["stat_line"]) for item in stats_items}
        return {entity_id: line for entity_id, line in lines.items() if line}
    except Exception:
        logger.exception("Failed fetching live box score for event %s -- omitting player_stats this tick", event_id)
        return {}


def refresh(
    storage, s3, bucket: str, client, sport: str, cache_key: str,
    compound_key_splits: dict[str, tuple[str, str]], boxscore_max_workers: int = 10, parse_boxscore=None,
) -> dict:
    """Called on every LiveScoreRefresh tick. Reads already-ingested events
    from DynamoDB and only reaches out to ESPN once candidate_events finds
    something worth checking.

    A completed event's cached state is carried forward here past its own
    active poll window, not just left to fall out of candidates -- ingest
    only re-fetches this sport on its own schedule, so DynamoDB's own event
    status can lag the real result by up to 24h. Until that catches up
    (this event drops out of get_all_events(status="scheduled") on its own
    once it does), this cache is the only place the frontend can still get
    the game's final score/stats from -- without carrying it forward,
    "completed" state was being overwritten out of the cache on the very
    next tick, ~60s after the game actually ended, and the event reverted
    to looking unplayed."""
    now = datetime.now(timezone.utc)

    previous = get_cache(s3, bucket, cache_key) or {}
    previous_events = previous.get("events", {})
    already_completed = {event_id for event_id, state in previous_events.items() if state.get("completed")}

    today = date.fromisoformat(us_eastern_date(now))
    scheduled_events = storage.get_all_events(
        sport, status="scheduled",
        since_date=(today - timedelta(days=SCHEDULED_DAYS_BACK)).isoformat(),
        until_date=(today + timedelta(days=SCHEDULED_DAYS_AHEAD)).isoformat(),
    )
    scheduled_event_ids = {event["event_id"] for event in scheduled_events}
    carried_over = _carried_over_events(previous_events, already_completed, scheduled_event_ids)

    candidates = candidate_events(scheduled_events, now, already_completed)
    if not candidates:
        if carried_over:
            _put_if_due(s3, bucket, cache_key, carried_over, previous, now)
        else:
            logger.info("No events in a live-poll window -- skipping ESPN call")
        return {"polled": len(carried_over)}

    espn_events_by_id = {
        e["id"]: e for date in _scoreboard_dates(candidates, now) for e in client.get_scoreboard_for_date(date).get("events", [])
    }

    events_out = dict(carried_over)
    live_event_ids = _apply_scoreboard_states(candidates, espn_events_by_id, previous_events, events_out)
    _attach_live_player_stats(
        live_event_ids, client, sport, compound_key_splits, boxscore_max_workers, events_out, parse_boxscore,
    )

    _put_if_due(s3, bucket, cache_key, events_out, previous, now)
    logger.info("Refreshed live state for %d event(s)", len(events_out))
    return {"polled": len(events_out)}


def _carried_over_events(previous_events: dict, already_completed: set[str], scheduled_event_ids: set[str]) -> dict:
    return {event_id: previous_events[event_id] for event_id in already_completed if event_id in scheduled_event_ids}


def _scoreboard_dates(candidates: list[dict], now: datetime) -> list[str]:
    """Every ESPN scoreboard date (YYYYMMDD) the candidates are listed under.
    ESPN buckets a game by its Eastern start date, so a late game still being
    played after midnight Eastern is on the previous day's scoreboard, not
    today's (real bug, 2026-09-27: a 10pm CT kickoff dropped out of the live
    cache at midnight). Usually one date; two around midnight."""
    dates = {e["event_date"].replace("-", "") for e in candidates if e.get("event_date")}
    return sorted(dates or {espn_scoreboard_date(now)})


def _apply_scoreboard_states(
    candidates: list[dict], espn_events_by_id: dict, previous_events: dict, events_out: dict,
) -> list[str]:
    """Applies each candidate's own current ESPN state into events_out (in
    place), returning the subset of event_ids ESPN confirms are actually
    live right now (worth a boxscore fetch)."""
    live_event_ids = []
    for event in candidates:
        espn_event = espn_events_by_id.get(event["event_id"])
        if espn_event is None:
            logger.warning("Candidate event %s not found on its ESPN scoreboard -- skipping", event["event_id"])
            continue
        state = extract_live_state(espn_event)
        if state["completed"] and not state["live"]:
            # The tick a game finishes, ESPN's own state is no longer
            # "in" -- this event won't land in live_event_ids below, so
            # it gets no fresh boxscore fetch this cycle. Carry forward
            # its last-fetched player_stats rather than silently losing
            # the final box score the moment the game ends: this state
            # dict is what `carried_over` copies forward on every future
            # tick once already_completed picks it up next cycle, so this
            # transition tick is the only chance to attach it at all.
            previous_state = previous_events.get(event["event_id"])
            if previous_state and previous_state.get("player_stats"):
                state["player_stats"] = previous_state["player_stats"]
        events_out[event["event_id"]] = state
        if state["live"]:
            live_event_ids.append(event["event_id"])
    return live_event_ids


def _attach_live_player_stats(
    live_event_ids: list[str], client, sport: str, compound_key_splits: dict[str, tuple[str, str]],
    boxscore_max_workers: int, events_out: dict, parse_boxscore=None,
) -> None:
    """Fetches and attaches each live event's own boxscore player_stats
    into events_out in place -- one ESPN call per event, only for events
    ESPN confirms are actually being played right now."""
    if not live_event_ids:
        return
    with ThreadPoolExecutor(max_workers=min(len(live_event_ids), boxscore_max_workers)) as executor:
        player_stats_by_event = dict(zip(
            live_event_ids,
            executor.map(
                lambda event_id: live_player_stats(client, sport, event_id, compound_key_splits, parse_boxscore),
                live_event_ids,
            ),
        ))
    for event_id, player_stats in player_stats_by_event.items():
        events_out[event_id]["player_stats"] = player_stats


def get_live_scores(s3, bucket: str, cache_key: str) -> dict:
    """Called by a sport's own GET /{sport}/live-scores. Returns
    {"events": {}} (empty, not an error) whenever there's nothing usable
    to serve -- never cached yet, or stale enough (STALE_AFTER) that it
    shouldn't be trusted."""
    cache = get_cache(s3, bucket, cache_key)
    if cache is None:
        return {"events": {}}

    fetched_at = datetime.fromisoformat(cache["fetched_at"])
    if datetime.now(timezone.utc) - fetched_at > STALE_AFTER:
        logger.warning("Live-scores cache is stale (fetched_at=%s) -- serving empty", cache["fetched_at"])
        return {"events": {}}

    return {"events": cache.get("events", {})}


class SportLiveScores:
    """One sport's live-scores cache: its S3 cache key, box-score
    compound-stat-key splits, and live box-score fetch parallelism, bound
    to the functions above."""

    def __init__(
        self, cache_key: str, compound_key_splits: dict[str, tuple[str, str]], boxscore_max_workers: int,
        parse_boxscore=None,
    ) -> None:
        self._cache_key = cache_key
        self._compound_key_splits = compound_key_splits
        self._boxscore_max_workers = boxscore_max_workers
        self._parser = {} if parse_boxscore is None else {"parse_boxscore": parse_boxscore}

    def get_cache(self, s3, bucket: str) -> dict | None:
        return get_cache(s3, bucket, self._cache_key)

    def put_cache(self, s3, bucket: str, payload: dict) -> None:
        put_cache(s3, bucket, self._cache_key, payload)

    def live_player_stats(self, client, sport: str, event_id: str) -> dict[str, dict]:
        return live_player_stats(client, sport, event_id, self._compound_key_splits, **self._parser)

    def refresh(self, storage, s3, bucket: str, client, sport: str) -> dict:
        return refresh(
            storage, s3, bucket, client, sport, self._cache_key, self._compound_key_splits, self._boxscore_max_workers,
            **self._parser,
        )

    def get_live_scores(self, s3, bucket: str) -> dict:
        return get_live_scores(s3, bucket, self._cache_key)
