from datetime import date

import pytest

from library.assistant import game_rows, prediction_rows, public_tools
from library.assistant.settings import ToolSettings

SETTINGS = ToolSettings(max_rows=25, max_result_chars=80_000, max_trend_points=400, hourly_trend_days=7, repeat_min_blocks=100, repeat_min_days=3)
SPORTS = ["nfl", "ncaambb", "pga"]


def _game(event_id, home_chance, kickoff, margin=None, conference="Big Ten", leaders=None):
    margin = (home_chance - 0.5) * 30 if margin is None else margin
    return {
        "event_id": event_id, "event_date": "2026-12-15", "kickoff_time": kickoff, "status": "scheduled",
        "participants": [{"role": "home", "abbreviation": f"H{event_id}", "name": f"Home {event_id}", "conference": conference},
                         {"role": "away", "abbreviation": f"A{event_id}", "name": f"Away {event_id}", "conference": conference}],
        "betting_favorite": "home", "betting_favorite_moneyline": -250,
        "prediction": {"predictions": {"win_probability": {"home_win_probability": home_chance}, "margin": margin,
                                       "home_score": 75.0, "away_score": 70.0},
                       "leaders": leaders or {}},
    }


def _final(event_id, home_chance, predicted_margin, home_score, away_score, passing=None):
    home_won = home_score > away_score
    event = _game(event_id, home_chance, "2026-12-14T01:00Z")
    event.pop("prediction")
    event.update(status="completed", prediction_comparison={
        "predicted_home_win_probability": home_chance, "predicted_home_won": home_chance >= 0.5, "actual_home_won": home_won,
        "correct": (home_chance >= 0.5) == home_won, "predicted_margin": predicted_margin, "actual_margin": home_score - away_score,
        "predicted_home_score": 70.0, "predicted_away_score": 76.0, "actual_home_score": home_score, "actual_away_score": away_score})
    if passing:
        event["leaders_comparison"] = {"home": {"passing": {"name": passing[0], "predicted": {"passing_yards": passing[1]}, "actual": {"passing_yards": passing[2]}}}}
    return event


def _reader(by_sport):
    calls = []

    def read(resource, path_params, query):
        calls.append((resource, query))
        sport = resource.split("/")[1]
        events = by_sport.get(sport, {}).get(query.get("status"), [])
        return 200, {"events": events}
    read.calls = calls
    return read


@pytest.fixture(autouse=True)
def _today(monkeypatch):
    monkeypatch.setattr(public_tools, "_today", lambda: date(2026, 12, 15))


def test_tip_off_times_are_us_eastern_across_daylight_saving():
    assert game_rows.tip_off_et("2026-12-16T00:00Z") == "7:00 PM"
    assert game_rows.tip_off_et("2026-07-01T23:30Z") == "7:30 PM"
    assert game_rows.tip_off_et("2026-12-15T17:05Z") == "12:05 PM"
    assert game_rows.tip_off_et(None) is None
    assert game_rows.tip_off_et("not a time") is None


def test_find_games_filters_on_the_picked_sides_chance_and_sorts_in_code():
    read = _reader({"ncaambb": {"scheduled": [_game("1", 0.767, "2026-12-16T00:00Z"), _game("2", 0.24, "2026-12-16T01:00Z"),
                                              _game("3", 0.60, "2026-12-16T02:00Z"), _game("4", 0.755, "2026-12-16T03:00Z")]}})

    result = public_tools.run("find_games", {"sport": "ncaambb", "date": "2026-12-15", "min_win_pct": 75, "max_win_pct": 80, "sort": "confidence"},
                              read, SPORTS, SETTINGS)

    assert [g["event_id"] for g in result["games"]] == ["1", "2", "4"]
    away_pick = result["games"][1]
    assert (away_pick["pick"], away_pick["pick_win_pct"], away_pick["predicted_line"]) == ("A2", 76, "A2 -7.8")
    assert away_pick["tip_off_et"] == "8:00 PM"
    assert away_pick["upset"] == "UPSET WATCH"
    assert result["summary"]["games"] == 3
    assert "kickoff_time" not in away_pick


