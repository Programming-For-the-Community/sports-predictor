"""
The season's graded predictions, one row per prediction, for a head-to-head
sport: every finished game's win pick, margin, total and player-stat
predictions beside the result, with names, so the assistant can rank and
filter single predictions across the season (find_predictions). Built by
the model-performance runner from the same frozen pre-game rows the
scorecard grades, and stored next to it.

Row fields: event_id, date (US Eastern), matchup ("AWAY at HOME"), type
("win", "margin", "total" or a player stat such as passing_yards), player
and team (player stats), predicted, actual, error (|predicted - actual|,
margins signed by the side picked or won, as the app grades them), and for
a win pick confidence_pct (the picked side's chance, whole %), pick and
correct.
"""
from __future__ import annotations

from library.performance.head_to_head import _PLAYER_PROP_ROW
from library.serving.common import SCORE_MODELS, WIN_PROBABILITY_MODEL, _actual_result, latest_matching_row


def _abbreviation(entities: dict, entity_id: str | None) -> str:
    entity = entities.get((entity_id, "team")) or {}
    return (entity.get("metadata") or {}).get("abbreviation") or entity.get("name") or "?"


def _side(event: dict, role: str) -> str | None:
    return next((p.get("entity_id") for p in event.get("participants") or [] if p.get("role") == role), None)


def _game_rows(base: dict, rows: list[dict], actual: dict, home: str, away: str) -> list[dict]:
    win_row = latest_matching_row(rows, WIN_PROBABILITY_MODEL)
    chance = win_row["predicted_value"]["home_win_probability"] if win_row else None
    graded = [_win_graded(base, chance, actual, home, away), _margin_graded(base, rows, chance, actual, home, away), _total_graded(base, rows, actual)]
    return [row for row in graded if row is not None]


def _win_graded(base: dict, chance: float | None, actual: dict, home: str, away: str) -> dict | None:
    if chance is None:
        return None
    picked_home = chance >= 0.5
    return {**base, "type": "win", "pick": home if picked_home else away,
            "confidence_pct": round(max(chance, 1 - chance) * 100), "_confidence": max(chance, 1 - chance),
            "correct": picked_home == actual["home_won"], "winner": home if actual["home_won"] else away}


def _margin_line(result: float, home: str, away: str) -> str:
    if result == 0:
        return "TIE"
    winner = home if result > 0 else away
    return f"{winner} -{abs(result):g}"


def _margin_graded(base: dict, rows: list[dict], chance: float | None, actual: dict, home: str, away: str) -> dict | None:
    margin_row = latest_matching_row(rows, SCORE_MODELS["margin"])
    if margin_row is None:
        return None
    predicted = margin_row["predicted_value"]["value"]
    picked = abs(predicted) * (1 if chance is None or chance >= 0.5 else -1)
    result = actual["home_score"] - actual["away_score"]
    signed_result = abs(result) * (1 if actual["home_won"] else -1)
    pick = home if picked >= 0 else away
    return {**base, "type": "margin", "prediction": f"{pick} -{abs(predicted):.1f}", "predicted": round(abs(predicted), 1),
            "actual": _margin_line(result, home, away), "error": round(abs(signed_result - picked), 1)}


def _total_graded(base: dict, rows: list[dict], actual: dict) -> dict | None:
    home_row, away_row = latest_matching_row(rows, SCORE_MODELS["home_score"]), latest_matching_row(rows, SCORE_MODELS["away_score"])
    if home_row is None or away_row is None:
        return None
    total = home_row["predicted_value"]["value"] + away_row["predicted_value"]["value"]
    actual_total = actual["home_score"] + actual["away_score"]
    return {**base, "type": "total", "predicted": round(total, 1), "actual": actual_total, "error": round(abs(total - actual_total), 1)}


def _player_rows(base: dict, rows: list[dict], stat_rows: list[dict], names: dict, entities: dict) -> list[dict]:
    """As the scorecard grades them: the latest row per (stat, player), for
    players with a stat line; a stat missing from the line counts as 0."""
    lines = {r["entity_id"]: r for r in stat_rows}
    latest: dict[tuple[str, str], dict] = {}
    for row in rows:
        match = _PLAYER_PROP_ROW.match(row["model_key"])
        if match and (match.groups() not in latest or row.get("generated_at", "") >= latest[match.groups()].get("generated_at", "")):
            latest[match.groups()] = row
    graded = []
    for (slug, entity_id), row in latest.items():
        line = lines.get(entity_id)
        if not line or not line.get("stat_line"):
            continue
        stat = slug.replace("-", "_")
        predicted, actual = row["predicted_value"]["value"], line["stat_line"].get(stat, 0)
        graded.append({**base, "type": stat, "player": names.get(entity_id) or "?", "team": _abbreviation(entities, line.get("team_id")),
                       "predicted": round(predicted, 1), "actual": actual, "error": round(abs(predicted - actual), 1)})
    return graded


def build(events: list[dict], rows_by_event: dict[str, list[dict]], stat_rows_by_event: dict[str, list[dict]],
          names: dict[str, str], entities: dict) -> list[dict]:
    """names: player entity_id -> name; entities: get_entities' result for the teams."""
    graded = []
    for event in events:
        actual = _actual_result(event)
        rows = rows_by_event.get(event["event_key"], [])
        if actual is None or not rows:
            continue
        home, away = _abbreviation(entities, _side(event, "home")), _abbreviation(entities, _side(event, "away"))
        base = {"event_id": event.get("event_id") or event["event_key"], "date": event.get("event_date"), "matchup": f"{away} at {home}"}
        graded += _game_rows(base, rows, actual, home, away)
        graded += _player_rows(base, rows, stat_rows_by_event.get(event["event_key"], []), names, entities)
    for row in graded:
        row.pop("_confidence", None)
    return graded
