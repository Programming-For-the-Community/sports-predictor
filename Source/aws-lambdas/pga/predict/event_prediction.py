"""
Prediction logic for one PGA event (field/match_play/cup), and the
compute_and_cache_event background worker that populates
library.storage.prediction_cache on a cache miss.
"""
import logging
import re
from collections import defaultdict
from datetime import datetime, timezone

from boto3.dynamodb.conditions import Key

import live_features
from library.features.pga import TOURNAMENT_ROUNDS
from library.features.pga_form import ROUND_HOLES, partial_round
from library.schema.keys import event_key as build_event_key
from library.serving import event_prediction_common as common
from library.serving import model_loader
from library.serving import prediction_snapshots as snapshots
from library.serving.pga_reads import (
    CUP_MODEL_NAME,
    CUTLINE_MODEL_NAME,
    FIELD_EVENT_MODELS,
    MATCH_MODEL_NAME,
    ROUND_MODEL_NAMES,
    model_versions_for,
    rounds_fingerprint,
)
from library.storage import prediction_cache

logger = logging.getLogger("pga-predict")

SPORT = "pga"

# Matches a round model's model_key (MODEL#round-2#v3#GOLFER#1085).
# Captures the version since predicted_value itself doesn't store it.
_ROUND_MODEL_KEY_RE = re.compile(r"^MODEL#round-([1-4])#v(\d+)#GOLFER#(.+)$")
# The same row inside a snapshot: the start-of-tournament one
# (SNAPSHOT#final_pregame#...) or a round's pre-round one
# (SNAPSHOT#pre_round_2#...) -- see snapshot_event/snapshot_round.
_ROUND_SNAPSHOT_KEY_RE = re.compile(
    r"^SNAPSHOT#(final_pregame|pre_round_[1-4])#MODEL#round-([1-4])#v(\d+)#GOLFER#(.+)$"
)


def _score(
    model_cache: dict, s3, predictions_table, event_key_value: str, model_name: str, feature_row: dict, record_suffix: str,
) -> dict | None:
    return common.score_and_record(
        model_cache, s3, predictions_table, event_key_value, SPORT, model_name, feature_row, record_suffix,
    )


def _field_projected_score_to_par(
    scored: dict, golfer_row: dict, rounds_left: bool = True, partial: tuple[float, float] | None = None,
) -> dict:
    """The model outputs a REMAINING-score-to-par over the rounds not yet
    finished (see build_golfer_event_features' docstring). Adds the golfer's
    finished-round score_to_par_this_week_so_far (0 pre-tournament) to get
    the projected FINAL score; a golfer with no rounds left (cut, withdrawn,
    done) keeps their real score. For a golfer part-way through a round
    (partial = (score to par, holes played)), the holes already played
    replace their share of an even split of the remaining projection. Does
    not change what _score already recorded to predictions_table."""
    score_so_far = golfer_row.get("score_to_par_this_week_so_far") or 0
    partial_score, holes = partial if partial is not None else (0, 0)
    if not rounds_left:
        return {**scored, "value": score_so_far + partial_score}
    remaining = scored["value"]
    rounds_to_play = max(TOURNAMENT_ROUNDS - (golfer_row.get("rounds_completed_this_week") or 0), 1)
    played_share = remaining / rounds_to_play * holes / ROUND_HOLES
    return {**scored, "value": score_so_far + remaining + partial_score - played_share}


def _golfer_name(storage, entity_id: str) -> dict:
    entity = storage.get_entity(SPORT, entity_id, "player")
    if entity is None:
        return {"name": None, "country": None}
    metadata = entity.get("metadata") or {}
    return {"name": entity.get("name"), "country": metadata.get("country")}


def _actual_golfer_result(participant: dict) -> dict | None:
    """Real, already-stored result -- meaningful mid-tournament, not just
    once "completed". `rounds` is included whenever any exist, even if
    finish_position/score_to_par are still None."""
    result = participant.get("result") or {}
    rounds = result.get("rounds") or []
    if result.get("finish_position") is None and result.get("score_to_par") is None and not rounds:
        return None
    return {
        "finish_position": result.get("finish_position"),
        "score_to_par": result.get("score_to_par"),
        # Cumulative tournament strokes-so-far.
        "total_strokes": result.get("total_strokes"),
        "rounds": rounds,
        # Golfer's own ESPN status (scheduled/finished/cut/
        # made_cut_did_not_finish/withdrawn/in_progress).
        "status": result.get("status"),
        # Holes completed in the current round; meaningful only while
        # status is "in_progress".
        "thru": result.get("thru"),
    }


