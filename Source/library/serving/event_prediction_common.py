"""
Shared predict_event/predict_player_prop core and the compute_and_cache_*
background workers that populate library.storage.prediction_cache on a
cache miss -- common to nfl/nba/ncaafb/ncaambb's own predict/
event_prediction.py. Each sport's own module keeps its own leader-selection
logic (the shape of `leaders` differs per sport) and calls into here with
its own SPORT/SCORE_MODELS/WIN_PROBABILITY_MODEL config plus its own
predict_event_leaders/predict_event/predict_player_prop as callables, so
that a test patching e.g. `event_prediction.predict_event_leaders` still
takes effect (the lookup happens in each sport's own module globals, not
baked in here).
"""
import logging
from datetime import datetime, timezone

import live_features
from library.features import basketball_live
from library.schema.keys import entity_key as build_entity_key
from library.schema.keys import event_key as build_event_key
from library.serving import model_loader, prediction_snapshots, serving_features
from library.storage import completed_events_snapshot, prediction_cache

logger = logging.getLogger("event-prediction-common")


def model_name_to_prop(target_stat: str) -> str:
    return f"player-prop-{target_stat.replace('_', '-')}"


def non_negative(value: float) -> float:
    """Floors a regression prediction at 0 -- not applied to margin, which is signed."""
    return max(0.0, value)


def reconcile_scores(margin: float, home_score: float, away_score: float) -> dict[str, float]:
    """Splits the margin/home_score/away_score discrepancy evenly, preserving the combined total."""
    adjustment = ((home_score - away_score) - margin) / 2
    return {
        "margin": margin,
        "home_score": non_negative(home_score - adjustment),
        "away_score": non_negative(away_score + adjustment),
    }


def record_prediction(predictions_table, event_key_value: str, model_key: str, value) -> None:
    predictions_table.put_item({
        "event_key": event_key_value,
        "model_key": model_key,
        "predicted_value": value,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    })


def get_cached_model(model_cache: dict, s3, sport: str, model_name: str):
    """Loads each distinct model at most once per request."""
    if model_name not in model_cache:
        model_cache[model_name] = model_loader.load_current_model(s3, sport, model_name)
    return model_cache[model_name]


def get_cached_leader_model(model_cache: dict, s3, sport: str, model_name: str):
    """get_cached_model for the best-effort leaders block -- None when the
    model isn't promoted or fails to load. A load failure is logged once and
    remembered for the rest of the request."""
    if model_cache.get(model_name, ()) is None:
        return None
    try:
        return get_cached_model(model_cache, s3, sport, model_name)
    except model_loader.NoPromotedModelError:
        return None
    except Exception:
        logger.exception("Failed loading %s/%s; leaving it out of leaders", sport, model_name)
        model_cache[model_name] = None
        return None


# Basketball's own leader categories -- identical for nba/ncaambb (scoring/
# rebounding/assists, one stat each). Matches library.serving.{sport}_reads'
# own _STAT_CATEGORY, inverted. ncaafb/nfl each have their own genuinely
# different category shape (multi-stat categories, a singular "passing"
# leader) and keep predict_event_leaders fully local for that reason.
BASKETBALL_LEADER_CATEGORY_STATS = {
    "scoring": ["points"],
    "rebounding": ["rebounds"],
    "assists": ["assists"],
}
# Every candidate is scored and recorded, so the scorecard grades them all,
# but only the top BASKETBALL_SHORT_LIST_SIZE are returned. Keys match
# basketball_live.SHORT_LIST_VOLUME_STATS.
BASKETBALL_SHORT_LIST_CATEGORY_STATS = {
    "threes": ["three_pointers_made"],
    "steals": ["steals"],
    "blocks": ["blocks"],
}
BASKETBALL_SHORT_LIST_SIZE = 3


def _score_and_record_leader(
    storage, s3, predictions_table, sport: str, model_cache: dict, event_key_value: str,
    feature_row: dict, stats: list[str],
) -> dict:
    """Scores one leader candidate against every stat in `stats` and records each prediction.
    Missing a stat key entirely if that stat's model isn't promoted or fails to load."""
    entity_id = feature_row["entity_id"]
    result = {"entity_id": entity_id}
    entity = storage.get_entity(sport, entity_id, "player")
    if entity and entity.get("name"):
        result["name"] = entity["name"]

    for stat in stats:
        model_name = model_name_to_prop(stat)
        loaded = get_cached_leader_model(model_cache, s3, sport, model_name)
        if loaded is None:
            continue
        booster, model_card = loaded
        value = non_negative(model_loader.predict(booster, model_card, feature_row))
        result[stat] = value
        try:
            record_prediction(
                predictions_table, event_key_value,
                f"MODEL#{model_name}#v{model_card['version']}#PLAYER#{entity_id}", {"value": value},
            )
        except Exception:
            logger.exception("Failed recording leader prediction for %s/%s", entity_id, stat)
    return result


