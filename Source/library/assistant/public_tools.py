"""
The public agent's read tools, run by aws-lambdas/shared/assistant-public-
tools. Each one asks predict-read -- the same Lambda behind the app's own
routes -- for the data, so the assistant answers from exactly what the app
shows, then prunes the response: internal keys out, numbers rounded, lists
capped, a hard size limit on what reaches the model.

`read(resource, path_params, query_params)` returns predict-read's
(status_code, body) for an API-Gateway-shaped request.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta, timezone

from library.assistant import game_list, game_rows, performance_overview, prediction_rows, season_view
from library.assistant.settings import ToolSettings
from library.assistant.tool_specs import PUBLIC_TOOL_NAMES, validate
from library.parsing import us_eastern_date

Reader = Callable[[str, dict, dict], tuple[int, dict]]
# sport -> that sport's live-score cache ({"fetched_at", "events"}), None when there is none.
LiveReader = Callable[[str], dict | None]
# sport -> the season's graded predictions (library.performance.graded), None when there are none.
GradedReader = Callable[[str], dict | None]

MAX_LIST = 16
# predict-read's 203 is a cached answer being refreshed in the background:
# still the app's current prediction.
OK = (200, 203)
MAX_HISTORY = 26

# Ids, cache bookkeeping and display-only fields: nothing an answer needs.
DROPPED_KEYS = {
    "entity_id", "event_key", "team_id", "model_versions", "model_version", "extra_fingerprint",
    "cached_at_epoch", "event_status", "color", "flag", "retry_after_seconds", "stale", "fingerprint",
    "venue_name", "venue_city", "venue_state", "simulations", "conference_brackets", "cup_bracket",
    "march_madness_bracket", "first_four", "bracket",
}


# Per-game player leaders: most of a game's size. A list of more than
# PLAYER_DETAIL_MAX_GAMES games leaves them out so the whole slate fits.
LIST_DROPPED_KEYS = frozenset({"leaders", "leaders_comparison"})
PLAYER_DETAIL_MAX_GAMES = 3


def prune(value, max_list: int = MAX_LIST, dropped: frozenset[str] = frozenset()):
    """Drops internal keys and empty values, rounds floats, caps lists, and
    turns a stored prediction ({"value", "model_version"}) into its value."""
    if isinstance(value, dict):
        kept = {k: prune(v, max_list, dropped) for k, v in value.items() if k not in DROPPED_KEYS | dropped and v is not None}
        return kept["value"] if set(kept) == {"value"} else kept
    if isinstance(value, list):
        return [prune(v, max_list, dropped) for v in value[:max_list]]
    if isinstance(value, float):
        return round(value, 3)
    return value


def _bounded(result: dict, settings: ToolSettings) -> dict:
    """Halves every list until the JSON fits settings.max_result_chars."""
    limit = settings.max_rows
    while len(json.dumps(result)) > settings.max_result_chars and limit > 1:
        limit //= 2
        result = prune(result, limit)
    if len(json.dumps(result)) > settings.max_result_chars:
        return {"error": "That answer is too large to return. Ask about a narrower part of it."}
    return result


def _unavailable(status: int, body: dict) -> dict:
    if status == 202:
        return {"pending": True, "message": "This prediction is being prepared. Try again in about a minute."}
    if status == 404:
        return {"error": "Not found. Check the sport and event id with list_events."}
    if status == 400:
        return {"error": str(body.get("error", "That request isn't supported."))[:200]}
    return {"error": f"The prediction service answered {status}.", "detail": str(body.get("error", ""))[:200]}


def _games(read: Reader, sport: str, status: str, date: str | None = None) -> tuple[list[dict] | None, dict | None]:
    query = {"status": status, **({"date": date} if date else {})}
    code, body = read(f"/{sport}/events", {}, query)
    return (body.get("events", []), None) if code in OK else (None, _unavailable(code, body))


def _dated_games(read: Reader, sport: str, date: str) -> tuple[list[dict] | None, dict | None]:
    """Every game on one date: the finished ones, then the rest."""
    found = []
    for status in ("completed", "scheduled"):
        events, error = _games(read, sport, status, date)
        if error:
            return None, error
        found += events
    return found, None


def with_tip_off(event: dict) -> dict:
    """The event with its US Eastern tip-off time in place of the UTC kickoff."""
    timed = {k: v for k, v in event.items() if k != "kickoff_time"}
    tip_off = game_rows.tip_off_et(event.get("kickoff_time"))
    return {**timed, "tip_off_et": tip_off} if tip_off else timed


def _game_list(events: list[dict], settings: ToolSettings, stat: str | None = None) -> dict:
    """Totals over every game, then the games themselves up to the cap;
    player detail only when the list is a few games."""
    shown = [with_tip_off(e) for e in events[:settings.max_rows]]
    dropped = frozenset() if len(events) <= PLAYER_DETAIL_MAX_GAMES else LIST_DROPPED_KEYS
    result = {"totals": game_list.totals(events), "count": len(events),
              "events": prune(game_list.with_flags(shown), settings.max_rows, dropped)}
    players = game_list.player_totals(events, stat, settings.max_rows)
    if players:
        result["player_totals"] = players
        if not stat:
            result["player_totals_note"] = ("Summaries only. For every player in one stat (each with team, predicted and actual), "
                                            "call list_events again with stat, e.g. passing_yards.")
    elif stat:
        result["player_totals_note"] = f"No graded {stat} predictions in these games (they appear once games are final)."
    if len(shown) < len(events):
        result["truncated"] = f"Showing {len(shown)} of {len(events)} games; totals cover all of them. Filter by team or conference for the rest."
    return result


# A team or player not playing on the next game day: days ahead to look for its next game.
LOOKAHEAD_DAYS = 7


def _today() -> date:
    return date.fromisoformat(us_eastern_date(datetime.now(UTC)))


def _look_ahead(read: Reader, args: dict) -> tuple[list[dict], str | None]:
    """The team's or player's games on the first day within LOOKAHEAD_DAYS
    that has one, and that day; nothing when the sport can't list by date."""
    for offset in range(1, LOOKAHEAD_DAYS + 1):
        day = (_today() + timedelta(days=offset)).isoformat()
        events, error = _games(read, args["sport"], "scheduled", day)
        if error:
            return [], None
        matching = game_list.filtered(events, args.get("team"), None, args.get("player"))
        if matching:
            return matching, day
    return [], None