def _historical_round_predictions(predictions_table, event_key_value: str) -> dict[str, dict[int, dict]]:
    """{entity_id: {round_number: {"value":..., "model_version":...}}} --
    each round's locked forecast, for a round that has begun (and is never
    re-scored again).

    In order of preference: the round's own pre-round snapshot (taken an hour
    before that day's first tee time); the live row, the last forecast made
    before the round began (the newest model version's when several left
    one); the start-of-tournament snapshot. One Query per event, filtered
    client-side."""
    pre_round: dict[str, dict[int, dict]] = defaultdict(dict)
    live: dict[str, dict[int, dict]] = defaultdict(dict)
    pregame: dict[str, dict[int, dict]] = defaultdict(dict)
    for row in predictions_table.query(Key("event_key").eq(event_key_value)):
        snapshot_match = _ROUND_SNAPSHOT_KEY_RE.match(row["model_key"])
        if snapshot_match is not None:
            label, round_number = snapshot_match.group(1), int(snapshot_match.group(2))
            version, entity_id = int(snapshot_match.group(3)), snapshot_match.group(4)
            value = {"value": row["predicted_value"]["value"], "model_version": version}
            if label == snapshots.FINAL_PREGAME:
                pregame[entity_id][round_number] = value
            elif label == snapshots.pre_round_label(round_number):
                pre_round[entity_id][round_number] = value
            continue
        match = _ROUND_MODEL_KEY_RE.match(row["model_key"])
        if match is None:
            continue
        round_number, model_version, entity_id = int(match.group(1)), int(match.group(2)), match.group(3)
        current = live[entity_id].get(round_number)
        if current is None or model_version > current["model_version"]:
            # Same {"value", "model_version"} shape as _score's return value.
            live[entity_id][round_number] = {"value": row["predicted_value"]["value"], "model_version": model_version}

    merged: dict[str, dict[int, dict]] = defaultdict(dict)
    for entity_id in {*pre_round, *live, *pregame}:
        merged[entity_id] = {**pregame.get(entity_id, {}), **live.get(entity_id, {}), **pre_round.get(entity_id, {})}
    return merged


def _field_sort_key(entry: dict):
    """Ascending by projected_score_to_par (lowest = best); falls back to
    top_10_probability descending if no score model is promoted."""
    score = entry["predictions"].get("projected_score_to_par")
    if score is not None:
        return (0, score["value"])
    top10 = entry["predictions"].get("top_10_probability")
    if top10 is not None:
        return (1, -top10["value"])
    return (2, 0)


def _golfer_event_predictions(
    model_cache: dict, s3, predictions_table, event_key_value: str, entity_id: str, golfer_row: dict,
    rounds_left: bool = True, partial: tuple[float, float] | None = None,
) -> dict:
    """This golfer's own FIELD_EVENT_MODELS predictions (projected score,
    top-10/top-5 probabilities, etc.) -- a model with no promoted version
    yet is simply absent, not an error."""
    predictions = {}
    for key, model_name in FIELD_EVENT_MODELS.items():
        scored = _score(model_cache, s3, predictions_table, event_key_value, model_name, golfer_row, f"GOLFER#{entity_id}")
        if scored is not None:
            if key == "projected_score_to_par":
                scored = _field_projected_score_to_par(scored, golfer_row, rounds_left, partial)
            predictions[key] = scored
    return predictions


def _golfer_round_predictions(
    model_cache: dict, s3, predictions_table, event_key_value: str, entity_id: str, round_rows: dict[int, dict],
    participant: dict | None, historical_rounds: dict[str, dict[int, dict]], field_started: set[int] = frozenset(),
) -> dict:
    """This golfer's own round-by-round predictions, keyed "round_N" -- a
    round nobody has begun gets a fresh forecast; a round the golfer has
    played, or one the field has begun while the golfer still has golf to
    play, keeps its locked forecast from historical_rounds so the ROUND 1-4
    breakdown can show it next to the real actual."""
    round_predictions = {}
    for round_number, round_row in round_rows.items():
        scored = _score(
            model_cache, s3, predictions_table, event_key_value, ROUND_MODEL_NAMES[round_number], round_row, f"GOLFER#{entity_id}",
        )
        if scored is not None:
            round_predictions[f"round_{round_number}"] = scored

    locked_rounds = {r["round"] for r in ((participant or {}).get("result") or {}).get("rounds", [])}
    if participant is not None and live_features.has_rounds_left(participant):
        locked_rounds |= set(field_started)
    for round_number in locked_rounds:
        historical = historical_rounds.get(entity_id, {}).get(round_number)
        if historical is not None:
            round_predictions.setdefault(f"round_{round_number}", historical)
    return round_predictions


