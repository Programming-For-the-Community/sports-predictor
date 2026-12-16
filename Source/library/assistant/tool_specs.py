"""
The assistant's tool definitions -- the one source both the agents (which
hand them to the model) and the tool Lambdas (which validate every call
against them) read. Built per call from the sport registry's sports
(library.assistant.sports), so a new sport needs no change here.

The public agent's role can invoke only the public tool Lambda, so the admin
tools are out of its reach whatever the model asks for; the admin agent may
call both sets.
"""
from __future__ import annotations

import re
from datetime import date

TRAFFIC_SOURCES = ["all", "waf_cloudfront", "waf_api", "api_gateway"]
MAX_STRING = 64

PUBLIC_TOOL_NAMES = frozenset({
    "find_games", "find_predictions", "list_events", "get_event_prediction", "get_model_performance", "get_season_projection", "get_live_scores", "get_model_info",
    "get_performance_overview",
})
FAVORITE_TOOL_NAMES = frozenset({"save_favorite", "clear_favorites"})
PREFERENCE_TOOL_NAMES = frozenset({"forget_preferences"})
ADMIN_TOOL_NAMES = frozenset({
    "get_cost_summary", "get_denied_locations", "get_repeat_offenders", "get_denied_endpoints",
    "get_denied_trend", "get_api_traffic", "get_lambda_health", "get_pipeline_health", "get_assistant_usage", "get_training_runs",
    "get_training_results", "get_alarms", "get_lambda_errors", "get_assistant_performance", "get_model_costs",
})

_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATE = {"type": "string", "description": "Date as YYYY-MM-DD (UTC)."}
_TEAM = {"type": "string", "description": "Only this team: abbreviation (DET) or part of its name."}
_CONFERENCE = {"type": "string", "description": "Only teams from this conference or division, as the app names it (Big Ten, SEC, AFC North)."}
_WEEK_BACK = "Defaults to 7 days ago."
_SOURCE = {"type": "string", "enum": TRAFFIC_SOURCES, "description": "Which log to count. Defaults to all."}


class ToolInputError(ValueError):
    """A tool call whose arguments don't match its definition."""


ANY_SPORT = "One sport. Omit for every sport."