def list_events(read: Reader, args: dict, settings: ToolSettings) -> dict:
    when = args.get("when", "upcoming")
    if args.get("date"):
        events, error = _dated_games(read, args["sport"], args["date"])
    else:
        events, error = _games(read, args["sport"], "scheduled" if when == "upcoming" else "completed")
    if error:
        return error
    matching = game_list.filtered(events, args.get("team"), args.get("conference"), args.get("player"))
    period = {"date": args["date"]} if args.get("date") else {"when": when}
    if not matching and when == "upcoming" and not args.get("date") and (args.get("team") or args.get("player")):
        matching, day = _look_ahead(read, args)
        if day:
            period = {"when": when, "next_game_date": day}
    result = {"sport": args["sport"], **period, **_game_list(matching, settings, args.get("stat"))}
    if len(matching) > PLAYER_DETAIL_MAX_GAMES:
        result["note"] = "Player predictions are left out of a list this long; filter by team, or get_event_prediction for one game."
    if args.get("conference") and not matching:
        result["conferences"] = game_list.conferences_seen(events)
    return _bounded(result, settings)


# find_games reads each date in its range: two reads for today, one for any
# other day (finished games before today, scheduled ones after).
MAX_RANGE_DAYS = 7
RANGE_READERS = 4
FIND_GAMES_NOTE = ("Times are US Eastern. pick is the side the model gives the better chance; pick_win_pct its chance, rounded as the app shows it; "
                   "predicted_line is that side and the predicted margin. Copy values as given.")


