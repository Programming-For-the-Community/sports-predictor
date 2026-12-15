from datetime import UTC, date, datetime

from botocore.exceptions import ClientError

from library.assistant import ops_tools, training_results


class _ModelBucket:
    """current.json pointers and model cards by key; any other key is AccessDenied, as for the admin role."""

    def __init__(self, cards: dict[tuple[str, str], list[dict]]):
        self.objects = {}
        for (sport, model), versions in cards.items():
            self.objects[f"{sport}/{model}/current.json"] = {"version": versions[-1]["version"]}
            for card in versions:
                self.objects[f"{sport}/{model}/v{card['version']}/model_card.json"] = card
        self.folders = {}
        for sport, model in cards:
            self.folders.setdefault(sport, []).append(model)

    def list_prefixes(self, prefix):
        return self.folders.get(prefix.rstrip("/"), []) + ["cache"]

    def get_json_or_none(self, key):
        if key in self.objects:
            return self.objects[key]
        raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")


def _card(version, trained_at, challenger=None, champion=None):
    decision = {"promoted": True, "challenger": challenger, "champion_version": version - 1 if champion else None, "champion": champion, "required_margin": 0.005}
    return {"version": version, "algorithm": "xgboost", "trained_at": trained_at, "candidates_ranked_by": "log_loss", "promotion_decision": decision}


def test_training_results_count_promotions_in_the_range_and_models_that_kept_their_champion():
    bucket = _ModelBucket({
        ("nfl", "win-probability"): [_card(8, "2026-11-24T09:00:00+00:00", 0.61), _card(9, "2026-12-01T10:15:00+00:00", 0.6, 0.61)],
        ("nfl", "score-margin"): [_card(6, "2026-11-10T09:00:00+00:00", 9.9)],
        ("pga", "top-10"): [_card(3, "2026-12-01T12:00:00+00:00", 0.3, 0.31), _card(4, "2026-12-01T13:00:00+00:00", 0.29, 0.3)],
    })

    result = training_results.report(bucket, ["nfl", "pga"], date(2026, 12, 1), date(2026, 12, 1), running=["2026-12-01 09:00"])

    assert result["summary"] == {"models": 3, "models_promoted": 2, "promotions": 3}
    assert result["by_sport"] == {"nfl": {"models": 2, "promoted": 1, "kept_champion": 1}, "pga": {"models": 1, "promoted": 1, "kept_champion": 0}}
    win = next(r for r in result["promotions"] if r["model"] == "win-probability")
    assert (win["version"], win["new_score"], win["previous_score"], win["previous_version"], win["metric"]) == (9, 0.6, 0.61, 8, "log_loss")
    assert result["kept_champion"] == [{"sport": "nfl", "model": "score-margin", "version": 6, "last_promoted_utc": "2026-11-10"}]
    assert "still running" in result["still_running"]


def test_log_lines_are_redacted():
    line = "arn:aws:lambda:us-east-2:123456789012:function:x failed for 10.0.0.1 key AKIAABCDEFGHIJKLMNOP user a@b.com"
    assert ops_tools.redact(line) == "<arn> failed for <ip> key <key> user <email>"


class _Paginator:
    def __init__(self, pages):
        self.pages = pages

    def paginate(self, **kwargs):
        return iter(self.pages)


class _CloudWatch:
    def __init__(self, alarms, history):
        self.pages = {"describe_alarms": [{"MetricAlarms": alarms, "CompositeAlarms": []}], "describe_alarm_history": [{"AlarmHistoryItems": history}]}

    def get_paginator(self, name):
        return _Paginator(self.pages[name])


def test_alarms_show_whats_alarming_now_and_how_often_each_fired():
    at = datetime(2026, 12, 14, 3, 0, tzinfo=UTC)
    cloudwatch = _CloudWatch(
        [{"AlarmName": "sports-predictor-api-gateway-5xx", "StateValue": "ALARM", "StateUpdatedTimestamp": at, "StateReason": "Threshold crossed by 123456789012"},
         {"AlarmName": "sports-predictor-predict-duration-p99", "StateValue": "OK", "StateUpdatedTimestamp": at}],
        [{"AlarmName": "sports-predictor-api-gateway-5xx", "Timestamp": at, "HistorySummary": "Alarm updated from OK to ALARM"},
         {"AlarmName": "sports-predictor-api-gateway-5xx", "Timestamp": at, "HistorySummary": "Alarm updated from ALARM to OK"},
         {"AlarmName": "other-project-alarm", "Timestamp": at, "HistorySummary": "Alarm updated from OK to ALARM"}])

    result = ops_tools.alarms({"start_date": "2026-12-08", "end_date": "2026-12-14"}, cloudwatch, "sports-predictor")

    assert result["summary"]["in_alarm"] == 1
    assert result["in_alarm_now"][0]["alarm"] == "api-gateway-5xx"
    assert "<account>" in result["in_alarm_now"][0]["reason"]
    assert result["fired"] == [{"alarm": "api-gateway-5xx", "times_fired": 1, "last_fired_utc": "2026-12-14 03:00"}]


class _Logs:
    class exceptions:
        ResourceNotFoundException = KeyError

    def __init__(self):
        self.queries = []

    def get_paginator(self, name):
        groups = [{"logGroupName": "/aws/bedrock-agentcore/runtimes/sports_predictor_assistant_public-AbC-DEFAULT"},
                  {"logGroupName": "/aws/bedrock-agentcore/runtimes/sports_predictor_assistant_admin-XyZ-DEFAULT"}]
        return _Paginator([{"logGroups": groups}])

    def start_query(self, logGroupNames, startTime, endTime, queryString):
        self.queries.append((logGroupNames, queryString))
        return {"queryId": str(len(self.queries))}

    def get_query_results(self, queryId):
        if queryId == "1":
            return {"status": "Complete", "results": [[{"field": "agent", "value": "public"}, {"field": "turns", "value": "12"},
                                                       {"field": "avg_seconds", "value": "8.25"}]]}
        return {"status": "Complete", "results": []}


def test_assistant_performance_queries_one_agents_turn_log():
    logs = _Logs()
    result = ops_tools.assistant_performance({"agent": "public"}, logs, "/aws/bedrock-agentcore/runtimes/sports_predictor_assistant_")

    assert all(groups == ["/aws/bedrock-agentcore/runtimes/sports_predictor_assistant_public-AbC-DEFAULT"] for groups, _ in logs.queries)
    assert len(logs.queries) == len(ops_tools.QUERIES)
    assert result["by_outcome"] == [{"agent": "public", "turns": 12, "avg_seconds": 8.2}]
