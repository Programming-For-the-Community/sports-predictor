"""
Prediction rows for find_predictions: every prediction in a head-to-head
game as its own flat row -- the win pick, the margin, the total and each
listed player's stats -- so one call can rank predictions across games,
sports and prediction types.

Two filters, each for the predictions it is defined for:
  confidence -- the win pick's chance for the side it picks (whole %, as
                the app shows it), with the app's HIGH/MED/LOW tier. Margin,
                totals and player stats are amounts and have no chance.
  error      -- how far a finished amount prediction landed from the
                result, in the stat's own units (points, yards). A win pick
                is right or wrong instead.
"""
from __future__ import annotations

from library.assistant import game_list, game_rows
from library.performance.scorecard import WIN_PICK_FLOORS

WIN, MARGIN, TOTAL, PLAYER = "win", "margin", "total", "player"
GAME_TYPES = (WIN, MARGIN, TOTAL)
SORTS = ("confidence", "error", "predicted", "time")
_CONTEXT = ("sport", "event_id", "date", "tip_off_et", "matchup", "status")


def tier(chance: float) -> str:
    """The app's confidence tier for the picked side's chance."""
    return next(tag for tag, floor in WIN_PICK_FLOORS if chance >= floor)


def _game_rows(sport: str, event: dict, game: dict) -> list[dict]:
    base = {"sport": sport, **{k: game[k] for k in _CONTEXT[1:] if k in game}}
    comparison = event.get("prediction_comparison") or {}
    chance = game_rows._home_chance(event)
    margin = game_rows._predicted(event)["margin"]
    rows = [_win_row(base, game, chance), _margin_row(base, game, comparison, chance, margin), _total_row(base, game, comparison)]
    return [row for row in rows if row is not None]


def _win_row(base: dict, game: dict, chance: float | None) -> dict | None:
    if chance is None or "pick" not in game:
        return None
    pick_chance = max(chance, 1 - chance)
    entry = {**base, "type": WIN, "prediction": f"{game['pick']} to win", "confidence_pct": game["pick_win_pct"],
             "tier": tier(pick_chance), "_confidence": pick_chance}
    if "pick_correct" in game:
        entry.update(winner=game["winner"], correct=game["pick_correct"])
    return entry


def _margin_row(base: dict, game: dict, comparison: dict, chance: float | None, margin: float | None) -> dict | None:
    if "predicted_line" not in game:
        return None
    entry = {**base, "type": MARGIN, "prediction": game["predicted_line"], "predicted": round(abs(margin), 1)}
    if comparison.get("actual_margin") is not None and margin is not None:
        # As the app grades it (game_row.dart _marginMiss): each margin signed by the side
        # picked or won, so a pick on the wrong side counts both distances.
        picked = abs(margin) * (1 if chance is None or chance >= 0.5 else -1)
        actual = abs(comparison["actual_margin"]) * (1 if comparison.get("actual_home_won") else -1)
        entry.update(actual=_line_for(game, actual), _error=abs(actual - picked))
    return entry


def _total_row(base: dict, game: dict, comparison: dict) -> dict | None:
    if "predicted_total" not in game:
        return None
    entry = {**base, "type": TOTAL, "prediction": f"Total {game['predicted_total']:.1f}", "predicted": game["predicted_total"]}
    home, away = comparison.get("actual_home_score"), comparison.get("actual_away_score")
    if home is not None and away is not None:
        entry.update(actual=home + away, _error=abs(game["predicted_total"] - (home + away)))
    return entry


def _line_for(game: dict, home_margin: float) -> str:
    if home_margin == 0:
        return "TIE"
    winner = game["home"] if home_margin > 0 else game["away"]
    return f"{winner} -{abs(home_margin):g}"


def _numbers(entry: dict) -> dict:
    return {k: v for k, v in entry.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}


def _predicted_players(value):
    """Every predicted-only leader entry ({name, <stat>: value...}) in a game's leaders."""
    if isinstance(value, dict):
        if isinstance(value.get("name"), str) and _numbers(value):
            return [value]
        return [e for v in value.values() for e in _predicted_players(v)]
    if isinstance(value, list):
        return [e for v in value for e in _predicted_players(v)]
    return []