def _range_days(args: dict) -> tuple[list[date] | None, str | None]:
    """The ET dates find_games reads, or an error; None for the next or latest game day."""
    if args.get("date"):
        return [date.fromisoformat(args["date"])], None
    if not (args.get("start_date") or args.get("end_date")):
        return None, None
    start = date.fromisoformat(args.get("start_date") or args["end_date"])
    end = date.fromisoformat(args.get("end_date") or args["start_date"])
    if end < start:
        return None, "start_date is after end_date."
    if (end - start).days >= MAX_RANGE_DAYS:
        return None, f"A range covers at most {MAX_RANGE_DAYS} days; ask for a shorter one, or use get_model_performance for longer periods."
    return [start + timedelta(days=i) for i in range((end - start).days + 1)], None


def _range_reads(days: list[date]) -> list[tuple[str, str]]:
    today = _today()
    reads = []
    for day in days:
        if day <= today:
            reads.append(("completed", day.isoformat()))
        if day >= today:
            reads.append(("scheduled", day.isoformat()))
    return reads


def _range_games(read: Reader, sport: str, days: list[date]) -> tuple[list[dict] | None, dict | None]:
    reads = _range_reads(days)
    with ThreadPoolExecutor(max_workers=min(RANGE_READERS, len(reads))) as pool:
        answers = list(pool.map(lambda r: _games(read, sport, r[0], r[1]), reads))
    events: list[dict] = []
    for found, error in answers:
        if error:
            return None, error
        events += found
    return events, None


def find_games(read: Reader, args: dict, settings: ToolSettings) -> dict:
    """Head-to-head games as flat rows, filtered and sorted in code."""
    problem = _pct_range_problem(args, ("min_win_pct", "max_win_pct"))
    if problem:
        return problem
    days, problem = _range_days(args)
    if problem:
        return {"error": problem}
    events, error, period = _period_games(read, args, days)
    if error:
        return error
    if not _head_to_head(events):
        return {"error": "This sport's events are fields, not head-to-head games: use list_events or get_event_prediction."}
    matching = game_list.filtered(events, args.get("team"), args.get("conference"))
    result = {"sport": args["sport"], **period}
    if not matching and not days and args.get("when", "upcoming") == "upcoming" and args.get("team"):
        matching, day = _look_ahead(read, args)
        if day:
            result["next_game_date"] = day
    if not matching:
        return _no_games(result, args, events)
    chosen = game_rows.select([game_rows.row(e) for e in matching], args)
    limit = min(args.get("limit") or settings.max_rows, settings.max_rows)
    shown = game_rows.public(chosen[:limit])
    result.update(summary=game_rows.summary(chosen), sorted_by=args.get("sort") or "time", count=len(chosen), games=shown, note=FIND_GAMES_NOTE)
    if len(shown) < len(chosen):
        result["truncated"] = f"Showing {len(shown)} of {len(chosen)} matching games; summary covers all of them."
    return _bounded(result, settings)


def _pct_range_problem(args: dict, keys: tuple[str, str]) -> dict | None:
    for key in keys:
        if args.get(key) is not None and not 50 <= args[key] <= 100:
            return {"error": f"{key} is the picked side's chance, 50 to 100."}
    return None


def _period_games(read: Reader, args: dict, days: list[date]) -> tuple[list[dict] | None, dict | None, dict]:
    """(events, error, period) for the dates asked, else upcoming or recent games."""
    if days:
        events, error = _range_games(read, args["sport"], days)
        return events, error, {"dates": [days[0].isoformat(), days[-1].isoformat()] if len(days) > 1 else days[0].isoformat()}
    when = args.get("when", "upcoming")
    events, error = _games(read, args["sport"], "scheduled" if when == "upcoming" else "completed")
    return events, error, {"when": when}


def _head_to_head(events: list[dict]) -> bool:
    """False for a sport whose events are fields (golf, racing); an empty list is head-to-head."""
    return not events or any(p.get("role") == "home" for e in events for p in e.get("participants") or [])


