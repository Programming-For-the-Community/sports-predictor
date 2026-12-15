"""
Builds and stores one sport's model-performance scorecard: reads the current
season's completed events and each one's frozen pre-event prediction rows, hands
them to the sport's extraction (library.performance.head_to_head for the team
sports -- which also needs player stat lines for player props --
library.performance.field_events for PGA/F1), and writes the result to S3 for
GET /{sport}/model-performance. The shared model-performance Lambda
(aws-lambdas/shared/model-performance) calls run_sport once per sport.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

from boto3.dynamodb.conditions import Key

from library.performance import conferences, field_events, graded, teams
from library.performance.head_to_head import build_head_to_head_scorecard
from library.serving.common import list_models
from library.serving.prediction_snapshots import event_prediction_rows
from library.storage.model_performance import graded_predictions_key, model_performance_key

# Wide enough to reach the start of any sport's current season (they all begin
# within the previous 12 months); the season filter below does the real scoping.
_LOOKBACK_DAYS = 400
_MAX_WORKERS = 16
_PROP_ROW_MARKER = "MODEL#player-prop-"


def _current_season_events(storage, sport: str, today: date) -> tuple[int | None, list[dict]]:
    events = storage.get_all_events(sport, "completed", since_date=(today - timedelta(days=_LOOKBACK_DAYS)).isoformat())
    seasons = [e["season"] for e in events if e.get("season") is not None]
    season = max(seasons) if seasons else None
    return season, [e for e in events if e.get("season") == season]


def _next_event(storage, sport: str, today: date) -> dict | None:
    """The soonest event from today on that isn't final yet (a live game is
    still "scheduled") -- None in the off-season."""
    upcoming = storage.get_all_events(sport, "scheduled", scan_index_forward=True, limit=1, since_date=today.isoformat())
    return upcoming[0] if upcoming else None


def run_sport(sport: str, storage, predictions_table, s3, today: date) -> dict:
    if sport in field_events.SPORTS:
        return _run_field_sport(sport, storage, predictions_table, s3, today)
    return _run_head_to_head_sport(sport, storage, predictions_table, s3, today)


def _run_field_sport(sport: str, storage, predictions_table, s3, today: date) -> dict:
    """PGA/F1: the raw rows go to the extraction as-is -- a round model is
    graded against its own round's snapshot, not one event-wide label."""
    season, events = _current_season_events(storage, sport, today)

    def _raw_rows(event: dict) -> list[dict]:
        return predictions_table.query(Key("event_key").eq(event["event_key"]))

    with ThreadPoolExecutor(max_workers=_MAX_WORKERS) as executor:
        raw_rows_by_event = {e["event_key"]: rows for e, rows in zip(events, executor.map(_raw_rows, events))}

    document = field_events.build_field_scorecard(sport, season, events, raw_rows_by_event, list_models(s3, sport)["models"])
    document["coverage"] = _coverage(events, raw_rows_by_event)
    _name_best(storage, sport, document)
    s3.put_json(model_performance_key(sport), document)
    return document


def _run_head_to_head_sport(sport: str, storage, predictions_table, s3, today: date) -> dict:
    season, events = _current_season_events(storage, sport, today)

    def _rows(event: dict) -> list[dict]:
        return event_prediction_rows(predictions_table, event["event_key"])

    with ThreadPoolExecutor(max_workers=_MAX_WORKERS) as executor:
        rows_by_event = {e["event_key"]: rows for e, rows in zip(events, executor.map(_rows, events))}

        # Only events with player-prop predictions need their stat lines.
        with_props = [key for key, rows in rows_by_event.items() if any(r["model_key"].startswith(_PROP_ROW_MARKER) for r in rows)]
        stat_rows_by_event = dict(zip(with_props, executor.map(storage.get_player_game_stats_for_event, with_props)))
    stats_by_event = {key: {row["entity_id"]: row.get("stat_line", {}) for row in stat_rows} for key, stat_rows in stat_rows_by_event.items()}

    document = build_head_to_head_scorecard(
        sport, season, events, rows_by_event, stats_by_event, list_models(s3, sport)["models"], _next_event(storage, sport, today),
    )
    document["coverage"] = _coverage(events, rows_by_event)
    _add_team_breakdowns(storage, sport, document, events, rows_by_event, today)
    _name_best(storage, sport, document)
    s3.put_json(model_performance_key(sport), document)
    _write_graded(storage, sport, s3, season, events, rows_by_event, stat_rows_by_event)
    return document


def _write_graded(storage, sport: str, s3, season, events: list[dict], rows_by_event: dict, stat_rows_by_event: dict) -> None:
    """The season's graded predictions one by one (library.performance.graded),
    with team and player names from one batched entity read."""
    players = {row["entity_id"] for stat_rows in stat_rows_by_event.values() for row in stat_rows if row.get("entity_id")}
    team_ids = {row.get("team_id") for stat_rows in stat_rows_by_event.values() for row in stat_rows if row.get("team_id")}
    refs = conferences.team_refs(events) + [(t, "team") for t in team_ids] + [(p, "player") for p in players]
    entities = storage.get_entities(sport, refs) if refs else {}
    names = {entity_id: (entities.get((entity_id, "player")) or {}).get("name") for entity_id in players}
    rows = graded.build(events, rows_by_event, stat_rows_by_event, names, entities)
    s3.put_json(graded_predictions_key(sport), {"sport": sport, "season": season, "predictions": rows})


def _add_team_breakdowns(storage, sport: str, document: dict, events: list[dict], rows_by_event: dict[str, list[dict]], today: date) -> None:
    """Win accuracy by conference and by team, from one batched read of every team."""
    refs = conferences.team_refs(events)
    entities = storage.get_entities(sport, refs) if refs else {}
    breakdown = conferences.by_conference(events, rows_by_event, entities)
    if breakdown:
        document["by_conference"] = breakdown
    per_team = teams.by_team(events, rows_by_event, entities, today)
    if per_team:
        document["by_team"] = per_team


def _name_best(storage, sport: str, document: dict) -> None:
    """Adds each ranked team's or player's name, abbreviation and color, in
    one batched entity read across every record."""
    lists = [record["best"] for record in document["models"] if "best" in record]
    refs = [(entry["entity_id"], ranked["entity_type"]) for ranked in lists for entry in ranked["entities"]]
    entities = storage.get_entities(sport, refs) if refs else {}
    for ranked in lists:
        for entry in ranked["entities"]:
            entity = entities.get((entry["entity_id"], ranked["entity_type"])) or {}
            metadata = entity.get("metadata") or {}
            entry.update(name=entity.get("name"), abbreviation=metadata.get("abbreviation"), color=metadata.get("color"))


def _coverage(events: list[dict], rows_by_event: dict[str, list[dict]]) -> dict:
    """How many of the season's completed events had a prediction to grade --
    the audit that catches an event nobody predicted before it was played."""
    with_prediction = sum(1 for e in events if rows_by_event.get(e["event_key"]))
    return {"completed_events": len(events), "with_prediction": with_prediction, "unpredicted": len(events) - with_prediction}