class RequestMemoStorage:
    """Wraps storage for one request: each read in MEMOIZED runs once per
    distinct arguments. The basketball leader build repeats the same box
    score, roster and player-history reads for every category."""

    MEMOIZED = frozenset({"get_player_game_stats_for_event", "get_team_entities", "get_entity", "get_player_game_stats"})

    def __init__(self, storage):
        self._storage = storage
        self._memo: dict = {}

    def __getattr__(self, name: str):
        attr = getattr(self._storage, name)
        if name not in self.MEMOIZED:
            return attr

        def memoized(*args, **kwargs):
            key = (name, args, tuple(sorted(kwargs.items())))
            if key not in self._memo:
                self._memo[key] = attr(*args, **kwargs)
            return self._memo[key]
        return memoized


def basketball_predict_event_leaders(
    storage, s3, predictions_table, event_key_value: str, sport: str, events: list[dict] | None = None,
) -> dict | None:
    """The `leaders` block for nba/ncaambb -- scoring/rebounding/assists
    leaders per team plus shorter threes/steals/blocks lists, each always a
    list (no leader is inherently singular in basketball). Best-effort: a failure here is logged and returns None
    rather than failing predict_event."""
    storage = RequestMemoStorage(storage)
    try:
        candidates = live_features.build_live_event_leader_candidates(
            storage, sport, event_key_value, events=events,
            volume_stats={**basketball_live.LEADER_VOLUME_STATS, **basketball_live.SHORT_LIST_VOLUME_STATS},
        )
    except Exception:
        logger.exception("Failed to build leader candidates for %s", event_key_value)
        return None

    model_cache: dict = {}

    def score(feature_row: dict, stats: list[str]) -> dict:
        return _score_and_record_leader(storage, s3, predictions_table, sport, model_cache, event_key_value, feature_row, stats)

    def team_leaders(team_candidates: dict) -> dict:
        # Candidates arrive ordered by recent volume (that's how
        # build_live_event_leader_candidates picks who to score at all),
        # not by this game's own predicted value -- the two can genuinely
        # disagree (e.g. a cold matchup for an otherwise-hot scorer), so
        # each category is re-sorted by its own scored stat before
        # returning, descending, missing-stat rows (no promoted model)
        # last rather than crashing.
        result = {}
        for category, stats in {**BASKETBALL_LEADER_CATEGORY_STATS, **BASKETBALL_SHORT_LIST_CATEGORY_STATS}.items():
            primary_stat = stats[0]
            scored = [score(row, stats) for row in team_candidates.get(category, [])]
            scored.sort(key=lambda row, primary_stat=primary_stat: row.get(primary_stat, float("-inf")), reverse=True)
            result[category] = scored[:BASKETBALL_SHORT_LIST_SIZE] if category in BASKETBALL_SHORT_LIST_CATEGORY_STATS else scored
        return result

    return {"home": team_leaders(candidates["home"]), "away": team_leaders(candidates["away"])}