def _no_games(result: dict, args: dict, events: list[dict]) -> dict:
    wanted = ", ".join(f"{k} {args[k]!r}" for k in ("team", "conference") if args.get(k))
    result["games"] = []
    result["note"] = (f"No games for {wanted} in this period." if wanted else "No games in this period.")
    if args.get("conference"):
        result["conferences"] = game_list.conferences_seen(events)
    return result


# Reads one find_predictions call may make across every sport and date.
MAX_PREDICTION_READS = 24
PREDICTION_READERS = 8
FIND_PREDICTIONS_NOTE = ("Times are US Eastern. confidence_pct is the win pick's chance for the side it picks, rounded as the app shows it; "
                         "tier is the app's HIGH/MED/LOW. error is how far a finished prediction missed, in the stat's units. Copy values as given.")


def _prediction_reads(args: dict, sports: list[str]) -> tuple[list[tuple[str, str, str | None]] | None, str | None]:
    """(sport, status, ET date or None) reads, or an error."""
    days, problem = _range_days(args)
    if problem:
        return None, problem
    wanted = [args["sport"]] if args.get("sport") else sports
    if days:
        reads = [(sport, status, day) for sport in wanted for status, day in _range_reads(days)]
    else:
        status = "completed" if args.get("when") == "recent" else "scheduled"
        reads = [(sport, status, None) for sport in wanted]
    if len(reads) > MAX_PREDICTION_READS:
        return None, f"That covers too many sports and dates at once; name one sport, or at most {MAX_PREDICTION_READS // (2 * len(wanted)) or 1} days."
    return reads, None


def _uses_season_file(args: dict) -> bool:
    """The season so far, or a range that ended before today: the graded file, any length."""
    if args.get("when") == "season":
        return True
    last = args.get("end_date") or args.get("start_date")
    return not args.get("date") and bool(last) and date.fromisoformat(last) < _today()


def _season_rows(args: dict, sports: list[str], graded: GradedReader) -> tuple[list[dict], set[str], set[str], dict]:
    """(rows, sports with no graded file, golf/racing skipped, period) from each sport's graded file."""
    wanted = [args["sport"]] if args.get("sport") else sports
    with ThreadPoolExecutor(max_workers=min(PREDICTION_READERS, len(wanted))) as pool:
        files = list(pool.map(graded, wanted))
    start, end = args.get("start_date"), args.get("end_date")
    team = (args.get("team") or "").strip().upper()
    rows, missing = [], set()
    for sport, document in zip(wanted, files):
        if not document:
            missing.add(sport)
            continue
        rows += [_season_row(sport, entry) for entry in document.get("predictions") or [] if _season_entry_wanted(entry, start, end, team)]
    period = {"when": "season"} if args.get("when") == "season" else {"dates": [start or "season start", end or "today"]}
    return rows, missing, set(), period


def _season_entry_wanted(entry: dict, start: str | None, end: str | None, team: str) -> bool:
    day = entry.get("date") or ""
    if (start and day < start) or (end and day > end):
        return False
    return not team or team in entry.get("matchup", "").upper().split(" AT ") or team == (entry.get("team") or "").upper()


def _season_row(sport: str, entry: dict) -> dict:
    row = {"sport": sport, "status": "completed", **entry, "_time": entry.get("date") or "",
           "_confidence": entry["confidence_pct"] / 100 if "confidence_pct" in entry else None, "_error": entry.get("error")}
    if row["type"] == "win":
        row["prediction"] = f"{entry.get('pick')} to win"
    row.pop("error", None)
    return row


def _live_rows(read: Reader, args: dict, sports: list[str]) -> tuple[list[dict] | None, set[str], set[str], dict | str]:
    """(rows, sports that failed, golf/racing skipped, period) from predict-read's game lists, or an error message."""
    reads, problem = _prediction_reads(args, sports)
    if problem:
        return None, set(), set(), problem
    with ThreadPoolExecutor(max_workers=min(PREDICTION_READERS, len(reads))) as pool:
        answers = list(pool.map(lambda r: (r[0], *_games(read, r[0], r[1], r[2])), reads))
    rows, skipped, failed = [], set(), set()
    for sport, events, error in answers:
        if error:
            failed.add(sport)
            continue
        if not _head_to_head(events):
            skipped.add(sport)
            continue
        for event in game_list.filtered(events, args.get("team"), args.get("conference")):
            rows += prediction_rows.event_rows(sport, event)
    dates = sorted({d for _, _, d in reads if d})
    period = {"dates": dates} if dates else {"when": args.get("when", "upcoming")}
    return rows, failed, skipped, period