def test_find_games_limit_keeps_the_summary_over_every_match():
    games = [_game(str(i), 0.5 + i / 100, f"2026-12-16T0{i}:00Z") for i in range(1, 9)]
    result = public_tools.run("find_games", {"sport": "nfl", "sort": "confidence", "limit": 3}, _reader({"nfl": {"scheduled": games}}), SPORTS, SETTINGS)

    assert [g["event_id"] for g in result["games"]] == ["8", "7", "6"]
    assert result["count"] == 8
    assert result["summary"]["games"] == 8
    assert "Showing 3 of 8" in result["truncated"]


def test_find_games_closest_games_reverse_the_confidence_sort():
    games = [_game("1", 0.9, "2026-12-16T00:00Z"), _game("2", 0.52, "2026-12-16T01:00Z"), _game("3", 0.45, "2026-12-16T02:00Z")]
    result = public_tools.run("find_games", {"sport": "nfl", "sort": "confidence", "order": "asc"}, _reader({"nfl": {"scheduled": games}}), SPORTS, SETTINGS)
    assert [g["event_id"] for g in result["games"]] == ["2", "3", "1"]


def test_find_games_reads_finished_games_before_today_and_scheduled_after():
    read = _reader({"nfl": {}})
    public_tools.run("find_games", {"sport": "nfl", "start_date": "2026-12-14", "end_date": "2026-12-16"}, read, SPORTS, SETTINGS)
    asked = sorted((q["status"], q["date"]) for _, q in read.calls)
    assert asked == [("completed", "2026-12-14"), ("completed", "2026-12-15"), ("scheduled", "2026-12-15"), ("scheduled", "2026-12-16")]


def test_find_games_refuses_long_ranges_and_field_sports():
    assert "at most 7 days" in public_tools.run("find_games", {"sport": "nfl", "start_date": "2026-12-01", "end_date": "2026-12-14"},
                                                _reader({}), SPORTS, SETTINGS)["error"]
    field = {"event_id": "9", "participants": [{"name": "Golfer"}]}
    assert "fields" in public_tools.run("find_games", {"sport": "pga"}, _reader({"pga": {"scheduled": [field]}}), SPORTS, SETTINGS)["error"]


def test_find_games_with_no_team_match_says_so_once():
    result = public_tools.run("find_games", {"sport": "nfl", "date": "2026-12-15", "team": "MINN"},
                              _reader({"nfl": {"scheduled": [_game("1", 0.6, "2026-12-16T00:00Z")]}}), SPORTS, SETTINGS)
    assert result["games"] == []
    assert "team 'MINN'" in result["note"]


def test_find_games_grades_finished_games():
    result = public_tools.run("find_games", {"sport": "nfl", "date": "2026-12-14", "result": "wrong"},
                              _reader({"nfl": {"completed": [_final("9", 0.3, -6.0, 80, 77), _final("8", 0.7, 5.0, 80, 70)]}}), SPORTS, SETTINGS)
    assert [g["event_id"] for g in result["games"]] == ["9"]
    assert result["games"][0]["final_score"] == "A9 77, H9 80"
    assert result["summary"] == {"games": 1, "graded": 1, "correct": 0, "accuracy_pct": 0.0, "upsets": 0, "upset_watch": 0}


