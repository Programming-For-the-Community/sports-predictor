from library.features import coach_history
from library.features.coach_history import (
    COACH_COLUMNS,
    coach_columns_by_event,
    event_coach_id,
    fill_rows,
    live_coach_columns,
)


def _event(key, date, home, away, home_score, away_score, home_coach, away_coach, season=2025):
    return {
        "event_key": key,
        "event_date": date,
        "season": season,
        "home_coach_id": home_coach,
        "away_coach_id": away_coach,
        "participants": [
            {"entity_id": home, "role": "home", "result": {"score": home_score}},
            {"entity_id": away, "role": "away", "result": {"score": away_score}},
        ],
    }


# Coach A leads team 1, coach B team 2, coach C team 3.
HISTORY = [
    _event("e1", "2025-01-01", "1", "2", 20, 10, "A", "B"),  # A beats B
    _event("e2", "2025-01-08", "2", "1", 30, 10, "B", "A"),  # B beats A
    _event("e3", "2025-01-15", "1", "3", 14, 14, "A", "C"),  # A ties C
    _event("e4", "2025-01-22", "1", "2", 21, 7, "A", "B"),   # A beats B
]


def test_first_game_has_known_coaches_with_no_record():
    rows = coach_columns_by_event(HISTORY, event_coach_id)
    first = rows["e1"]
    assert first["home_coach_career_games"] == 0
    assert first["home_coach_career_win_pct"] is None
    assert first["coach_head_to_head_games"] == 0


def test_rows_use_only_games_before_the_event():
    row = coach_columns_by_event(HISTORY, event_coach_id)["e4"]
    # A: W, L, T before e4 -> 1.5 / 3
    assert row["home_coach_career_games"] == 3
    assert row["home_coach_career_win_pct"] == 0.5
    assert row["home_coach_season_win_pct"] == 0.5
    assert row["home_coach_team_games"] == 3
    # A vs team 2 with team 1: W, L
    assert row["home_coach_vs_opponent_games"] == 2
    assert row["home_coach_vs_opponent_win_pct"] == 0.5
    # B: L, W before e4
    assert row["away_coach_career_win_pct"] == 0.5
    # A (home, team 1) vs B (team 2): one win as home team 1 vs 2, one loss as away team 1 at 2
    assert row["coach_head_to_head_games"] == 2
    assert row["coach_head_to_head_win_pct"] == 0.5
    assert row["coach_career_head_to_head_games"] == 2


def test_current_team_records_reset_when_coach_changes_team():
    moved = HISTORY + [_event("e5", "2025-02-01", "3", "2", 10, 0, "A", "B")]
    row = coach_columns_by_event(moved, event_coach_id)["e5"]
    assert row["home_coach_career_games"] == 4
    assert row["home_coach_team_games"] == 0
    assert row["home_coach_team_win_pct"] is None
    # A never coached team 3 against team 2, but has career games vs team 2
    assert row["home_coach_vs_opponent_games"] == 0
    assert row["home_coach_career_vs_opponent_games"] == 3
    # A vs B with these exact teams: none; career: three
    assert row["coach_head_to_head_games"] == 0
    assert row["coach_career_head_to_head_games"] == 3
    assert row["coach_career_head_to_head_win_pct"] == 2 / 3


def test_season_record_restarts_each_season():
    next_season = HISTORY + [_event("e5", "2025-09-01", "1", "2", 0, 0, "A", "B", season=2026)]
    row = coach_columns_by_event(next_season, event_coach_id)["e5"]
    assert row["home_coach_season_games"] == 0
    assert row["home_coach_career_games"] == 4


def test_unknown_coach_leaves_that_side_empty():
    events = HISTORY + [_event("e5", "2025-02-01", "1", "2", 0, 0, "A", None)]
    row = coach_columns_by_event(events, event_coach_id)["e5"]
    assert row["home_coach_career_games"] == 4
    assert all(row[c] is None for c in COACH_COLUMNS if c.startswith("away_") or c.startswith("coach_"))


def test_unscored_events_are_not_counted():
    events = HISTORY[:1] + [_event("x", "2025-01-02", "1", "2", None, None, "A", "B")] + HISTORY[1:2]
    row = coach_columns_by_event(events, event_coach_id)["e2"]
    assert row["away_coach_career_games"] == 1


def test_live_columns_match_training_for_the_same_event():
    upcoming = _event("e5", "2025-02-01", "1", "2", None, None, "A", "B")
    training = coach_columns_by_event(HISTORY + [upcoming], event_coach_id)["e5"]
    assert live_coach_columns(HISTORY, upcoming, event_coach_id) == training


def test_live_columns_ignore_games_on_or_after_the_event_date():
    upcoming = _event("e3", "2025-01-15", "1", "3", None, None, "A", "C")
    row = live_coach_columns(HISTORY, upcoming, event_coach_id)
    assert row["home_coach_career_games"] == 2


def test_fill_rows_sets_columns_by_event_key():
    rows = [{"event_key": "e4", **coach_history.empty_columns()}, {"event_key": "missing"}]
    fill_rows(rows, coach_columns_by_event(HISTORY, event_coach_id))
    assert rows[0]["home_coach_career_games"] == 3
    assert rows[1] == {"event_key": "missing"}


def test_event_coach_id_stringifies_and_handles_missing():
    assert event_coach_id({"home_coach_id": 17553}, "home", "1") == "17553"
    assert event_coach_id({}, "away", "1") is None


def test_live_columns_reuse_the_ledger_within_a_batch(monkeypatch):
    calls = []
    original = coach_history._fold
    monkeypatch.setattr(coach_history, "_fold", lambda *args: calls.append(1) or original(*args))
    events = list(HISTORY)
    first = _event("e5", "2025-02-01", "1", "2", None, None, "A", "B")
    second = _event("e6", "2025-02-01", "3", "2", None, None, "C", "B")
    live_coach_columns(events, first, event_coach_id)
    live_coach_columns(events, second, event_coach_id)
    assert len(calls) == len(HISTORY)