def find_predictions(read: Reader, args: dict, settings: ToolSettings, sports: list[str], graded: GradedReader | None = None) -> dict:
    """Every prediction (win pick, margin, total, player stats) in the
    period's head-to-head games, one sport or all, filtered, ranked and
    counted in code. Finished periods read the season's graded file."""
    problem = _pct_range_problem(args, ("min_confidence_pct", "max_confidence_pct"))
    if problem:
        return problem
    season = graded is not None and _uses_season_file(args)
    gathered = _predictions_gathered(read, args, sports, graded, season)
    if "error" in gathered:
        return gathered
    rows, failed, skipped, period = gathered["rows"]
    typed = prediction_rows.of_type(rows, args.get("prediction"))
    chosen, notes = prediction_rows.select(typed, args)
    limit = min(args.get("limit") or settings.max_rows, settings.max_rows)
    wanted = [args["sport"]] if args.get("sport") else sports
    result = {
        "sports": sorted(set(wanted) - skipped - failed),
        **period,
        "prediction": args.get("prediction") or "all",
        "sorted_by": args.get("sort") or prediction_rows.default_sort(args),
        "count": len(chosen), "predictions": prediction_rows.public(chosen[:limit]), "note": FIND_PREDICTIONS_NOTE,
    }
    _add_coverage_notes(result, notes, skipped, failed, season)
    if not typed and rows and args.get("prediction"):
        result["prediction_types"] = prediction_rows.types_seen(rows)
    if len(chosen) > limit:
        result["truncated"] = f"Showing the top {limit} of {len(chosen)} matching predictions."
    return _bounded(result, settings)


def _predictions_gathered(read: Reader, args: dict, sports: list[str], graded: GradedReader | None, season: bool) -> dict:
    """{"rows": (rows, failed, skipped, period)} or {"error": ...}."""
    if args.get("when") == "season" and graded is None:
        return {"error": "Season-long predictions aren't available here."}
    if season:
        if args.get("conference"):
            return {"error": "Season-long predictions can't be filtered by conference; filter by team, or use get_model_performance's by_conference."}
        return {"rows": _season_rows(args, sports, graded)}
    rows, failed, skipped, period = _live_rows(read, args, sports)
    if rows is None:
        return {"error": period}
    return {"rows": (rows, failed, skipped, period)}


def _add_coverage_notes(result: dict, notes: list[str], skipped: set[str], failed: set[str], season: bool) -> None:
    if notes:
        result["filter_notes"] = notes
    if skipped:
        result["not_included"] = f"Golf and racing aren't covered here ({', '.join(sorted(skipped))}): their predictions are per tournament or race, from get_event_prediction."
    if failed:
        result["unavailable"] = sorted(failed)
        if season:
            result["unavailable_note"] = "No graded season file for these sports yet (golf and racing have none)."


def get_live_scores(read: Reader, args: dict, settings: ToolSettings, live: LiveReader) -> dict:
    """Games in progress or just finished: the live-score cache the app's
    live view reads, joined to the day's games for names and predictions."""
    cache = live(args["sport"])
    if not cache or not cache.get("events"):
        return {"sport": args["sport"], "live": [], "note": "No live scores right now."}
    states = list(cache["events"].values())
    if not any("home_score" in state for state in states):
        # A field sport (golf, racing): its cache is already a leaderboard.
        return _bounded({"sport": args["sport"], "fetched_at": cache.get("fetched_at"), "leaderboards": prune(cache["events"], settings.max_rows)}, settings)
    events, error = _games(read, args["sport"], "scheduled")
    if error:
        return error
    games = [with_tip_off(g) for g in game_list.live_games(events, cache)]
    return _bounded({"sport": args["sport"], "fetched_at": cache.get("fetched_at"),
                     "in_progress": sum(1 for g in games if g["live"].get("live")),
                     "games": prune(games, settings.max_rows, LIST_DROPPED_KEYS)}, settings)