def _tool(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {
        "name": name,
        "description": description,
        "input_schema": {"type": "object", "properties": properties, "required": required, "additionalProperties": False},
    }


def _range(default: str) -> dict:
    return {
        "start_date": {**_DATE, "description": f"First day included, YYYY-MM-DD (UTC). {default}"},
        "end_date": {**_DATE, "description": "Last day included, YYYY-MM-DD (UTC). Defaults to today."},
    }


_ET_DATE = "YYYY-MM-DD, U.S. Eastern (as the app dates games)."


def _find_games(sport: dict) -> dict:
    return _tool(
        "find_games",
        "Games for a head-to-head sport as one flat row each, ready to show: tip-off time in U.S. Eastern, matchup, conference, the model's pick with its win %, "
        "predicted line, score and total, the betting favourite, upset flag, and for finished games the final score and whether the pick was right. "
        "Filters, sorting and counting run here, over every game in the period, so use it for any list, ranking, range or count of games "
        "(\"games tonight\", \"picks between 60 and 75%\", \"most confident\", \"closest games\", \"Big Ten results this week\"). "
        "summary covers every matching game even when the rows are cut short. Not for golf or racing, and no player predictions: use list_events or get_event_prediction for those.",
        {"sport": sport,
         "when": {"type": "string", "enum": ["upcoming", "recent"], "description": "With no dates: the next game day (default) or the latest finished one."},
         "date": {"type": "string", "description": f"One game date, {_ET_DATE} \"Tonight\" is today's date."},
         "start_date": {"type": "string", "description": f"First date of a range of up to 7 days, {_ET_DATE}"},
         "end_date": {"type": "string", "description": f"Last date of the range, {_ET_DATE}"},
         "team": {**_TEAM, "description": "Only games with this team: abbreviation (DET) or whole words of its name."},
         "conference": {**_CONFERENCE, "description": "Only games with a team from this conference, as the app names it (Big Ten, SEC)."},
         "min_win_pct": {"type": "integer", "description": "Only games where the picked side's win chance is at least this whole percent (50-100), whichever side is picked."},
         "max_win_pct": {"type": "integer", "description": "Only games where the picked side's win chance is at most this whole percent (50-100)."},
         "upset": {"type": "string", "enum": ["upset", "upset_watch", "any"], "description": "Only games with this upset flag."},
         "result": {"type": "string", "enum": ["correct", "wrong"], "description": "Finished games only: picks that were right, or wrong."},
         "sort": {"type": "string", "enum": ["time", "confidence", "margin", "total", "upset_risk"],
                  "description": "time (default, earliest first); confidence (picked side's chance, highest first); margin (predicted margin, widest first); "
                                 "total (predicted total, highest first); upset_risk (the betting favourite's chance, lowest first)."},
         "order": {"type": "string", "enum": ["asc", "desc"], "description": "Reverses the sort's usual direction, e.g. confidence asc for the closest games."},
         "limit": {"type": "integer", "description": "Rows to return (the top N after sorting). summary still counts every match."}},
        ["sport"],
    )


def _find_predictions(sport: dict) -> dict:
    return _tool(
        "find_predictions",
        "Rank or count individual predictions across games, and across every sport when sport is omitted: each win pick, predicted margin, predicted total "
        "and each listed player's predicted stats is its own row (sport, game, tip-off in U.S. Eastern, prediction, and once played the actual result and error). "
        "Use it for \"top N predictions\", ranges and counts over predictions: \"top 5 NFL predictions between 75 and 80% confidence\", "
        "\"top win picks today across all sports\", \"passing yards predictions that missed by 30 to 50 yards\". "
        "Only win picks have a confidence (min/max_confidence_pct); margin, totals and player stats are judged by error once played (min/max_error). "
        "Golf and racing are not covered.",
        {"sport": {**sport, "description": "One sport. Omit for every head-to-head sport."},
         "prediction": {"type": "string", "description": "win, margin, total, player (every player stat), a player stat (passing_yards, rushing_yards, "
                                                         "receiving_yards, points, rebounds, assists, goals, ...), or all (default)."},
         "when": {"type": "string", "enum": ["upcoming", "recent", "season"],
                  "description": "With no dates: each sport's next game day (default), its latest finished one, or season (every finished game this season)."},
         "date": {"type": "string", "description": f"One game date, {_ET_DATE} \"Today\" or \"tonight\" is today's date."},
         "start_date": {"type": "string", "description": f"First date of a range, {_ET_DATE} A range ending before today can be any length; one reaching today or later, at most 7 days."},
         "end_date": {"type": "string", "description": f"Last date of the range, {_ET_DATE}"},
         "team": {**_TEAM, "description": "Only games with this team (abbreviation for season-long and past ranges)."},
         "conference": {**_CONFERENCE, "description": "Only games with a team from this conference (upcoming and single dates only)."},
         "min_confidence_pct": {"type": "number", "description": "Win picks whose chance for the picked side is at least this percent (50-100)."},
         "max_confidence_pct": {"type": "number", "description": "Win picks whose chance for the picked side is at most this percent (50-100)."},
         "min_error": {"type": "number", "description": "Finished predictions that missed by at least this much, in the stat's units (yards, points)."},
         "max_error": {"type": "number", "description": "Finished predictions that missed by at most this much."},
         "result": {"type": "string", "enum": ["correct", "wrong"], "description": "Finished win picks that were right, or wrong."},
         "sort": {"type": "string", "enum": ["confidence", "error", "predicted", "time"],
                  "description": "confidence (highest first; the default), error (biggest miss first; the default with an error range), "
                                 "predicted (highest predicted amount first; the default for one stat), time (earliest first)."},
         "order": {"type": "string", "enum": ["asc", "desc"], "description": "Reverses the sort's usual direction."},
         "limit": {"type": "integer", "description": "Rows to return (the top N after sorting); count still covers every match."}},
        [],
    )


def _public(sport: dict) -> list[dict]:
    return [
        _find_games(sport),
        _find_predictions(sport),
        _tool(
            "list_events",
            "List this app's games for a sport with each prediction: the next game day ('upcoming'), the most recent one ('recent', with results and whether each pick was right), or any one date. "
            "totals covers every game (picks graded and correct, accuracy, UPSET and UPSET WATCH counts, and the same per conference where teams have one) even when the list itself is cut short; each game carries its upset flag. "
            "A list of three games or fewer (filter by team) also has each game's player predictions, with actual stats once played; "
            "for finished games, player_totals sums up every game's player predictions per stat (graded, average miss, lean, biggest misses). "
            "Games in progress still count as upcoming: use get_live_scores for live games.",
            {"sport": sport, "when": {"type": "string", "enum": ["upcoming", "recent"], "description": "Which game day. Ignored when date is given; defaults to upcoming."},
             "date": {**_DATE, "description": "One game date, YYYY-MM-DD (U.S. Eastern, as the app dates games): every game that day, played or not. Not for golf or racing."},
             "team": {**_TEAM, "description": "Only games with this team: abbreviation (DET) or part of its name."},
             "conference": {**_CONFERENCE, "description": "Only games with a team from this conference, as the app names it (Big Ten, SEC)."},
             "stat": {"type": "string", "description": "For finished games: every graded player for this stat (passing_yards, rushing_yards, receiving_yards, points, rebounds, assists, goals...) with team, predicted, actual and miss."},
             "player": {"type": "string", "description": "Only the game whose player predictions include this player (part of the name): finds a player's game without knowing their team."}},
            ["sport"],
        ),
        _tool(
            "get_live_scores",
            "Games in progress or just finished right now: live score and game clock, with the model's prediction for each. Golf and racing return their live leaderboards.",
            {"sport": sport},
            ["sport"],
        ),
        _tool(
            "get_event_prediction",
            "Get this app's prediction for one game: win probability, predicted margin and scores, and predicted player stats for each team's likely leaders. "
            "For golf and racing, the whole field ranked by predicted finish (and actual results once under way).",
            {"sport": sport, "event_id": {"type": "string", "description": "Event id from list_events."},
             "player": {"type": "string", "description": "Only this player (or golfer, driver): part of their name."}},
            ["sport", "event_id"],
        ),
        _tool(
            "get_model_performance",
            "Get how this app's models have performed this season, including the player-stat models (player-prop-passing-yards, player-prop-points, ...): per model, the season result, the latest period, the last 4 periods combined (last_4_periods: about the last month), a period-by-period trend and accuracy by confidence band, plus win-pick accuracy by conference where teams have conferences (by_conference; window_days, when set, limits it to recent days).",
            {"sport": sport, "model": {"type": "string", "description": "Optional model name, e.g. win-probability. Omit for all models."},
             "team": {**_TEAM, "description": "One team instead: how often the win pick was right in its games, overall and in the last 30 days."}},
            ["sport"],
        ),
        _tool(
            "get_performance_overview",
            "Every sport's model results side by side this season: one row per model with its season result, how many predictions that covers, and how it compares with a simple baseline. "
            "For comparing sports or finding where the models do best or worst; get_model_performance has one sport's detail.",
            {"model": {"type": "string", "description": "Only models whose name contains this, e.g. win-probability."}},
            [],
        ),
        _tool(
            "get_season_projection",
            "Get this app's season projection for a sport. view 'standings' (default): projected records and playoff or title chances, ranked, plus stat leaderboards and NBA Cup groups. "
            "view 'bracket': the simulated playoff or tournament brackets, one row per matchup with each side's chance, plus each team's chance of reaching each round.",
            {"sport": sport, "view": {"type": "string", "enum": ["standings", "bracket"], "description": "Defaults to standings."},
             "team": _TEAM, "conference": _CONFERENCE},
            ["sport"],
        ),
        _tool(
            "get_model_info",
            "About the models behind the predictions: each model's current version, when it was trained, its algorithm, test-set accuracy or error against a simple baseline, and the inputs it leans on most.",
            {"sport": sport, "model": {"type": "string", "description": "Optional model name, e.g. win-probability. Omit for all models."}},
            ["sport"],
        ),
    ]


def _favorites(sport: dict) -> list[dict]:
    return [
        _tool(
            "save_favorite",
            "Save the user's favourite for a sport, only when the user names one: one per sport, replacing any earlier one. "
            "One call per sport; several in one answer is fine.",
            {"sport": sport, "team": {"type": "string", "description": "The team as the user named it (Minnesota Gophers) or its abbreviation; for golf and racing, the player's or driver's name. The tool finds the app's team and says which it saved."}},
            ["sport", "team"],
        ),
        _tool(
            "clear_favorites",
            "Remove the user's saved favourites, only when the user asks to remove or forget them. Omit sport to clear all.",
            {"sport": sport},
            [],
        ),
        _tool(
            "forget_preferences",
            "Forget every preference the user has stated about how you answer (tables, length, detail), only when they ask you to forget them.",
            {},
            [],
        ),
    ]


def _admin(sport: dict) -> list[dict]:
    return [
        _tool(
            "get_cost_summary",
            "This project's AWS spend (Project-tagged only) for a date range, grouped one way, with the budget, the month forecast and the change against the previous period of the same length.",
            {**_range("Defaults to the first of this month."),
             "group_by": {"type": "string", "enum": ["service", "sport", "component", "sport_component"], "description": "Breakdown. Defaults to service."}},
            [],
        ),
        _tool("get_denied_locations", "Blocked or denied requests by client country for a date range.",
              {**_range(_WEEK_BACK), "source": _SOURCE}, []),
        _tool(
            "get_repeat_offenders",
            "Client IPs that were blocked repeatedly in a date range. An IP counts as serious when it reaches min_blocks or was blocked on min_days different days.",
            {**_range("Defaults to 30 days ago."), "source": _SOURCE,
             "min_blocks": {"type": "integer", "description": "Blocks needed to count as serious."},
             "min_days": {"type": "integer", "description": "Separate days needed to count as serious."}},
            [],
        ),
        _tool("get_denied_endpoints", "The paths blocked or denied requests asked for in a date range, each marked as a real app route or a probe.",
              {**_range(_WEEK_BACK), "source": _SOURCE}, []),
        _tool("get_denied_trend", "Blocked or denied requests over time by rule: hourly for short ranges, daily beyond.",
              {**_range(_WEEK_BACK), "source": _SOURCE}, []),
        _tool("get_api_traffic", "API Gateway requests, 4xx, 5xx and p95 latency for a date range (up to 455 days back), plus denied requests by route.",
              _range(_WEEK_BACK), []),
        _tool("get_lambda_health", "This project's Lambda functions with the most errors, throttles and timeouts in a date range (up to 455 days back).",
              _range(_WEEK_BACK), []),
        _tool(
            "get_pipeline_health",
            "Whether each sport's data is flowing now: its newest finished game and next scheduled one, games still marked scheduled two or more days after their date, "
            "and each pipeline Lambda's (ingest, normalize, predict, live scores) runs, errors and last run over the last 48 hours.",
            {"sport": {**sport, "description": ANY_SPORT}},
            [],
        ),
        _tool(
            "get_training_runs",
            "Model training runs in a date range (the weekly training orchestrator): each run's start, status and wall-clock minutes, its "
            "slowest models, the average run time, and each model's average and longest training minutes.",
            {**_range("Defaults to 30 days ago."), "sport": {**sport, "description": "Only this sport's models in the per-model times."}},
            [],
        ),
        _tool(
            "get_training_results",
            "What model training produced in a date range: which models promoted a new version (and each one's new score against the champion it "
            "replaced, the metric and the margin it had to clear), how many kept their champion, per sport, and whether a training run is still going. "
            "For \"how many models promoted today\" or \"did the NFL win model improve\"; get_training_runs has run times.",
            {**_range("Defaults to 7 days ago."), "sport": {**sport, "description": ANY_SPORT}},
            [],
        ),
        _tool(
            "get_alarms",
            "This project's CloudWatch alarms: which are in ALARM now (with the reason), every alarm's state, and how often each fired in a date range.",
            _range(_WEEK_BACK),
            [],
        ),
        _tool(
            "get_lambda_errors",
            "Why Lambda functions are failing: the newest error lines (exceptions, tracebacks, timeouts) from a function's logs in a date range, "
            "identifiers redacted. Name a function, or omit it for the functions with the most errors.",
            {**_range("Defaults to yesterday."),
             "function": {"type": "string", "description": "Part of the function's name, e.g. nfl-ingest or predict-read."}},
            [],
        ),
        _tool(
            "get_assistant_performance",
            "How well the two assistants answer, from each turn's log (last 14 days): turns by outcome with average and p95 seconds, lookups and "
            "steps per answer, answers sent back by each answer check, answers replaced by a 'couldn't' message, failed lookups, the lookup mix, "
            "and recent problem turns. get_assistant_usage has questions per day and tokens.",
            {**_range(_WEEK_BACK), "agent": {"type": "string", "enum": ["public", "admin"], "description": "One agent. Omit for both."}},
            [],
        ),
        _tool(
            "get_model_costs",
            "Spend per sport by component (training, serving, ingestion, ...) for a date range, and each model's estimated share of its sport's "
            "training spend, split by its training-task minutes in the same dates.",
            {**_range("Defaults to the first of this month."), "sport": {**sport, "description": ANY_SPORT}},
            [],
        ),
        _tool(
            "get_assistant_usage",
            "How much the two assistants (public and admin) were used in a date range: questions per day, how each ended (answered, blocked, out of questions, "
            "session full, failed), distinct users per day, model tokens and lookups per question.",
            {**_range(_WEEK_BACK), "agent": {"type": "string", "enum": ["public", "admin"], "description": "One agent. Omit for both."}},
            [],
        ),
    ]


def all_tools(sports: list[str]) -> list[dict]:
    sport = {"type": "string", "enum": list(sports), "description": "Sport key."}
    return _public(sport) + _favorites(sport) + _admin(sport)


def anthropic_tools(names: frozenset[str] | set[str], sports: list[str]) -> list[dict]:
    """The definitions in the Messages API's tool shape, in a stable order so
    the prompt prefix caches. Arguments are checked by validate() where each
    tool runs."""
    return [t for t in all_tools(sports) if t["name"] in names]


def _check_value(key: str, prop: dict, value) -> None:
    if prop["type"] == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ToolInputError(f"{key} must be a number, 0 or more")
        return
    if prop["type"] == "integer":
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ToolInputError(f"{key} must be a positive whole number")
        return
    if not isinstance(value, str) or len(value) > MAX_STRING:
        raise ToolInputError(f"{key} must be a short string")
    if "enum" in prop and value not in prop["enum"]:
        raise ToolInputError(f"{key} must be one of {prop['enum']}")
    if key == "date" or key.endswith("_date"):
        _check_date(key, value)


def _check_date(key: str, value: str) -> None:
    if not _DATE_PATTERN.match(value):
        raise ToolInputError(f"{key} must be YYYY-MM-DD")
    try:
        date.fromisoformat(value)
    except ValueError as error:
        raise ToolInputError(f"{key} is not a real date") from error


def validate(name: str, args: dict | None, sports: list[str]) -> dict:
    """Checks args against the tool's schema and returns them; raises
    ToolInputError on any mismatch, including keys the schema doesn't name."""
    tool = next((t for t in all_tools(sports) if t["name"] == name), None)
    if tool is None:
        raise ToolInputError(f"Unknown tool {name!r}")
    schema = tool["input_schema"]
    args = dict(args or {})
    unknown = set(args) - set(schema["properties"])
    if unknown:
        raise ToolInputError(f"Unknown argument(s) for {name}: {sorted(unknown)}")
    missing = [key for key in schema["required"] if args.get(key) in (None, "")]
    if missing:
        raise ToolInputError(f"Missing argument(s) for {name}: {missing}")
    for key, value in args.items():
        _check_value(key, schema["properties"][key], value)
    return args
