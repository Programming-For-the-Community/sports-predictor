from datetime import date
from unittest.mock import patch

from test_head_to_head import _event, _row, _rows

from library.performance import runner


class _Storage:
    def __init__(self, events, stat_lines=None, upcoming=None):
        self.events = events
        self.stat_lines = stat_lines or {}
        self.upcoming = upcoming or []
        self.requested = None
        self.upcoming_requested = None

    def get_all_events(self, sport, status, since_date=None, scan_index_forward=False, limit=None):
        if status == "scheduled":
            self.upcoming_requested = (sport, since_date, scan_index_forward, limit)
            return self.upcoming[:limit]
        self.requested = (sport, status, since_date)
        return self.events

    def get_player_game_stats_for_event(self, event_key):
        return self.stat_lines.get(event_key, [])

    def get_entities(self, sport, refs):
        return {
            ref: {"name": f"Name {ref[0]}", "metadata": {"abbreviation": ref[0].upper(), "color": "#123456"}}
            for ref in refs
        }


class _Table:
    def __init__(self, rows_by_event):
        self.rows_by_event = rows_by_event

    def query(self, condition, **kwargs):
        event_key = condition.get_expression()["values"][1]
        return list(self.rows_by_event.get(event_key, []))


class _S3:
    def __init__(self):
        self.written = {}

    def put_json(self, key, payload):
        self.written[key] = payload


CARDS = [{"model_name": "win-probability", "version": 9, "accuracy": 0.66}, {"model_name": "player-prop-passing-yards", "version": 4, "mae": 50.0}]


def _run(storage, table, s3=None):
    s3 = s3 or _S3()
    with patch.object(runner, "list_models", return_value={"models": CARDS}):
        return runner.run_sport("nfl", storage, table, s3, date(2026, 9, 30)), s3


def _season_event(event_id, season, **kwargs):
    return {**_event(event_id, *kwargs.pop("scores", (27, 20)), **kwargs), "season": season}


def test_grades_only_the_current_season_and_stores_the_scorecard_under_the_sports_key():
    old = _season_event("0", 2025)
    current = _season_event("1", 2026)
    table = _Table({old["event_key"]: _rows(), current["event_key"]: _rows()})

    document, s3 = _run(_Storage([old, current]), table)

    assert document["season"] == 2026
    assert s3.written["model-performance/nfl/latest.json"] is document
    win = next(m for m in document["models"] if m["model_name"] == "win-probability")
    assert win["season"]["n"] == 1


def test_looks_back_far_enough_to_reach_the_start_of_the_season():
    storage = _Storage([])

    _run(storage, _Table({}))

    sport, status, since = storage.requested
    assert (sport, status) == ("nfl", "completed")
    assert since < "2025-09-01"


def test_stat_lines_are_fetched_only_for_events_with_player_prop_predictions():
    with_props = _season_event("1", 2026)
    without = _season_event("2", 2026)
    rows = _rows() + [_row("MODEL#player-prop-passing-yards#v4#PLAYER#p1", {"value": 250.0})]
    storage = _Storage([with_props, without], {with_props["event_key"]: [{"entity_id": "p1", "stat_line": {"passing_yards": 300}}]})
    fetched = []
    original = storage.get_player_game_stats_for_event
    storage.get_player_game_stats_for_event = lambda key: fetched.append(key) or original(key)

    document, _ = _run(storage, _Table({with_props["event_key"]: rows, without["event_key"]: _rows()}))

    assert fetched == [with_props["event_key"]]
    props = next(m for m in document["models"] if m["model_name"] == "player-prop-passing-yards")
    assert props["season"] == {"value": 50.0, "n": 1}


def test_coverage_counts_completed_events_that_were_never_predicted():
    predicted = _season_event("1", 2026)
    unpredicted = _season_event("2", 2026)

    document, _ = _run(_Storage([predicted, unpredicted]), _Table({predicted["event_key"]: _rows()}))

    assert document["coverage"] == {"completed_events": 2, "with_prediction": 1, "unpredicted": 1}


def test_the_week_of_the_next_unfinished_game_is_left_out_of_last_week():
    finished_week = _season_event("1", 2026, week=3, event_date="2026-09-20")
    open_week = _season_event("2", 2026, week=4, event_date="2026-09-25")
    upcoming = _season_event("3", 2026, week=4, event_date="2026-09-30")
    table = _Table({finished_week["event_key"]: _rows(), open_week["event_key"]: _rows()})
    storage = _Storage([finished_week, open_week], upcoming=[upcoming])

    document, _ = _run(storage, table)

    win = next(m for m in document["models"] if m["model_name"] == "win-probability")
    assert win["last_period"]["label"] == "Wk 3"
    assert win["season"]["n"] == 2
    assert storage.upcoming_requested == ("nfl", "2026-09-30", True, 1)


def test_with_nothing_left_to_play_the_latest_week_is_last_week():
    event = _season_event("1", 2026, week=4)

    document, _ = _run(_Storage([event]), _Table({event["event_key"]: _rows()}))

    win = next(m for m in document["models"] if m["model_name"] == "win-probability")
    assert win["last_period"]["label"] == "Wk 4"