def only_player(value, player: str):
    """Keeps, in every list of named rows (a field, a leader list), only
    the rows whose name contains `player`."""
    wanted = player.strip().lower()
    if isinstance(value, dict):
        return {k: only_player(v, player) for k, v in value.items()}
    if isinstance(value, list):
        if value and all(isinstance(row, dict) and "name" in row for row in value):
            return [row for row in value if wanted in (row.get("name") or "").lower()]
        return [only_player(v, player) for v in value]
    return value


def get_event_prediction(read: Reader, args: dict, settings: ToolSettings) -> dict:
    resource = f"/{args['sport']}/predictions/events/{{event_id}}"
    code, body = read(resource, {"event_id": args["event_id"]}, {})
    if code not in OK:
        return _unavailable(code, body)
    result = body.get("result", body)
    if isinstance(result, dict) and result.get("kickoff_time"):
        result = with_tip_off(result)
    if args.get("player"):
        result = only_player(result, args["player"])
    pruned = prune(result, settings.max_rows)
    if args.get("player") and "field" in result and not result["field"]:
        pruned["player_note"] = f"No player matching {args['player']!r} is in this event's field."
    if len(result.get("field") or []) > settings.max_rows:
        pruned["field_note"] = f"Top {settings.max_rows} of {len(result['field'])} by predicted finish; ask about a player by name for the rest."
    return _bounded({"sport": args["sport"], "event_id": args["event_id"], **pruned}, settings)


_PERFORMANCE_KEYS = ("model_name", "version", "kind", "season", "last_period", "history", "vs_baseline_pct", "bias", "bands", "best")


RECENT_PERIODS = 4


def recent_periods(history: list[dict]) -> dict | None:
    """The last RECENT_PERIODS graded periods (about a month of weeks)
    combined, each weighted by how many predictions it graded."""
    periods = [h for h in history if h.get("n") and h.get("value") is not None][-RECENT_PERIODS:]
    graded = sum(h["n"] for h in periods)
    if not graded:
        return None
    value = sum(h["value"] * h["n"] for h in periods) / graded
    return {"from": periods[0].get("label"), "to": periods[-1].get("label"), "periods": len(periods), "value": value, "n": graded}


def _trim_model(model: dict) -> dict:
    entry = {k: model[k] for k in _PERFORMANCE_KEYS if model.get(k) is not None}
    if "history" in entry:
        recent = recent_periods(entry["history"])
        if recent:
            entry["last_4_periods"] = recent
        entry["history"] = entry["history"][-MAX_HISTORY:]
    return entry


MAX_TEAMS = 5


def _team_performance(sport: str, team: str, body: dict) -> dict:
    """One team's win-pick record from the scorecard's per-team breakdown."""
    breakdown = body.get("by_team") or {}
    rows = [r for r in breakdown.get("teams") or [] if game_list.names_team(team, r.get("team"), r.get("name"))]
    result = {"sport": sport, "season": body.get("season"), "generated_at": body.get("generated_at")}
    if body.get("window_days"):
        result["window_days"] = body["window_days"]
    if not breakdown:
        return {**result, "error": "This sport's results aren't broken down by team."}
    if not rows:
        return {**result, "error": f"No graded games for a team matching {team!r}."}
    note = (f"games/correct: win picks in games the team played, over the scorecard's games; recent_*: the last {breakdown.get('recent_days')} days. "
            "A pick counts whichever team it backed.")
    return {**result, "teams": prune(rows[:MAX_TEAMS]), "note": note}


