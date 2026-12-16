"""
Flat game rows for find_games: one row per game with every figure already
in the form the app shows it, so the model copies values instead of
working them out. Tip-off times are US Eastern; win chances are whole
percentages for the side the model picks; lines follow the app's
lineLabel ("DAY -8.5": the win-probability favourite and the predicted
margin's size). Filtering and sorting run on the exact values before
rounding.
"""
from __future__ import annotations

from datetime import datetime

from library.assistant import game_list
from library.parsing import US_EASTERN_TZ

SORTS = ("time", "confidence", "margin", "total", "upset_risk")
FLAGS = ("upset", "upset_watch", "any")
RESULTS = ("correct", "wrong")


def tip_off_et(kickoff: str | None) -> str | None:
    """"2026-12-16T00:00Z" -> "7:00 PM" (US Eastern); None when unknown."""
    if not kickoff:
        return None
    try:
        moment = datetime.fromisoformat(kickoff.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    local = moment.astimezone(US_EASTERN_TZ)
    return f"{local.hour % 12 or 12}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'}"


def _side(event: dict, role: str) -> dict:
    return next((p for p in event.get("participants") or [] if p.get("role") == role), {})


def _abbr(participant: dict) -> str:
    return participant.get("abbreviation") or participant.get("name") or "?"


def _home_chance(event: dict) -> float | None:
    comparison = event.get("prediction_comparison") or {}
    if comparison.get("predicted_home_win_probability") is not None:
        return comparison["predicted_home_win_probability"]
    return game_list._home_win_probability(event)


def _predicted(event: dict) -> dict:
    """margin, home_score, away_score: the comparison's logged values for a
    finished game, the live prediction otherwise."""
    comparison = event.get("prediction_comparison") or {}
    if comparison:
        return {"margin": comparison.get("predicted_margin"), "home_score": comparison.get("predicted_home_score"),
                "away_score": comparison.get("predicted_away_score")}
    predictions = (event.get("prediction") or {}).get("predictions") or {}
    return {k: _number(predictions.get(k)) for k in ("margin", "home_score", "away_score")}


def _number(value):
    if isinstance(value, dict):
        value = value.get("value")
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _line(abbr: str, margin: float) -> str:
    return f"{abbr} -{abs(margin):.1f}"


def _conference(home: dict, away: dict) -> str | None:
    names = [c for c in (home.get("conference"), away.get("conference")) if c]
    if not names:
        return None
    return names[0] if len(set(names)) == 1 else " / ".join(names)


def row(event: dict) -> dict:
    """The game as one flat row, plus private sort keys (leading "_")."""
    home, away = _side(event, "home"), _side(event, "away")
    home_abbr, away_abbr = _abbr(home), _abbr(away)
    chance = _home_chance(event)
    predicted = _predicted(event)
    entry = {
        "event_id": event.get("event_id"),
        "date": event.get("event_date"),
        "tip_off_et": tip_off_et(event.get("kickoff_time")),
        "status": event.get("status"),
        "matchup": f"{away_abbr} at {home_abbr}",
        "away": away_abbr, "away_name": away.get("name"),
        "home": home_abbr, "home_name": home.get("name"),
        "conference": _conference(home, away),
    }
    sort_keys = {"_time": event.get("kickoff_time") or "", "_confidence": None, "_margin": None, "_total": None, "_watch": None}
    _add_pick(entry, sort_keys, chance, predicted["margin"], home_abbr, away_abbr)
    _add_predicted_score(entry, sort_keys, predicted, home_abbr, away_abbr)
    _add_betting_favorite(entry, sort_keys, event, chance, home_abbr, away_abbr)
    flag = game_list.upset_flag(event)
    if flag:
        entry["upset"] = flag
    entry.update(_result(event, home_abbr, away_abbr))
    return {**{k: v for k, v in entry.items() if v is not None}, **sort_keys}


def _add_pick(entry: dict, sort_keys: dict, chance: float | None, margin: float | None, home_abbr: str, away_abbr: str) -> None:
    if chance is None:
        return
    pick_home = chance >= 0.5
    pick = home_abbr if pick_home else away_abbr
    pick_chance = chance if pick_home else 1 - chance
    entry.update(pick=pick, pick_win_pct=round(pick_chance * 100), underdog_win_pct=round((1 - pick_chance) * 100))
    sort_keys["_confidence"] = pick_chance
    if margin is not None:
        entry["predicted_line"] = _line(pick, margin)
        sort_keys["_margin"] = abs(margin)


def _add_predicted_score(entry: dict, sort_keys: dict, predicted: dict, home_abbr: str, away_abbr: str) -> None:
    if predicted["home_score"] is None or predicted["away_score"] is None:
        return
    entry["predicted_score"] = f"{away_abbr} {predicted['away_score']:.1f}, {home_abbr} {predicted['home_score']:.1f}"
    total = predicted["home_score"] + predicted["away_score"]
    entry["predicted_total"] = round(total, 1)
    sort_keys["_total"] = total


def _add_betting_favorite(entry: dict, sort_keys: dict, event: dict, chance: float | None, home_abbr: str, away_abbr: str) -> None:
    favorite = event.get("betting_favorite")
    if favorite not in ("home", "away"):
        return
    entry["betting_favorite"] = home_abbr if favorite == "home" else away_abbr
    if event.get("betting_favorite_moneyline") is None:
        return
    entry["betting_favorite_moneyline"] = event["betting_favorite_moneyline"]
    if chance is not None:
        sort_keys["_watch"] = chance if favorite == "home" else 1 - chance


def _result(event: dict, home_abbr: str, away_abbr: str) -> dict:
    comparison = event.get("prediction_comparison")
    if not comparison:
        return {}
    home_score, away_score = comparison.get("actual_home_score"), comparison.get("actual_away_score")
    result = {"final_score": f"{away_abbr} {away_score:g}, {home_abbr} {home_score:g}"} if home_score is not None and away_score is not None else {}
    result["winner"] = home_abbr if comparison.get("actual_home_won") else away_abbr
    result["pick_correct"] = bool(comparison.get("correct"))
    return result


def _in_range(entry: dict, low: int | None, high: int | None) -> bool:
    if low is None and high is None:
        return True
    pct = entry.get("pick_win_pct")
    return pct is not None and (low is None or pct >= low) and (high is None or pct <= high)


def _flag_matches(entry: dict, flag: str | None) -> bool:
    if not flag:
        return True
    wanted = {"upset": {game_list.UPSET}, "upset_watch": {game_list.UPSET_WATCH}, "any": {game_list.UPSET, game_list.UPSET_WATCH}}[flag]
    return entry.get("upset") in wanted


def _result_matches(entry: dict, result: str | None) -> bool:
    if not result:
        return True
    return "pick_correct" in entry and entry["pick_correct"] == (result == "correct")


def select(rows: list[dict], args: dict) -> list[dict]:
    """The rows passing every filter in args, sorted; private keys still on."""
    kept = [r for r in rows if _in_range(r, args.get("min_win_pct"), args.get("max_win_pct"))
            and _flag_matches(r, args.get("upset")) and _result_matches(r, args.get("result"))]
    sort = args.get("sort") or "time"
    key = {"time": "_time", "confidence": "_confidence", "margin": "_margin", "total": "_total", "upset_risk": "_watch"}[sort]
    # Time and upset risk (the betting favourite's chance) run lowest first, the rest highest first.
    descending = sort not in ("time", "upset_risk")
    if args.get("order"):
        descending = args["order"] == "desc"
    present = [r for r in kept if r[key] is not None]
    missing = [r for r in kept if r[key] is None]
    return sorted(present, key=lambda r: r[key], reverse=descending) + missing


def public(rows: list[dict]) -> list[dict]:
    """Rows without their private sort keys."""
    return [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows]


def summary(rows: list[dict]) -> dict:
    """Counts over every matching row, whatever the limit shows."""
    graded = [r for r in rows if "pick_correct" in r]
    result = {"games": len(rows)}
    if graded:
        correct = sum(1 for r in graded if r["pick_correct"])
        result.update(graded=len(graded), correct=correct, accuracy_pct=round(100 * correct / len(graded), 1))
    upsets = [r.get("upset") for r in rows]
    result.update(upsets=upsets.count(game_list.UPSET), upset_watch=upsets.count(game_list.UPSET_WATCH))
    return result