def test_find_predictions_ranks_win_picks_across_every_sport_and_says_what_the_range_leaves_out():
    read = _reader({"nfl": {"scheduled": [_game("1", 0.77, "2026-12-16T01:15Z")]},
                    "ncaambb": {"scheduled": [_game("2", 0.79, "2026-12-16T00:00Z"), _game("3", 0.9, "2026-12-16T00:30Z")]},
                    "pga": {"scheduled": [{"event_id": "p", "participants": [{"name": "Golfer"}]}]}})

    result = public_tools.run("find_predictions", {"date": "2026-12-15", "min_confidence_pct": 75, "max_confidence_pct": 80}, read, SPORTS, SETTINGS)

    rows = result["predictions"]
    assert [(r["sport"], r["prediction"], r["confidence_pct"]) for r in rows] == [("ncaambb", "H2 to win", 79), ("nfl", "H1 to win", 77)]
    assert rows[0]["tier"] == "MED"
    assert rows[0]["tip_off_et"] == "7:00 PM"
    assert "Only win picks have a confidence" in result["filter_notes"][0]
    assert "pga" in result["not_included"]
    assert result["sports"] == ["ncaambb", "nfl"]


def test_find_predictions_filters_one_player_stat_by_its_miss():
    finals = [_final("1", 0.6, 3.0, 24, 20, ("QB One", 250.0, 210)), _final("2", 0.6, 3.0, 24, 20, ("QB Two", 240.0, 235)),
              _final("3", 0.6, 3.0, 24, 20, ("QB Three", 300.0, 245))]
    result = public_tools.run("find_predictions", {"sport": "nfl", "prediction": "passing_yards", "date": "2026-12-14", "min_error": 30, "max_error": 50},
                              _reader({"nfl": {"completed": finals}}), SPORTS, SETTINGS)
    assert [(r["player"], r["predicted"], r["actual"], r["error"]) for r in result["predictions"]] == [("QB One", 250.0, 210, 40.0)]
    assert result["sorted_by"] == "error"


def test_a_margin_on_the_wrong_side_misses_by_both_distances():
    rows = prediction_rows.event_rows("nfl", _final("9", 0.3, -6.0, 80, 77))
    margin = next(r for r in rows if r["type"] == "margin")
    assert (margin["prediction"], margin["actual"], round(margin["_error"], 1)) == ("A9 -6.0", "H9 -3", 9.0)


def test_an_unknown_stat_lists_the_types_there_are():
    leaders = {"home": {"scoring": [{"name": "P1", "points": 20.5}]}}
    result = public_tools.run("find_predictions", {"sport": "nba", "prediction": "passing_yards"},
                              _reader({"nba": {"scheduled": [_game("1", 0.6, "2026-12-16T00:00Z", leaders=leaders)]}}), SPORTS + ["nba"], SETTINGS)
    assert result["count"] == 0
    assert result["prediction_types"] == ["margin", "points", "total", "win"]


def test_season_questions_read_the_graded_file_with_no_range_limit():
    graded = {"nfl": {"predictions": [
        {"event_id": "1", "date": "2026-10-05", "matchup": "CAR at TB", "type": "passing_yards", "player": "Baker Mayfield", "team": "TB",
         "predicted": 250.0, "actual": 210, "error": 40.0},
        {"event_id": "2", "date": "2026-11-09", "matchup": "DET at MIN", "type": "win", "pick": "DET", "confidence_pct": 78, "correct": True, "winner": "DET"},
    ]}}
    read = _reader({})

    by_error = public_tools.run("find_predictions", {"sport": "nfl", "prediction": "passing_yards", "when": "season", "min_error": 30},
                                read, SPORTS, SETTINGS, graded=graded.get)
    by_range = public_tools.run("find_predictions", {"start_date": "2026-09-01", "end_date": "2026-11-30", "min_confidence_pct": 75},
                                read, SPORTS, SETTINGS, graded=graded.get)

    assert read.calls == []
    assert by_error["predictions"][0]["player"] == "Baker Mayfield"
    assert by_error["predictions"][0]["error"] == 40.0
    assert [(r["prediction"], r["correct"]) for r in by_range["predictions"]] == [("DET to win", True)]
    assert by_range["unavailable"] == ["ncaambb", "pga"]