def _build_field_entry(
    storage, model_cache: dict, s3, predictions_table, event_key_value: str, entity_id: str, rows: dict,
    participant: dict | None, historical_rounds: dict[str, dict[int, dict]], field_started: set[int] = frozenset(),
) -> dict:
    rounds_left = participant is None or live_features.has_rounds_left(participant)
    partial = partial_round((participant or {}).get("result"))
    predictions = _golfer_event_predictions(
        model_cache, s3, predictions_table, event_key_value, entity_id, rows["golfer"], rounds_left, partial,
    )
    round_predictions = _golfer_round_predictions(
        model_cache, s3, predictions_table, event_key_value, entity_id, rows["rounds"], participant, historical_rounds,
        field_started,
    )
    if round_predictions:
        predictions["rounds"] = round_predictions

    entry = {"entity_id": entity_id, **_golfer_name(storage, entity_id), "predictions": predictions}
    # Not gated on status == "completed" -- meaningful throughout.
    if participant is not None:
        actual = _actual_golfer_result(participant)
        if actual is not None:
            entry["actual"] = actual
    return entry


def predict_field_event(storage, s3, predictions_table, event_id: str) -> dict:
    built = live_features.build_live_field_features(storage, SPORT, event_id)
    event = built["event"]
    event_key_value = build_event_key(SPORT, event_id)
    model_cache: dict = {}
    status = event.get("status")
    participants_by_id = {p["entity_id"]: p for p in event.get("participants", [])}
    # Skip the backfill query entirely pre-tournament (nothing to backfill).
    field_started = live_features.started_rounds(list(participants_by_id.values()))
    historical_rounds = _historical_round_predictions(predictions_table, event_key_value) if field_started else {}

    field = [
        _build_field_entry(
            storage, model_cache, s3, predictions_table, event_key_value, entity_id, rows,
            participants_by_id.get(entity_id), historical_rounds, field_started,
        )
        for entity_id, rows in built["golfer_rows"].items()
    ]
    field.sort(key=_field_sort_key)

    cutline = None
    cutline_scored = _score(model_cache, s3, predictions_table, event_key_value, CUTLINE_MODEL_NAME, built["cutline_row"], "CUTLINE")
    if cutline_scored is not None:
        cutline = {"projected_cut_score": cutline_scored}

    return {
        "sport": SPORT, "event_key": event_key_value, "event_id": event_id, "event_type": "field",
        "tournament_name": event.get("tournament_name"), "status": status,
        # Course's single-round par, for converting a to-par value into
        # an implied stroke count.
        "par": event.get("par"),
        "cutline": cutline,
        "field": field,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def _match_side_entity_type(participant: dict) -> str:
    """A team match_play participant's entity_id is a national team id
    (never in its own golfer_entity_ids); an individual/WGC participant's
    entity_id doubles as its own golfer_entity_ids[0]."""
    return "player" if participant["entity_id"] in participant.get("golfer_entity_ids", []) else "team"


def _match_side_summary(storage, participant: dict) -> dict:
    entity_type = _match_side_entity_type(participant)
    entity = storage.get_entity(SPORT, participant["entity_id"], entity_type)
    summary = {"entity_id": participant["entity_id"], "name": (entity or {}).get("name")}
    golfer_ids = participant.get("golfer_entity_ids") or []
    if entity_type == "team" and golfer_ids:
        summary["golfers"] = [{"entity_id": gid, **_golfer_name(storage, gid)} for gid in golfer_ids]
    return summary


def _cup_side_summary(storage, participant: dict) -> dict:
    entity = storage.get_entity(SPORT, participant["entity_id"], "team")
    return {"entity_id": participant["entity_id"], "name": (entity or {}).get("name")}


def _predict_two_sided_event(
    storage, event_key_value: str, event: dict, event_type: str,
    model_scored: dict | None, prediction_key: str, side_summary,
) -> dict:
    participants = event.get("participants", [])
    home = next((p for p in participants if p.get("role") == "home"), None)
    away = next((p for p in participants if p.get("role") == "away"), None)

    result = {
        "sport": SPORT, "event_key": event_key_value, "event_id": event["event_id"], "event_type": event_type,
        "tournament_name": event.get("tournament_name"), "status": event.get("status"),
        "match_format": event.get("match_format"), "session_name": event.get("session_name"),
        "home": side_summary(storage, home) if home else None,
        "away": side_summary(storage, away) if away else None,
        "predictions": {prediction_key: model_scored} if model_scored is not None else {},
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    if event.get("status") == "completed" and home is not None:
        home_result = home.get("result") or {}
        result["actual"] = {"home_won": home_result.get("won"), "halved": home_result.get("halved")}
    return result


def predict_match_event(storage, s3, predictions_table, event_id: str) -> dict:
    built = live_features.build_live_match_features(storage, SPORT, event_id)
    event = built["event"]
    event_key_value = build_event_key(SPORT, event_id)
    model_cache: dict = {}
    scored = _score(model_cache, s3, predictions_table, event_key_value, MATCH_MODEL_NAME, built["features"], "MATCH")
    return _predict_two_sided_event(
        storage, event_key_value, event, "match_play", scored, "match_win_probability", _match_side_summary,
    )


def predict_cup_event(storage, s3, predictions_table, event_id: str) -> dict:
    built = live_features.build_live_cup_features(storage, SPORT, event_id)
    event = built["event"]
    event_key_value = build_event_key(SPORT, event_id)
    model_cache: dict = {}
    scored = _score(model_cache, s3, predictions_table, event_key_value, CUP_MODEL_NAME, built["features"], "CUP")
    return _predict_two_sided_event(
        storage, event_key_value, event, "cup", scored, "cup_win_probability", _cup_side_summary,
    )


def predict_event(storage, s3, predictions_table, event_id: str) -> dict:
    """Dispatches on the stored event's own event_type. Raises
    live_features.EventNotFoundError if no such event exists;
    live_features.MalformedEventError for an unrecognized event_type or
    a shape check failure (missing home/away, no match_play session)."""
    event_key_value = build_event_key(SPORT, event_id)
    event = storage.get_event(event_key_value)
    if event is None:
        raise live_features.EventNotFoundError(f"No stored PGA event for {event_id!r}")

    event_type = event.get("event_type")
    if event_type == "field":
        return predict_field_event(storage, s3, predictions_table, event_id)
    if event_type == "match_play":
        return predict_match_event(storage, s3, predictions_table, event_id)
    if event_type == "cup":
        return predict_cup_event(storage, s3, predictions_table, event_id)
    raise live_features.MalformedEventError(f"Event {event_id!r} has an unrecognized event_type {event_type!r}")


def _tournament_not_started(event: dict) -> bool:
    """True while no golfer has played a round -- the only moment a snapshot
    can still be a genuine pre-tournament forecast."""
    return all(not ((p.get("result") or {}).get("rounds")) for p in event.get("participants", []))


def snapshot_event(storage, s3, predictions_table, event_id: str) -> int:
    """The tournament's one snapshot, taken at its start: a fresh compute,
    frozen as the event's final-pregame snapshot (first write wins). It holds
    the tournament-level forecasts AND every round's forecast, and is the only
    snapshot PGA is graded against. Does nothing for a match-play/cup event or
    once any round has been played (a snapshot then would not be pre-tournament).
    Returns rows written."""
    event_key_value = build_event_key(SPORT, event_id)
    event = storage.get_event(event_key_value)
    if event is None or event.get("event_type") != "field" or not _tournament_not_started(event):
        return 0
    started = datetime.now(timezone.utc).isoformat()
    compute_and_cache_event(storage, s3, predictions_table, event_id)
    return snapshots.snapshot_event_predictions(
        predictions_table, event_key_value, snapshots.FINAL_PREGAME, started, overwrite=False,
    )


def snapshot_round(storage, s3, predictions_table, event_id: str, round_number: int) -> int:
    """A round's pre-round snapshot, taken an hour before that day's first
    tee time: a fresh compute, frozen under the round's own label (first write
    wins) as the forecast that round is locked to. Does nothing for a
    match-play/cup event, once anyone has begun the round, or when the round
    already has its snapshot. Returns rows written."""
    event_key_value = build_event_key(SPORT, event_id)
    event = storage.get_event(event_key_value)
    if event is None or event.get("event_type") != "field":
        return 0
    label = snapshots.pre_round_label(round_number)
    if round_number in live_features.started_rounds(event.get("participants", [])):
        return 0
    if snapshots.has_snapshot(predictions_table, event_key_value, label):
        return 0
    started = datetime.now(timezone.utc).isoformat()
    compute_and_cache_event(storage, s3, predictions_table, event_id)
    return snapshots.snapshot_event_predictions(predictions_table, event_key_value, label, started, overwrite=False)


def compute_and_cache_event(storage, s3, predictions_table, event_id: str) -> None:
    """Background worker triggered by predict-read on a cache miss/stale
    refresh. A recognized error gets a short-lived negative cache entry;
    any other exception propagates after the in-progress claim clears."""
    common.compute_and_cache_field_event(
        storage, s3, predictions_table, event_id, SPORT, predict_event,
        recognized_errors=(
            live_features.EventNotFoundError, live_features.MalformedEventError, model_loader.NoPromotedModelError,
        ),
        model_names_for=model_versions_for, fingerprint=rounds_fingerprint,
    )