def _player_rows(sport: str, event: dict, game: dict) -> list[dict]:
    base = {"sport": sport, **{k: game[k] for k in _CONTEXT[1:] if k in game}}
    rows = _graded_player_rows(base, event) if event.get("leaders_comparison") else _predicted_player_rows(base, event, game)
    seen: dict[tuple[str, str], dict] = {}
    for row in rows:
        seen.setdefault((row["player"], row["type"]), row)
    return list(seen.values())


def _graded_player_rows(base: dict, event: dict):
    for team, entry in game_list._graded_players(event):
        for stat, value in _numbers(entry.get("predicted") or {}).items():
            actual = (entry.get("actual") or {}).get(stat)
            row = {**base, "type": stat, "player": entry.get("name") or "?", "team": team, "predicted": round(value, 1)}
            if isinstance(actual, (int, float)) and not isinstance(actual, bool):
                row.update(actual=actual, _error=abs(value - actual))
            yield row


def _predicted_player_rows(base: dict, event: dict, game: dict):
    leaders = (event.get("prediction") or {}).get("leaders") or {}
    for side in ("home", "away"):
        team = game.get(side)
        for entry in _predicted_players(leaders.get(side)):
            for stat, value in _numbers(entry).items():
                yield {**base, "type": stat, "player": entry["name"], "team": team, "predicted": round(value, 1)}


def event_rows(sport: str, event: dict) -> list[dict]:
    game = game_rows.row(event)
    rows = _game_rows(sport, event, game) + _player_rows(sport, event, game)
    for r in rows:
        r["_time"] = game.get("_time") or ""
        r.setdefault("_confidence", None)
        r.setdefault("_error", None)
    return rows


def of_type(rows: list[dict], prediction: str | None) -> list[dict]:
    if not prediction or prediction == "all":
        return rows
    if prediction == PLAYER:
        return [r for r in rows if r["type"] not in GAME_TYPES]
    return [r for r in rows if r["type"] == prediction]


def _between(value: float | None, low, high) -> bool:
    return value is not None and (low is None or value >= low) and (high is None or value <= high)


def select(rows: list[dict], args: dict) -> tuple[list[dict], list[str]]:
    """(matching rows sorted, notes on what each filter left out)."""
    notes = []
    low_c, high_c = args.get("min_confidence_pct"), args.get("max_confidence_pct")
    if low_c is not None or high_c is not None:
        others = sum(1 for r in rows if r["type"] != WIN)
        rows = [r for r in rows if r["type"] == WIN and _between(r["confidence_pct"], low_c, high_c)]
        if others:
            notes.append("Only win picks have a confidence (the chance for the picked side); margin, total and player predictions are amounts, "
                         "so a confidence range leaves them out. Their accuracy is how far they miss: use min_error/max_error on finished games.")
    low_e, high_e = args.get("min_error"), args.get("max_error")
    if low_e is not None or high_e is not None:
        wins = sum(1 for r in rows if r["type"] == WIN)
        rows = [r for r in rows if r["_error"] is not None and _between(r["_error"], low_e, high_e)]
        if wins:
            notes.append("Win picks are right or wrong, with no error size, so an error range leaves them out.")
    if args.get("result"):
        right = args["result"] == "correct"
        rows = [r for r in rows if r["type"] == WIN and r.get("correct") is right]
    sort = args.get("sort") or default_sort(args)
    key = {"confidence": "_confidence", "error": "_error", "predicted": "predicted", "time": "_time"}[sort]
    descending = sort in ("confidence", "predicted", "error")
    if args.get("order"):
        descending = args["order"] == "desc"
    present = [r for r in rows if r.get(key) is not None]
    return sorted(present, key=lambda r: r[key], reverse=descending) + [r for r in rows if r.get(key) is None], notes


def default_sort(args: dict) -> str:
    if args.get("min_error") is not None or args.get("max_error") is not None:
        return "error"
    prediction = args.get("prediction")
    if prediction and prediction not in ("all", WIN):
        return "predicted"
    return "confidence"


def public(rows: list[dict]) -> list[dict]:
    """Rows without private keys, the error rounded as shown."""
    shown = []
    for r in rows:
        entry = {k: v for k, v in r.items() if not k.startswith("_")}
        if r.get("_error") is not None:
            entry["error"] = round(r["_error"], 1)
        shown.append(entry)
    return shown


def types_seen(rows: list[dict]) -> list[str]:
    return sorted({r["type"] for r in rows})