def get_model_performance(read: Reader, args: dict, settings: ToolSettings) -> dict:
    code, body = read(f"/{args['sport']}/model-performance", {}, {})
    if code not in OK:
        return _unavailable(code, body)
    if args.get("team"):
        return _team_performance(args["sport"], args["team"], body)
    models = body.get("models", [])
    wanted = args.get("model")
    chosen = [m for m in models if m.get("model_name") == wanted] if wanted else models
    if not chosen:
        return {"error": f"No model named {wanted!r}.", "models": sorted(m.get("model_name") for m in models)}
    return _bounded({
        "sport": args["sport"],
        "season": body.get("season"),
        "period_kind": body.get("period_kind"),
        "generated_at": body.get("generated_at"),
        "coverage": body.get("coverage"),
        "window_days": body.get("window_days"),
        "window_note": (f"Every figure here covers only the last {body['window_days']} days, not the season."
                        if body.get("window_days") else None),
        "models": prune([_trim_model(m) for m in chosen], MAX_HISTORY),
        "by_conference": prune(body.get("by_conference")),
    }, settings)


BRACKET_NOTE = ("Each bracket shows one simulated run with the typical number of upsets, so a pick can go against "
                "the head-to-head chances (flag 'upset'); 'watch' marks a close matchup. round_odds are over every simulation.")


def get_season_projection(read: Reader, args: dict, settings: ToolSettings) -> dict:
    code, body = read(f"/{args['sport']}/season", {}, {})
    if code not in OK:
        return _unavailable(code, body)
    team, conference = args.get("team"), args.get("conference")
    base = {"sport": args["sport"], "season": body.get("season"), "generated_at": body.get("generated_at")}
    if args.get("view") == "bracket":
        view = season_view.brackets(body, team, conference, settings.max_rows)
        return _bounded({**base, **prune(view, settings.max_rows), "note": BRACKET_NOTE}, settings)
    return _bounded({**base, **prune(season_view.standings(body, team, conference, settings.max_rows), settings.max_rows)}, settings)


_MODEL_INFO_KEYS = ("model_name", "algorithm", "version", "trained_at", "accuracy", "log_loss", "naive_baseline_accuracy",
                    "rmse", "mae", "naive_baseline_rmse", "naive_baseline_mae", "candidates_ranked_by")
MAX_CANDIDATES = 3


def _model_info(card: dict) -> dict:
    entry = {k: card[k] for k in _MODEL_INFO_KEYS if card.get(k) is not None}
    entry["top_features"] = [f.get("feature") for f in card.get("top_features") or []]
    if card.get("candidates"):
        entry["candidates"] = card["candidates"][:MAX_CANDIDATES]
    return entry


def get_model_info(read: Reader, args: dict, settings: ToolSettings) -> dict:
    code, body = read(f"/{args['sport']}/models", {}, {})
    if code not in OK:
        return _unavailable(code, body)
    models = body.get("models", [])
    wanted = args.get("model")
    chosen = [m for m in models if m.get("model_name") == wanted] if wanted else models
    if not chosen:
        return {"error": f"No model named {wanted!r}.", "models": sorted(m.get("model_name") for m in models)}
    return _bounded({"sport": args["sport"], "count": len(chosen), "models": prune([_model_info(m) for m in chosen], settings.max_rows)}, settings)


TOOLS = {
    "find_games": find_games,
    "list_events": list_events,
    "get_event_prediction": get_event_prediction,
    "get_model_performance": get_model_performance,
    "get_season_projection": get_season_projection,
    "get_model_info": get_model_info,
}


def run(name: str, args: dict | None, read: Reader, sports: list[str], settings: ToolSettings, live: LiveReader | None = None,
        graded: GradedReader | None = None) -> dict:
    if name not in PUBLIC_TOOL_NAMES:
        raise ValueError(f"{name!r} is not a public tool")
    checked = validate(name, args, sports)
    if name == "get_performance_overview":
        return _bounded(prune(performance_overview.overview(read, sports, checked.get("model")), settings.max_rows), settings)
    if name == "find_predictions":
        return find_predictions(read, checked, settings, sports, graded)
    if name == "get_live_scores":
        if live is None:
            raise ValueError("Live scores aren't available here.")
        return get_live_scores(read, checked, settings, live)
    return TOOLS[name](read, checked, settings)
