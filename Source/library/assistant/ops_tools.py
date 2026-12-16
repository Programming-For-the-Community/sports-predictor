"""
The admin agent's operations tools: CloudWatch alarms and their recent
history, the error lines behind Lambda failures, how the two assistants
are performing (from their per-turn log lines, library.assistant.turn_log),
and each model's estimated share of its sport's training spend.

Log text is redacted before it reaches the model: account ids, ARNs, IP
addresses, access key ids and email addresses.
"""
from __future__ import annotations

import re
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta, timezone

from library.assistant import cost_tools, metric_tools, training_runs
from library.assistant.date_ranges import requested_range, today

MAX_ALARM_HISTORY = 500
ERROR_PATTERN = '?ERROR ?Error ?Exception ?Traceback ?"Task timed out" ?"Runtime exited"'
ERROR_LINES = 8
ERROR_FUNCTIONS = 3
MAX_LINE = 300
MAX_SCANNED = 1000
# The runtimes' log groups keep 14 days.
TURN_LOG_DAYS = 14
QUERY_WAIT_SECONDS = 25
SLOW_TURN_SECONDS = 30
EXAMPLES = 10

_REDACTIONS = (
    (re.compile(r"arn:aws[\w-]*:[^\s\"',)]+"), "<arn>"),
    (re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b"), "<key>"),
    (re.compile(r"\b\d{12}\b"), "<account>"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"), "<ip>"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), "<email>"),
)


def redact(text: str) -> str:
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def _range(args: dict, default_days: int, max_days: int | None = None) -> tuple[date, date, datetime, datetime, str | None]:
    """(start, end, begin, finish, note): a UTC date range, clipped to max_days back."""
    start, end = requested_range(args, default_days)
    note = None
    if max_days is not None and start < today() - timedelta(days=max_days):
        start = today() - timedelta(days=max_days)
        note = f"Only the last {max_days} days are kept; the range starts {start.isoformat()}."
    begin = datetime.combine(start, datetime.min.time(), tzinfo=UTC)
    finish = min(datetime.combine(end + timedelta(days=1), datetime.min.time(), tzinfo=UTC), datetime.now(UTC))
    return start, end, begin, finish, note


def _short(name: str, project: str) -> str:
    return name.removeprefix(f"{project}-")


# ---- alarms -------------------------------------------------------------

def _alarm_row(alarm: dict, project: str) -> dict:
    changed = alarm.get("StateUpdatedTimestamp")
    return {"alarm": _short(alarm["AlarmName"], project), "state": alarm.get("StateValue"),
            "since_utc": changed.astimezone(UTC).strftime("%Y-%m-%d %H:%M") if changed else None,
            "reason": redact(alarm.get("StateReason", ""))[:200],
            "description": redact(alarm.get("AlarmDescription") or "")[:160] or None}


def _fired(cloudwatch, project: str, begin: datetime, finish: datetime) -> dict[str, list[str]]:
    """Each project alarm's changes into ALARM in the range, by short name."""
    fired: dict[str, list[str]] = defaultdict(list)
    seen = 0
    for page in cloudwatch.get_paginator("describe_alarm_history").paginate(HistoryItemType="StateUpdate", StartDate=begin, EndDate=finish):
        for item in page.get("AlarmHistoryItems", []):
            seen += 1
            if item["AlarmName"].startswith(f"{project}-") and "to ALARM" in item.get("HistorySummary", ""):
                fired[_short(item["AlarmName"], project)].append(item["Timestamp"].astimezone(UTC).strftime("%Y-%m-%d %H:%M"))
        if seen >= MAX_ALARM_HISTORY:
            break
    return fired


def alarms(args: dict, cloudwatch, project: str) -> dict:
    start, end, begin, finish, _ = _range(args, 7)
    current = [
        _alarm_row(alarm, project)
        for page in cloudwatch.get_paginator("describe_alarms").paginate(AlarmNamePrefix=f"{project}-", AlarmTypes=["MetricAlarm", "CompositeAlarm"])
        for alarm in page.get("MetricAlarms", []) + page.get("CompositeAlarms", [])
    ]
    fired = _fired(cloudwatch, project, begin, finish)
    history = sorted(({"alarm": a, "times_fired": len(t), "last_fired_utc": max(t)} for a, t in fired.items()), key=lambda r: -r["times_fired"])
    in_alarm = [a for a in current if a["state"] == "ALARM"]
    return {
        "start_date": start.isoformat(), "end_date": end.isoformat(),
        "summary": {"alarms": len(current), "in_alarm": len(in_alarm), "insufficient_data": sum(1 for a in current if a["state"] == "INSUFFICIENT_DATA"),
                    "fired_in_range": sum(r["times_fired"] for r in history)},
        "in_alarm_now": in_alarm, "fired": history,
        "all_alarms": [{k: a[k] for k in ("alarm", "state", "since_utc")} for a in current],
        "note": "Times are UTC. fired counts each change into the ALARM state in the range.",
    }


# ---- Lambda errors ------------------------------------------------------

def _error_lines(logs, group: str, begin: datetime, finish: datetime) -> tuple[int, list[dict]]:
    kwargs = {"logGroupName": group, "startTime": int(begin.timestamp() * 1000), "endTime": int(finish.timestamp() * 1000),
              "filterPattern": ERROR_PATTERN}
    found, lines = 0, []
    try:
        for page in logs.get_paginator("filter_log_events").paginate(**kwargs):
            for event in page.get("events", []):
                found += 1
                lines.append(event)
            if found >= MAX_SCANNED:
                break
    except logs.exceptions.ResourceNotFoundException:
        return 0, []
    newest = sorted(lines, key=lambda e: -e["timestamp"])[:ERROR_LINES]
    return found, [{"at_utc": datetime.fromtimestamp(e["timestamp"] / 1000, UTC).strftime("%Y-%m-%d %H:%M:%S"),
                    "line": redact(" ".join(e["message"].split()))[:MAX_LINE]} for e in newest]


def lambda_errors(args: dict, cloudwatch, lambda_client, logs, project: str) -> dict:
    """The newest error lines of one function (function: part of its name),
    or of the functions with the most errors in the range."""
    start, end, begin, finish, _ = _range(args, 1)
    functions = metric_tools._project_functions(lambda_client, project)
    wanted = (args.get("function") or "").strip().lower()
    if wanted:
        chosen = [f for f in functions if wanted in _short(f["FunctionName"], project).lower()][:ERROR_FUNCTIONS]
        if not chosen:
            return {"error": f"No function matching {wanted!r}.", "functions": sorted(_short(f["FunctionName"], project) for f in functions)[:60]}
    else:
        health = metric_tools.lambda_health(args, cloudwatch, lambda_client, project)
        names = [row["function"] for row in health["functions"] if row["errors"] or row["hit_timeout"]][:ERROR_FUNCTIONS]
        chosen = [f for f in functions if _short(f["FunctionName"], project) in names]
        if not chosen:
            return {"start_date": start.isoformat(), "end_date": end.isoformat(), "functions": [],
                    "note": "No function had errors or timeouts in this range."}
    def one(fn: dict) -> dict:
        group = (fn.get("LoggingConfig") or {}).get("LogGroup") or f"/aws/lambda/{fn['FunctionName']}"
        found, lines = _error_lines(logs, group, begin, finish)
        return {"function": _short(fn["FunctionName"], project), "error_lines_found": found if found < MAX_SCANNED else f"{MAX_SCANNED}+",
                "newest": lines}
    with ThreadPoolExecutor(max_workers=ERROR_FUNCTIONS) as pool:
        rows = list(pool.map(one, chosen))
    return {"start_date": start.isoformat(), "end_date": end.isoformat(), "functions": rows,
            "note": "Lines matching error words (ERROR, Exception, Traceback, timeouts), newest first, with identifiers redacted. Times are UTC."}


# ---- assistant performance ----------------------------------------------

_TURNS = 'filter assistant_turn = 1 and outcome != "status"'
QUERIES = {
    "by_outcome": f"{_TURNS} | stats count(*) as turns, avg(seconds) as avg_seconds, pct(seconds, 95) as p95_seconds, "
                  "avg(lookups) as avg_lookups, avg(steps) as avg_steps, sum(fell_back) as fell_back, sum(carried) as reused_results, "
                  "avg(input_tokens) as avg_input_tokens by agent, outcome",
    "sent_back": f'{_TURNS} and sent_back != "" | stats count(*) as turns by agent, sent_back | sort turns desc',
    "failed_lookups": f'{_TURNS} and failed_tools != "" | stats count(*) as turns by agent, failed_tools | sort turns desc | limit 20',
    "tools": f"{_TURNS} | stats count(*) as turns by agent, tools | sort turns desc | limit 15",
    "examples": f'{_TURNS} and (fell_back = 1 or outcome = "failed" or seconds > {SLOW_TURN_SECONDS}) '
                "| fields @timestamp, agent, outcome, seconds, lookups, sent_back, failed_tools, substr(question, 0, 120) as question_start "
                f"| sort @timestamp desc | limit {EXAMPLES}",
}


def _log_groups(logs, prefix: str) -> list[str]:
    groups = []
    for page in logs.get_paginator("describe_log_groups").paginate(logGroupNamePrefix=prefix):
        groups.extend(g["logGroupName"] for g in page.get("logGroups", []))
    return groups


def _agent_of(group: str, prefix: str) -> str:
    return group.removeprefix(prefix).split("-")[0]


def _run_queries(logs, groups: list[str], begin: datetime, finish: datetime) -> dict[str, list[dict]]:
    ids = {name: logs.start_query(logGroupNames=groups, startTime=int(begin.timestamp()), endTime=int(finish.timestamp()), queryString=q)["queryId"]
           for name, q in QUERIES.items()}
    results: dict[str, list[dict]] = {}
    deadline = time.monotonic() + QUERY_WAIT_SECONDS
    while ids and time.monotonic() < deadline:
        for name, query_id in list(ids.items()):
            response = logs.get_query_results(queryId=query_id)
            if response["status"] in ("Complete", "Failed", "Cancelled", "Timeout"):
                results[name] = [{f["field"]: f["value"] for f in row if not f["field"].startswith("@ptr")} for row in response.get("results", [])]
                del ids[name]
        if ids:
            time.sleep(1)
    for name in ids:
        results[name] = []
    return results


def _numbers(row: dict) -> dict:
    out = {}
    for key, value in row.items():
        try:
            number = float(value)
            out[key] = round(number, 1) if not number.is_integer() else int(number)
        except (TypeError, ValueError):
            out[key] = redact(value) if isinstance(value, str) else value
    return out


def assistant_performance(args: dict, logs, prefix: str) -> dict:
    start, end, begin, finish, note = _range(args, 7, TURN_LOG_DAYS)
    groups = _log_groups(logs, prefix)
    if args.get("agent"):
        groups = [g for g in groups if _agent_of(g, prefix) == args["agent"]]
    if not groups:
        return {"error": "No assistant log groups found."}
    results = _run_queries(logs, groups, begin, finish)
    return {
        "start_date": start.isoformat(), "end_date": end.isoformat(), **({"range_note": note} if note else {}),
        "by_outcome": [_numbers(r) for r in results["by_outcome"]],
        "sent_back": [_numbers(r) for r in results["sent_back"]],
        "failed_lookups": [_numbers(r) for r in results["failed_lookups"]],
        "lookup_mix": [_numbers(r) for r in results["tools"]],
        "problem_turns": [_numbers(r) for r in results["examples"]],
        "note": ("seconds is the whole answer, question to reply. sent_back names the answer check that made the model rewrite once "
                 "(no_lookup, unsourced_figures, times, pair_table, wide_table, unfinished, unsaved_claim); fell_back counts answers replaced "
                 "by a 'couldn't' message. reused_results counts follow-ups answered from the previous answer's data. "
                 f"problem_turns: failed, fell back, or slower than {SLOW_TURN_SECONDS}s. Turns from before these fields were logged have no seconds."),
    }


# ---- cost per model -----------------------------------------------------

def model_costs(s3, sfn, state_machine_arn: str, args: dict) -> dict:
    """Each sport's spend by component, and its training spend split across
    its models by their share of training-task minutes in the same dates."""
    costs = cost_tools.cost_summary(s3, {**{k: args[k] for k in ("start_date", "end_date") if args.get(k)}, "group_by": "sport_component"})
    start, end = date.fromisoformat(costs["start_date"]), date.fromisoformat(costs["end_date"])
    training = training_runs.report(sfn, state_machine_arn, start, end, args.get("sport"), all_models=True)
    by_sport: dict[str, dict[str, float]] = defaultdict(dict)
    for group in _all_groups(s3, costs):
        sport, _, component = group["name"].partition("/")
        by_sport[sport][component] = group["usd"]
    minutes: dict[str, dict[str, float]] = defaultdict(dict)
    for row in training["all_models"]:
        minutes[row["sport"]][row["model"]] = row["total_minutes"]
    wanted = [args["sport"]] if args.get("sport") else sorted(s for s in by_sport if s not in ("", "Misc", "untagged"))
    sports = []
    for sport in wanted:
        components = by_sport.get(sport, {})
        training_usd = components.get("training", 0.0)
        sport_minutes = sum(minutes.get(sport, {}).values())
        models = sorted(({"model": model, "training_minutes": round(m, 1),
                          "est_training_usd": round(training_usd * m / sport_minutes, 2) if sport_minutes else None}
                         for model, m in minutes.get(sport, {}).items()), key=lambda r: -(r["est_training_usd"] or 0))
        sports.append({"sport": sport, "total_usd": round(sum(components.values()), 2),
                       "by_component_usd": {k: round(v, 2) for k, v in sorted(components.items(), key=lambda kv: -kv[1])},
                       "training_usd": round(training_usd, 2), "models": models})
    return {
        "start_date": costs["start_date"], "end_date": costs["end_date"], **({"history_note": costs["note"]} if costs.get("history_starts") else {}),
        "currency": "USD", "sports": sports,
        "note": ("Spend is tagged by sport and component, not by model. est_training_usd splits a sport's training spend by each model's share "
                 "of that sport's training-task minutes in these dates: an estimate. Serving and ingestion are shared by a sport's models."),
    }


def _all_groups(s3, costs: dict) -> list[dict]:
    """Every sport/component total (cost_summary keeps only the top ones)."""
    start, end = date.fromisoformat(costs["start_date"]), date.fromisoformat(costs["end_date"])
    docs = cost_tools._daily(s3, [start + timedelta(days=i) for i in range((end - start).days + 1)])
    _, groups, _ = cost_tools._total(docs, "sport_component")
    return [{"name": k, "usd": v} for k, v in groups.items()]