def predict_event(
    storage, s3, predictions_table, event_id: str, sport: str,
    score_models: dict, win_probability_model: str, leaders_fn,
) -> dict:
    event_key_value = build_event_key(sport, event_id)
    events = completed_events_snapshot.completed_events(storage, s3, sport)
    feature_row = live_features.build_live_event_features(storage, sport, event_key_value, events=events)

    booster, model_card = model_loader.load_current_model(s3, sport, win_probability_model)
    home_win_probability = model_loader.predict(booster, model_card, feature_row)
    predictions = {
        "win_probability": {"home_win_probability": home_win_probability, "model_version": model_card["version"]},
    }
    record_prediction(
        predictions_table, event_key_value,
        f"MODEL#{win_probability_model}#v{model_card['version']}", predictions["win_probability"],
    )

    raw_values = {}
    score_model_cards = {}
    for target, model_name in score_models.items():
        booster, model_card = model_loader.load_current_model(s3, sport, model_name)
        raw_values[target] = model_loader.predict(booster, model_card, feature_row)
        score_model_cards[target] = model_card

    reconciled = reconcile_scores(raw_values["margin"], raw_values["home_score"], raw_values["away_score"])
    for target, model_name in score_models.items():
        model_card = score_model_cards[target]
        predictions[target] = {"value": reconciled[target], "model_version": model_card["version"]}
        record_prediction(predictions_table, event_key_value, f"MODEL#{model_name}#v{model_card['version']}", predictions[target])

    return {
        "event_key": event_key_value,
        "predictions": predictions,
        "leaders": leaders_fn(storage, s3, predictions_table, event_key_value, events=events),
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def predict_player_prop(
    storage, s3, predictions_table, event_id: str, entity_id: str, target_stat: str, sport: str,
) -> dict:
    event_key_value = build_event_key(sport, event_id)
    events = completed_events_snapshot.completed_events(storage, s3, sport)
    feature_row = live_features.build_live_player_features(storage, sport, event_key_value, entity_id, events=events)

    model_name = model_name_to_prop(target_stat)
    booster, model_card = model_loader.load_current_model(s3, sport, model_name)
    value = non_negative(model_loader.predict(booster, model_card, feature_row))

    entity_key_value = build_entity_key(sport, entity_id, "player")
    record_prediction(
        predictions_table, event_key_value,
        f"MODEL#{model_name}#v{model_card['version']}#PLAYER#{entity_id}", {"value": value},
    )

    return {
        "event_key": event_key_value,
        "entity_key": entity_key_value,
        "stat": target_stat,
        "prediction": {"value": value, "model_version": model_card["version"]},
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def compute_and_cache_event(storage, s3, predictions_table, event_id: str, sport: str, predict_event_fn) -> None:
    """Background worker triggered by predict-read on a cache miss/stale-refresh. Calls
    predict_event_fn (each sport's own predict_event) and writes the result to the S3
    prediction cache. A recognized, possibly-transient error (event not ingested, no model
    promoted) gets a short-lived negative cache entry; any other exception propagates
    after the in-progress claim clears."""
    event_key_value = build_event_key(sport, event_id)
    cache_key = prediction_cache.event_prediction_cache_key(sport, event_key_value)
    try:
        try:
            result = predict_event_fn(storage, s3, predictions_table, event_id)
        except (live_features.EventNotFoundError, live_features.MalformedEventError, model_loader.NoPromotedModelError) as exc:
            prediction_cache.put_error_cached(s3, cache_key, type(exc).__name__, str(exc))
            return
        event = storage.get_event(event_key_value)
        model_versions = {key: result["predictions"][key]["model_version"] for key in prediction_cache.CORE_EVENT_MODELS}
        prediction_cache.put_cached(s3, cache_key, result, model_versions, (event or {}).get("status"))
    finally:
        prediction_cache.clear_in_progress(s3, cache_key)


def compute_and_cache_field_event(
    storage, s3, predictions_table, event_id: str, sport: str, predict_event_fn, *,
    recognized_errors: tuple[type[Exception], ...], model_names_for, fingerprint,
) -> None:
    """compute_and_cache_event for a field sport (F1/PGA): the cached result
    carries the prediction's own status, the current version of every model
    `model_names_for(event_type)` lists, and `fingerprint(event)` of the
    event state it was computed against. `recognized_errors` get a
    short-lived negative cache entry."""
    event_key_value = build_event_key(sport, event_id)
    cache_key = prediction_cache.event_prediction_cache_key(sport, event_key_value)
    try:
        try:
            result = predict_event_fn(storage, s3, predictions_table, event_id)
        except recognized_errors as exc:
            prediction_cache.put_error_cached(s3, cache_key, type(exc).__name__, str(exc))
            return
        model_versions = prediction_cache.current_model_versions(s3, sport, model_names_for(result["event_type"]))
        # Fresh fetch so the fingerprint reflects the event state this
        # prediction was actually computed against.
        event = storage.get_event(event_key_value)
        extra_fingerprint = fingerprint(event) if event is not None else None
        prediction_cache.put_cached(s3, cache_key, result, model_versions, result.get("status"), extra_fingerprint)
    finally:
        prediction_cache.clear_in_progress(s3, cache_key)


def score_and_record(
    model_cache: dict, s3, predictions_table, event_key_value: str, sport: str, model_name: str,
    feature_row: dict, record_suffix: str,
) -> dict | None:
    """{"value": ..., "model_version": ...} with the prediction recorded under
    MODEL#{model_name}#v{version}#{record_suffix}, or None if model_name has
    no promoted version -- callers tolerate a missing model per key."""
    try:
        estimator, model_card = get_cached_model(model_cache, s3, sport, model_name)
    except model_loader.NoPromotedModelError:
        return None
    value = model_loader.predict(estimator, model_card, feature_row)
    model_key = f"MODEL#{model_name}#v{model_card['version']}#{record_suffix}"
    record_prediction(predictions_table, event_key_value, model_key, {"value": value})
    return {"value": value, "model_version": model_card["version"]}


def snapshot_event(storage, s3, predictions_table, event_id: str, sport: str, predict_event_fn) -> int:
    """Fresh compute for one event (which also refreshes the S3 cache viewers
    read), then copies exactly the rows that compute recorded to the event's
    final-pregame snapshot -- see library.serving.prediction_snapshots. The
    cutoff is taken before the compute so rows of older model versions, or of
    players scored earlier on demand, are left out. Returns the number of
    rows snapshotted; 0 when the compute recorded nothing (event not ingested,
    no promoted model)."""
    started = datetime.now(timezone.utc).isoformat()
    event_key_value = build_event_key(sport, event_id)
    with serving_features.capturing() as captured:
        compute_and_cache_event(storage, s3, predictions_table, event_id, sport, predict_event_fn)
    serving_features.write(s3, sport, event_key_value, captured)
    return prediction_snapshots.snapshot_event_predictions(
        predictions_table, event_key_value, prediction_snapshots.FINAL_PREGAME, started,
    )


def compute_and_cache_player_prop(
    storage, s3, predictions_table, event_id: str, entity_id: str, target_stat: str, sport: str, predict_player_prop_fn,
) -> None:
    """Same role as compute_and_cache_event, for one player-prop stat."""
    event_key_value = build_event_key(sport, event_id)
    cache_key = prediction_cache.player_prop_cache_key(sport, event_key_value, entity_id, target_stat)
    try:
        try:
            result = predict_player_prop_fn(storage, s3, predictions_table, event_id, entity_id, target_stat)
        except (live_features.EventNotFoundError, live_features.MalformedEventError, model_loader.NoPromotedModelError) as exc:
            prediction_cache.put_error_cached(s3, cache_key, type(exc).__name__, str(exc))
            return
        event = storage.get_event(event_key_value)
        model_version = result["prediction"]["model_version"]
        prediction_cache.put_cached(s3, cache_key, result, model_version, (event or {}).get("status"))
    finally:
        prediction_cache.clear_in_progress(s3, cache_key)


class HeadToHeadEntryPoints:
    """A head-to-head sport's five event_prediction entry points, bound to
    its own score/win-probability models. `namespace` is the sport
    module's globals(): predict_event_leaders, predict_event and
    predict_player_prop are looked up there at call time, so each entry
    point always reaches the module's current (possibly patched)
    function."""

    def __init__(self, namespace: dict, sport: str, score_models: dict, win_probability_model: str) -> None:
        self._namespace = namespace
        self._sport = sport
        self._score_models = score_models
        self._win_probability_model = win_probability_model

    def predict_event(self, storage, s3, predictions_table, event_id: str) -> dict:
        return predict_event(
            storage, s3, predictions_table, event_id, self._sport,
            self._score_models, self._win_probability_model, self._namespace["predict_event_leaders"],
        )

    def predict_player_prop(self, storage, s3, predictions_table, event_id: str, entity_id: str, target_stat: str) -> dict:
        return predict_player_prop(storage, s3, predictions_table, event_id, entity_id, target_stat, self._sport)

    def compute_and_cache_event(self, storage, s3, predictions_table, event_id: str) -> None:
        """Background worker triggered by predict-read on a cache miss or
        stale refresh -- see the module-level compute_and_cache_event."""
        compute_and_cache_event(storage, s3, predictions_table, event_id, self._sport, self._namespace["predict_event"])

    def snapshot_event(self, storage, s3, predictions_table, event_id: str) -> int:
        """Pre-kickoff snapshot for one event -- see the module-level snapshot_event."""
        return snapshot_event(storage, s3, predictions_table, event_id, self._sport, self._namespace["predict_event"])

    def compute_and_cache_player_prop(
        self, storage, s3, predictions_table, event_id: str, entity_id: str, target_stat: str,
    ) -> None:
        """compute_and_cache_event's counterpart for one player-prop stat."""
        compute_and_cache_player_prop(
            storage, s3, predictions_table, event_id, entity_id, target_stat, self._sport,
            self._namespace["predict_player_prop"],
        )