def test_ranked_teams_and_players_carry_their_names():
    event = _season_event("1", 2026)
    rows = _rows() + [_row("MODEL#player-prop-passing-yards#v4#PLAYER#p1", {"value": 250.0})]
    storage = _Storage([event], {event["event_key"]: [{"entity_id": "p1", "stat_line": {"passing_yards": 300}}]})

    document, _ = _run(storage, _Table({event["event_key"]: rows}))

    win = next(m for m in document["models"] if m["model_name"] == "win-probability")
    assert {e["entity_id"]: e["name"] for e in win["best"]["entities"]} == {"h": "Name h", "a": "Name a"}
    props = next(m for m in document["models"] if m["model_name"] == "player-prop-passing-yards")
    assert props["best"]["entities"][0] == {"entity_id": "p1", "value": 50.0, "n": 1, "name": "Name p1", "abbreviation": "P1", "color": "#123456"}


def _prop_rows(player):
    return _rows() + [_row(f"MODEL#player-prop-passing-yards#v4#PLAYER#{player}", {"value": 250.0})]


def test_only_players_from_this_season_are_ranked():
    last_season = _season_event("0", 2025)
    this_season = _season_event("1", 2026)
    stats = {
        last_season["event_key"]: [{"entity_id": "graduated", "stat_line": {"passing_yards": 250}}],
        this_season["event_key"]: [{"entity_id": "current", "stat_line": {"passing_yards": 300}}],
    }
    table = _Table({last_season["event_key"]: _prop_rows("graduated"), this_season["event_key"]: _prop_rows("current")})

    document, _ = _run(_Storage([last_season, this_season], stats), table)

    record = next(m for m in document["models"] if m["model_name"] == "player-prop-passing-yards")
    assert [e["entity_id"] for e in record["best"]["entities"]] == ["current"]


def test_a_sport_with_no_completed_events_writes_an_empty_scorecard():
    document, s3 = _run(_Storage([]), _Table({}))

    assert document["season"] is None
    assert document["coverage"]["completed_events"] == 0
    assert "model-performance/nfl/latest.json" in s3.written


class TestFieldSport:
    def _golfer_event(self, event_id, season=2026):
        return {
            "event_key": f"SPORT#PGA#EVENT#{event_id}", "event_id": event_id, "event_date": "2026-09-17", "event_type": "field",
            "season": season, "tournament_name": "Biltmore Championship Asheville",
            "participants": [{"entity_id": "1", "result": {"finish_position": 3, "status": "finished", "score_to_par": -10, "rounds": []}}],
        }

    def test_grades_pga_from_the_raw_rows_and_writes_a_per_event_scorecard(self):
        event = self._golfer_event("9")
        table = _Table({event["event_key"]: [_row("MODEL#top-10-probability#v5#GOLFER#1", {"value": 0.7})]})
        cards = [{"model_name": "top-10-probability", "version": 5, "accuracy": 0.9}]
        s3 = _S3()

        with patch.object(runner, "list_models", return_value={"models": cards}):
            document = runner.run_sport("pga", _Storage([event]), table, s3, date(2026, 9, 30))

        assert document["period_kind"] == "event"
        record = document["models"][0]
        assert record["model_name"] == "top-10-probability"
        assert record["season"] == {"value": 1.0, "n": 1}
        assert s3.written["model-performance/pga/latest.json"] is document
        assert document["coverage"] == {"completed_events": 1, "with_prediction": 1, "unpredicted": 0}


class TestSeasonScope:
    def test_every_sport_is_graded_on_the_whole_season_without_a_window(self):
        for sport, today in (("ncaambb", date(2026, 3, 10)), ("nfl", date(2026, 9, 30))):
            storage = _Storage([])

            with patch.object(runner, "list_models", return_value={"models": []}):
                document = runner.run_sport(sport, storage, _Table({}), _S3(), today)

            assert storage.requested[2] < f"{today.year - 1}-{today.month:02d}-{today.day:02d}"
            assert "window_days" not in document


def test_the_seasons_graded_predictions_are_stored_one_by_one_with_names():
    event = _season_event("1", 2026, scores=(20, 27))
    event["event_id"] = "401"
    rows = _rows(win_probability=0.7, margin=5.0, home=24.0, away=19.0) + [_row("MODEL#player-prop-passing-yards#v4#PLAYER#p1", {"value": 250.0})]
    storage = _Storage([event], {event["event_key"]: [{"entity_id": "p1", "team_id": "h", "stat_line": {"passing_yards": 210}}]})

    _, s3 = _run(storage, _Table({event["event_key"]: rows}))

    graded = s3.written["model-performance/nfl/graded.json"]
    assert graded["season"] == 2026
    by_type = {row["type"]: row for row in graded["predictions"]}
    assert by_type["win"] == {"event_id": "401", "date": "2026-09-27", "matchup": "A at H", "type": "win", "pick": "H",
                              "confidence_pct": 70, "correct": False, "winner": "A"}
    # Picked home by 5, away won by 7: 12 apart.
    assert (by_type["margin"]["prediction"], by_type["margin"]["actual"], by_type["margin"]["error"]) == ("H -5.0", "A -7", 12.0)
    assert (by_type["total"]["predicted"], by_type["total"]["actual"], by_type["total"]["error"]) == (43.0, 47, 4.0)
    assert by_type["passing_yards"] == {"event_id": "401", "date": "2026-09-27", "matchup": "A at H", "type": "passing_yards",
                                        "player": "Name p1", "team": "H", "predicted": 250.0, "actual": 210, "error": 40.0}
