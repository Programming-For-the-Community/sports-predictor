"""
Unit tests for the PGA feature-engineering entrypoint's orchestration
logic -- the chronological golfer-history walk and Parquet assembly, plus
the round-level/cut-line dataset builders. The actual feature math is
tested in tests/library/features/test_pga.py; the season-stats raw-
snapshot loader/resolver itself is tested in tests/library/storage/
test_pga_season_stats.py (extracted there 2026-08-27, see library/
storage/pga_season_stats.py) -- TestBuildGolferDatasetSeasonStats below
only covers build_golfer_dataset's own wiring to it. FeatureStorage/
S3Manager are mocked here so these tests only cover build_dataset.py's
own wiring.
"""
import io
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

import build_dataset


def _event(event_key, event_date, participants, course_id=None, cut_score=None, cut_count=None, rounds_by_participant=None, event_type="field"):
    for participant in participants:
        rounds = (rounds_by_participant or {}).get(participant["entity_id"], [])
        participant["result"]["rounds"] = rounds
    return {
        "event_key": event_key, "event_date": event_date, "event_type": event_type, "purse": 10000000, "is_major": False,
        "course_id": course_id, "cut_score": cut_score, "cut_count": cut_count, "participants": participants,
    }


def _participant(entity_id, finish_position=None, score_to_par=None, earnings=0.0, status=None):
    """status defaults to "finished" for a golfer with a finish position."""
    return {
        "entity_id": entity_id,
        "result": {
            "finish_position": finish_position, "score_to_par": score_to_par, "earnings": earnings, "rounds": [],
            "status": status or ("finished" if finish_position is not None else None),
        },
    }


def _round(round_number, score_to_par=None):
    return {"round": round_number, "score_to_par": score_to_par, "total_strokes": None}


class TestWriteParquet:
    def test_empty_rows_returns_empty_bytes(self):
        assert build_dataset._write_parquet([]) == b""

    def test_writes_a_readable_parquet_frame(self):
        rows = [{"a": 1, "b": 2}, {"a": 3, "b": 4}]

        df = pd.read_parquet(io.BytesIO(build_dataset._write_parquet(rows)))

        assert list(df.columns) == ["a", "b"]
        assert df.iloc[1]["a"] == 3


class TestBuildGolferDataset:
    def _storage(self, events):
        storage = MagicMock()
        storage.get_all_events.return_value = events
        return storage

    def test_builds_one_row_per_participant_per_event(self):
        events = [_event("E1", "2026-06-01", [_participant("1", finish_position=1), _participant("2", finish_position=2)])]
        storage = self._storage(events)

        rows = build_dataset.build_golfer_dataset(storage, window=5)

        assert {(r["event_key"], r["entity_id"]) for r in rows} == {("E1", "1"), ("E1", "2")}
        storage.get_all_events.assert_called_once_with(build_dataset.SPORT, since_date=None)

    def test_passes_since_date_through(self):
        events = [_event("E1", "2026-06-01", [_participant("1", finish_position=1)])]
        storage = self._storage(events)

        build_dataset.build_golfer_dataset(storage, window=5, since_date="2017-01-01")

        storage.get_all_events.assert_called_once_with(build_dataset.SPORT, since_date="2017-01-01")

    def test_second_event_sees_only_the_first_events_result_as_history(self):
        events = [
            _event("E1", "2026-06-01", [_participant("1", finish_position=1, score_to_par=-15, earnings=1000000)]),
            _event("E2", "2026-06-08", [_participant("1", finish_position=5)]),
        ]
        storage = self._storage(events)

        rows = build_dataset.build_golfer_dataset(storage, window=5)

        e1_row = next(r for r in rows if r["event_key"] == "E1")
        e2_row = next(r for r in rows if r["event_key"] == "E2")
        assert e1_row["events_played"] == 0  # no prior tournaments yet
        assert e2_row["events_played"] == 1
        assert e2_row["avg_finish_position"] == 1

    def test_a_golfers_own_result_this_event_does_not_leak_into_their_own_row(self):
        # Two golfers in the SAME event -- neither should see the other's
        # (or their own) same-event result as "history".
        events = [_event("E1", "2026-06-01", [_participant("1", finish_position=1), _participant("2", finish_position=50)])]
        storage = self._storage(events)

        rows = build_dataset.build_golfer_dataset(storage, window=5)

        for row in rows:
            assert row["events_played"] == 0

    def test_history_stays_capped_at_window_across_many_events(self):
        events = [
            _event(f"E{i}", f"2026-0{i}-01", [_participant("1", finish_position=i)])
            for i in range(1, 8)
        ]
        storage = self._storage(events)

        rows = build_dataset.build_golfer_dataset(storage, window=3)

        last_row = next(r for r in rows if r["event_key"] == "E7")
        assert last_row["events_played"] == 3

    def test_course_scoring_comes_only_from_earlier_events_at_the_same_course(self):
        def played(event_key, event_date, course_id, round_one):
            return _event(
                event_key, event_date, [_participant("1", finish_position=1, score_to_par=round_one)], course_id=course_id,
                rounds_by_participant={"1": [_round(1, round_one)]},
            )
        events = [played("E1", "2025-06-01", "C1", -4), played("E2", "2025-07-01", "C2", 3), played("E3", "2026-06-01", "C1", -1)]

        rows = build_dataset.build_golfer_dataset(self._storage(events), window=5)
        pre_tournament = {r["event_key"]: r for r in rows if r["rounds_completed_this_week"] == 0}

        assert pre_tournament["E1"]["course_field_avg_score_to_par_per_round"] is None
        assert pre_tournament["E3"]["course_field_avg_score_to_par_per_round"] == -4
        assert pre_tournament["E3"]["course_field_expected_remaining_score_to_par"] == -16

    def test_a_cut_golfer_has_no_remaining_score_label(self):
        events = [_event(
            "E1", "2026-06-01", [_participant("1", score_to_par=4, status="cut")],
            rounds_by_participant={"1": [_round(1, 3), _round(2, 1)]},
        )]

        rows = build_dataset.build_golfer_dataset(self._storage(events), window=5)

        assert [r["label_remaining_score_to_par"] for r in rows] == [None, None, None]

    def test_field_size_reflects_this_events_own_participant_count(self):
        participants = [_participant(str(i)) for i in range(1, 6)]
        events = [_event("E1", "2026-06-01", participants)]
        storage = self._storage(events)

        rows = build_dataset.build_golfer_dataset(storage, window=5)

        assert all(row["field_size"] == 5 for row in rows)

    def test_a_golfer_with_no_rounds_data_produces_only_the_pre_tournament_row(self):
        events = [_event("E1", "2026-06-01", [_participant("1", finish_position=3, score_to_par=-8)])]
        storage = self._storage(events)

        rows = build_dataset.build_golfer_dataset(storage, window=5)

        assert len(rows) == 1
        assert rows[0]["rounds_completed_this_week"] == 0
        assert rows[0]["score_to_par_this_week_so_far"] is None
        assert rows[0]["label_remaining_score_to_par"] == -8  # pre-tournament -- remaining is the full week

    def test_emits_one_snapshot_row_per_round_boundary_with_a_shrinking_remaining_label(self):
        events = [_event(
            "E1", "2026-06-01", [_participant("1", finish_position=3, score_to_par=-6)],
            rounds_by_participant={"1": [_round(1, -3), _round(2, 1), _round(3, -2), _round(4, -2)]},
        )]
        storage = self._storage(events)

        rows = build_dataset.build_golfer_dataset(storage, window=5)

        assert len(rows) == 5  # 0 rounds through all 4 rounds played
        by_rounds_completed = {r["rounds_completed_this_week"]: r for r in rows}
        assert set(by_rounds_completed) == {0, 1, 2, 3, 4}
        assert by_rounds_completed[0]["score_to_par_this_week_so_far"] is None
        assert by_rounds_completed[1]["score_to_par_this_week_so_far"] == -3
        assert by_rounds_completed[2]["score_to_par_this_week_so_far"] == -2  # -3 + 1
        assert by_rounds_completed[4]["score_to_par_this_week_so_far"] == -6  # the full week
        # Each snapshot's own label is what's still LEFT to shoot toward
        # the same real final outcome (-6), not the final outcome itself
        # repeated -- shrinks toward 0 as more of the week is already known.
        assert by_rounds_completed[0]["label_remaining_score_to_par"] == -6  # nothing shot yet
        assert by_rounds_completed[1]["label_remaining_score_to_par"] == -3  # -6 - (-3)
        assert by_rounds_completed[2]["label_remaining_score_to_par"] == -4  # -6 - (-2)
        assert by_rounds_completed[4]["label_remaining_score_to_par"] == 0  # nothing left, week is over

    def test_a_cut_golfers_snapshots_stop_at_their_own_2_rounds_played(self):
        events = [_event(
            "E1", "2026-06-01", [_participant("1", finish_position=None, score_to_par=4)],
            rounds_by_participant={"1": [_round(1, 4), _round(2, 0)]},
        )]
        storage = self._storage(events)

        rows = build_dataset.build_golfer_dataset(storage, window=5)

        assert {r["rounds_completed_this_week"] for r in rows} == {0, 1, 2}

    def test_a_snapshot_rounds_history_does_not_leak_into_a_later_tournaments_rolling_average(self):
        # rounds_so_far is THIS tournament's own in-progress state, not
        # part of the rolling golfer/course history fed to future events.
        events = [
            _event(
                "E1", "2026-06-01", [_participant("1", finish_position=1, score_to_par=-10)],
                rounds_by_participant={"1": [_round(1, -5), _round(2, -5)]},
            ),
            _event("E2", "2026-06-08", [_participant("1", finish_position=5)]),
        ]
        storage = self._storage(events)

        rows = build_dataset.build_golfer_dataset(storage, window=5)

        e2_row = next(r for r in rows if r["event_key"] == "E2")
        assert e2_row["events_played"] == 1
        assert e2_row["avg_score_to_par"] == -10  # E1's real FINAL score, not a mid-week snapshot value


class TestCourseFitHistory:
    def _storage(self, events):
        storage = MagicMock()
        storage.get_all_events.return_value = events
        return storage

    def test_second_appearance_at_the_same_course_sees_course_specific_history(self):
        events = [
            _event("E1", "2025-08-01", [_participant("1", finish_position=1, score_to_par=-15, earnings=1000000)], course_id="65"),
            _event("E2", "2026-08-01", [_participant("1", finish_position=5)], course_id="65"),
        ]
        storage = self._storage(events)

        rows = build_dataset.build_golfer_dataset(storage, window=5)

        e2_row = next(r for r in rows if r["event_key"] == "E2")
        assert e2_row["course_events_played"] == 1
        assert e2_row["course_avg_finish_position"] == 1

    def test_a_different_course_does_not_contribute_to_course_specific_history(self):
        events = [
            _event("E1", "2025-08-01", [_participant("1", finish_position=1)], course_id="65"),
            _event("E2", "2026-08-01", [_participant("1", finish_position=5)], course_id="99"),
        ]
        storage = self._storage(events)

        rows = build_dataset.build_golfer_dataset(storage, window=5)

        e2_row = next(r for r in rows if r["event_key"] == "E2")
        assert e2_row["course_events_played"] == 0  # different course -- E1 doesn't count
        # ... but the golfer's own OVERALL history still saw it.
        assert e2_row["events_played"] == 1

    def test_missing_course_id_gets_no_course_history_but_still_gets_overall_history(self):
        events = [
            _event("E1", "2025-08-01", [_participant("1", finish_position=1)], course_id=None),
            _event("E2", "2026-08-01", [_participant("1", finish_position=5)], course_id=None),
        ]
        storage = self._storage(events)

        rows = build_dataset.build_golfer_dataset(storage, window=5)

        e2_row = next(r for r in rows if r["event_key"] == "E2")
        assert e2_row["course_events_played"] == 0
        assert e2_row["events_played"] == 1

    def test_course_history_stays_capped_at_course_window_across_many_appearances(self):
        events = [
            _event(f"E{i}", f"202{i}-08-01", [_participant("1", finish_position=i)], course_id="65")
            for i in range(1, 8)
        ]
        storage = self._storage(events)

        rows = build_dataset.build_golfer_dataset(storage, window=10, course_window=3)

        last_row = next(r for r in rows if r["event_key"] == "E7")
        assert last_row["course_events_played"] == 3


class TestBuildGolferDatasetSeasonStats:
    def _storage(self, events):
        storage = MagicMock()
        storage.get_all_events.return_value = events
        return storage

    def test_season_stats_are_resolved_per_participant_per_event(self):
        events = [_event("E1", "2026-08-15", [_participant("1")])]
        storage = self._storage(events)
        snapshots = [{"as_of_date": "2026-08-01", "value_by_category_and_athlete": {"yardsPerDrive": {"1": 315.5}}}]

        rows = build_dataset.build_golfer_dataset(storage, window=5, season_stat_snapshots=snapshots)

        assert rows[0]["season_driving_distance"] == 315.5

    def test_no_snapshots_still_produces_season_columns_as_none(self):
        events = [_event("E1", "2026-08-15", [_participant("1")])]
        storage = self._storage(events)

        rows = build_dataset.build_golfer_dataset(storage, window=5)

        assert rows[0]["season_driving_distance"] is None


class TestBuildRoundDataset:
    def _storage(self, events):
        storage = MagicMock()
        storage.get_all_events.return_value = events
        return storage

    def test_each_round_carries_its_own_round_numbers_course_scoring(self):
        events = [
            _event("E1", "2025-06-01", [_participant("1")], course_id="C1",
                   rounds_by_participant={"1": [_round(1, -4), _round(2, 2)]}),
            _event("E2", "2026-06-01", [_participant("1")], course_id="C1",
                   rounds_by_participant={"1": [_round(1, 0), _round(2, 0), _round(3, 0)]}),
        ]

        rows = build_dataset.build_round_dataset(self._storage(events), window=5)
        e2 = {r["round_number"]: r for r in rows if r["event_key"] == "E2"}

        assert [e2[n]["course_field_avg_round_score_to_par"] for n in (1, 2, 3)] == [-4, 2, None]

    def test_each_played_round_gets_a_row_from_before_the_event_and_after_each_earlier_round(self):
        events = [_event("E1", "2026-06-01", [_participant("1")], rounds_by_participant={
            "1": [_round(1, -2), _round(2, 0), _round(3, -1), _round(4, -1)],
        })]
        storage = self._storage(events)

        rows = build_dataset.build_round_dataset(storage, window=5)

        assert [(r["round_number"], r["rounds_completed_this_week"]) for r in rows] == [
            (1, 0), (2, 0), (2, 1), (3, 0), (3, 1), (3, 2), (4, 0), (4, 1), (4, 2), (4, 3),
        ]
        assert {r["label_round_score_to_par"] for r in rows if r["round_number"] == 4} == {-1}
        assert [r["score_to_par_this_week_so_far"] for r in rows if r["round_number"] == 4] == [None, -2, -2, -3]

    def test_a_cut_golfer_only_produces_rounds_1_and_2(self):
        events = [_event("E1", "2026-06-01", [_participant("1")], rounds_by_participant={
            "1": [_round(1, 4), _round(2, 2)],
        })]
        storage = self._storage(events)

        rows = build_dataset.build_round_dataset(storage, window=5)

        assert {r["round_number"] for r in rows} == {1, 2}

    def test_skill_and_field_strength_come_only_from_earlier_events(self):
        events = [
            _event("E1", "2026-06-01", [_participant("1"), _participant("2")],
                   rounds_by_participant={"1": [_round(1, -3)], "2": [_round(1, 3)]}),
            _event("E2", "2026-06-08", [_participant("1"), _participant("2")],
                   rounds_by_participant={"1": [_round(1, 0)], "2": [_round(1, 0)]}),
        ]

        rows = build_dataset.build_round_dataset(self._storage(events), window=5)
        e1 = {r["entity_id"]: r for r in rows if r["event_key"] == "E1"}
        e2 = {r["entity_id"]: r for r in rows if r["event_key"] == "E2"}

        assert e1["1"]["skill_strokes_vs_avg_field"] is None
        assert e1["1"]["skill_rounds_played"] == 0
        assert e2["1"]["skill_strokes_vs_avg_field"] < 0 < e2["2"]["skill_strokes_vs_avg_field"]
        assert e2["1"]["skill_rounds_played"] == 1
        assert e2["1"]["field_avg_skill"] == pytest.approx(0.0)
        assert e2["1"]["skill_vs_field"] == pytest.approx(e2["1"]["skill_strokes_vs_avg_field"])

    def test_later_rounds_see_how_the_golfer_and_field_played_earlier_rounds(self):
        events = [_event("E1", "2026-06-01", [_participant("1"), _participant("2")], rounds_by_participant={
            "1": [_round(1, -4), _round(2, -2)], "2": [_round(1, 0), _round(2, 2)],
        })]

        rows = build_dataset.build_round_dataset(self._storage(events), window=5)
        after_round_1 = next(
            r for r in rows if r["entity_id"] == "1" and r["round_number"] == 2 and r["rounds_completed_this_week"] == 1
        )

        assert after_round_1["strokes_vs_field_this_week"] == -2
        assert after_round_1["last_round_vs_field"] == -2
        assert after_round_1["field_avg_score_to_par_this_week"] == -2
        assert after_round_1["strokes_behind_leader"] == 0

    def test_round_rows_carry_the_golfers_own_course_history(self):
        events = [
            _event("E1", "2025-06-01", [_participant("1"), _participant("2")], course_id="C1",
                   rounds_by_participant={"1": [_round(1, -4)], "2": [_round(1, 0)]}),
            _event("E2", "2026-06-01", [_participant("1")], course_id="C1",
                   rounds_by_participant={"1": [_round(1, 0)]}),
        ]

        rows = build_dataset.build_round_dataset(self._storage(events), window=5)
        e2 = next(r for r in rows if r["event_key"] == "E2")

        assert e2["course_avg_strokes_vs_field"] == -2
        assert e2["course_events_played"] == 1

    def test_same_round_history_is_scoped_by_round_number_across_tournaments(self):
        events = [
            _event("E1", "2026-06-01", [_participant("1")], rounds_by_participant={"1": [_round(1, -5), _round(2, 1)]}),
            _event("E2", "2026-06-08", [_participant("1")], rounds_by_participant={"1": [_round(1, -3), _round(2, -1)]}),
        ]
        storage = self._storage(events)

        rows = build_dataset.build_round_dataset(storage, window=5)

        e2_round1 = next(r for r in rows if r["event_key"] == "E2" and r["round_number"] == 1)
        e2_round2 = next(r for r in rows if r["event_key"] == "E2" and r["round_number"] == 2)
        assert e2_round1["same_round_avg_score_to_par"] == -5  # only E1's own round 1
        assert e2_round2["same_round_avg_score_to_par"] == 1  # only E1's own round 2

    def test_passes_since_date_through(self):
        events = [_event("E1", "2026-06-01", [_participant("1")], rounds_by_participant={"1": [_round(1, -2)]})]
        storage = self._storage(events)

        build_dataset.build_round_dataset(storage, window=5, since_date="2017-01-01")

        storage.get_all_events.assert_called_once_with(build_dataset.SPORT, since_date="2017-01-01")


class TestBuildCutlineDataset:
    def _storage(self, events):
        storage = MagicMock()
        storage.get_all_events.return_value = events
        return storage

    def test_builds_one_row_per_tournament_no_golfer_dimension(self):
        events = [
            _event("E1", "2026-06-01", [_participant("1"), _participant("2")], cut_score=-2, cut_count=71),
            _event("E2", "2026-06-08", [_participant("1")], cut_score=0, cut_count=0),
        ]
        storage = self._storage(events)

        rows = build_dataset.build_cutline_dataset(storage)

        assert {r["event_key"] for r in rows} == {"E1", "E2"}

    def test_course_cut_history_carries_forward_across_tournaments_at_the_same_course(self):
        events = [
            _event("E1", "2025-06-01", [_participant("1")], course_id="65", cut_score=-4, cut_count=70),
            _event("E2", "2026-06-01", [_participant("1")], course_id="65", cut_score=-2, cut_count=71),
        ]
        storage = self._storage(events)

        rows = build_dataset.build_cutline_dataset(storage)

        e2_row = next(r for r in rows if r["event_key"] == "E2")
        assert e2_row["course_avg_cut_score"] == -4

    def test_passes_since_date_through(self):
        events = [_event("E1", "2026-06-01", [_participant("1")], cut_score=-2, cut_count=71)]
        storage = self._storage(events)

        build_dataset.build_cutline_dataset(storage, since_date="2017-01-01")

        storage.get_all_events.assert_called_once_with(build_dataset.SPORT, since_date="2017-01-01")


def _match_play_event(event_key, event_date, parent_event_id, home_golfer_ids, away_golfer_ids, match_format="foursome", home_won=True):
    return {
        "event_key": event_key, "event_date": event_date, "event_type": "match_play",
        "parent_event_id": parent_event_id, "match_format": match_format,
        "participants": [
            {"entity_id": "1", "role": "home", "golfer_entity_ids": home_golfer_ids, "result": {"won": home_won, "halved": False}},
            {"entity_id": "3", "role": "away", "golfer_entity_ids": away_golfer_ids, "result": {"won": not home_won, "halved": False}},
        ],
    }


def _cup_event(event_key, event_date, home_won=True):
    return {
        "event_key": event_key, "event_id": event_key, "event_date": event_date, "event_type": "cup", "tournament_name": "Presidents Cup",
        "participants": [
            {"entity_id": "1", "role": "home", "result": {"won": home_won, "halved": False}},
            {"entity_id": "3", "role": "away", "result": {"won": not home_won, "halved": False}},
        ],
    }


class TestBuildMatchAndCupDatasets:
    def _storage(self, events):
        storage = MagicMock()
        storage.get_all_events.return_value = events
        return storage

    def test_one_match_row_per_match_play_event(self):
        events = [_match_play_event("E1-match-1", "2022-09-22", "E1", ["10"], ["20"])]
        storage = self._storage(events)

        match_rows, cup_rows = build_dataset.build_match_and_cup_datasets(storage, window=5)

        assert [r["event_key"] for r in match_rows] == ["E1-match-1"]
        assert cup_rows == []

    def test_passes_since_date_through(self):
        events = [_match_play_event("E1-match-1", "2022-09-22", "E1", ["10"], ["20"])]
        storage = self._storage(events)

        build_dataset.build_match_and_cup_datasets(storage, window=5, since_date="2017-01-01")

        storage.get_all_events.assert_called_once_with(build_dataset.SPORT, since_date="2017-01-01")

    def test_one_cup_row_per_cup_event(self):
        events = [_cup_event("E1", "2022-09-22")]
        storage = self._storage(events)

        match_rows, cup_rows = build_dataset.build_match_and_cup_datasets(storage, window=5)

        assert match_rows == []
        assert [r["event_key"] for r in cup_rows] == ["E1"]

    def test_match_row_sees_only_prior_field_history_not_future(self):
        events = [
            _event("F1", "2026-06-01", [_participant("10", finish_position=1, score_to_par=-10)]),
            _match_play_event("E1-match-1", "2026-09-22", "E1", ["10"], ["20"]),
            _event("F2", "2026-10-01", [_participant("10", finish_position=50, score_to_par=10)]),
        ]
        storage = self._storage(events)

        match_rows, _ = build_dataset.build_match_and_cup_datasets(storage, window=5)

        # Only F1 (before the match) contributes -- F2 (after) must not leak in.
        assert match_rows[0]["home_avg_score_to_par"] == -10

    def test_match_play_results_do_not_feed_golfer_history(self):
        # A match win/loss isn't a stroke score -- it must never appear
        # as history for a LATER regular-tour event's own rolling form.
        events = [
            _match_play_event("E1-match-1", "2026-06-01", "E1", ["10"], ["20"]),
            _event("F1", "2026-07-01", [_participant("10", finish_position=3, score_to_par=-5)]),
        ]
        storage = self._storage(events)

        rows = build_dataset.build_golfer_dataset(storage, window=5)

        f1_row = next(r for r in rows if r["event_key"] == "F1")
        assert f1_row["events_played"] == 0

    def test_cup_roster_derived_from_union_of_its_own_matches(self):
        events = [
            _event("F1", "2026-05-01", [_participant("10", finish_position=1, score_to_par=-8), _participant("11", finish_position=2, score_to_par=-6)]),
            _match_play_event("E1-match-1", "2026-09-01", "E1", ["10"], ["20"], match_format="foursome"),
            _match_play_event("E1-match-2", "2026-09-01", "E1", ["11"], ["21"], match_format="singles"),
            _cup_event("E1", "2026-09-01"),
        ]
        storage = self._storage(events)

        _, cup_rows = build_dataset.build_match_and_cup_datasets(storage, window=5)

        # Roster is golfer 10 AND golfer 11 (from both matches), so the
        # home team's average blends both golfers' prior form: -8 and -6.
        assert cup_rows[0]["home_avg_score_to_par"] == -7

    def test_no_matches_for_a_cup_gives_empty_roster_not_an_error(self):
        # _average_side([]) returns {} (no home_* keys at all), not a
        # dict of Nones -- see its own docstring for why that's
        # equivalent once assembled into a DataFrame alongside rows that
        # DO have a roster.
        events = [_cup_event("E1", "2026-09-01")]
        storage = self._storage(events)

        _, cup_rows = build_dataset.build_match_and_cup_datasets(storage, window=5)

        assert cup_rows[0].get("home_avg_score_to_par") is None

    def test_individual_match_play_produces_no_cup_rows(self):
        # WGC-Dell Technologies Match Play -- match rows only, no
        # parent-level Cup event ever written for it.
        events = [
            _match_play_event("W1-match-1", "2022-03-27", "W1", ["3439"], ["3448"], match_format="singles"),
        ]
        storage = self._storage(events)

        match_rows, cup_rows = build_dataset.build_match_and_cup_datasets(storage, window=5)

        assert len(match_rows) == 1
        assert cup_rows == []


class TestWriteDataset:
    def test_raises_on_empty_rows(self):
        s3 = MagicMock()
        with pytest.raises(RuntimeError):
            build_dataset._write_dataset(s3, "some/key.parquet", [], "test")

    def test_writes_a_non_empty_dataset(self):
        s3 = MagicMock()
        build_dataset._write_dataset(s3, "some/key.parquet", [{"a": 1}], "test")
        s3.put_bytes.assert_called_once()
        assert s3.put_bytes.call_args.args[0] == "some/key.parquet"


class TestLookbackSinceDate:
    def test_unset_env_var_returns_none(self, monkeypatch):
        monkeypatch.delenv("TRAINING_LOOKBACK_SEASONS", raising=False)

        assert build_dataset._lookback_since_date() is None

    def test_converts_seasons_to_an_iso_date_roughly_that_far_back(self, monkeypatch):
        monkeypatch.setenv("TRAINING_LOOKBACK_SEASONS", "10")

        since_date = build_dataset._lookback_since_date()

        from datetime import date, timedelta
        expected = (date.today() - timedelta(days=10 * 366)).isoformat()
        assert since_date == expected


class TestMain:
    def test_writes_all_five_datasets_from_one_snapshot_load(self, monkeypatch):
        monkeypatch.setenv("MODEL_ARTIFACTS_BUCKET_NAME", "models")
        monkeypatch.setenv("RAW_BUCKET_NAME", "raw")
        monkeypatch.delenv("TRAINING_LOOKBACK_SEASONS", raising=False)
        s3, raw_s3 = MagicMock(), MagicMock()
        s3.bucket = "models"
        with patch.object(build_dataset, "FeatureStorage"),              patch.object(build_dataset, "S3Manager", side_effect=lambda bucket, region=None: {"models": s3, "raw": raw_s3}[bucket]),              patch.object(build_dataset, "load_season_stat_snapshots", return_value=[{"season": 2026}]) as load_snapshots,              patch.object(build_dataset, "build_golfer_dataset", return_value=[{"g": 1}]) as golfer,              patch.object(build_dataset, "build_round_dataset", return_value=[{"r": 1}]),              patch.object(build_dataset, "build_cutline_dataset", return_value=[{"c": 1}]),              patch.object(build_dataset, "build_match_and_cup_datasets", return_value=([{"m": 1}], [{"cup": 1}])):
            build_dataset.main()

        load_snapshots.assert_called_once_with(raw_s3)
        assert golfer.call_args.args[3] == [{"season": 2026}]
        assert [c.args[0] for c in s3.put_bytes.call_args_list] == [
            build_dataset.GOLFER_FEATURES_KEY,
            build_dataset.ROUND_FEATURES_KEY,
            build_dataset.CUTLINE_FEATURES_KEY,
            build_dataset.MATCH_FEATURES_KEY,
            build_dataset.CUP_FEATURES_KEY,
        ]


class TestBuildCupRosters:
    def test_ignores_rows_with_no_parent_or_no_role(self):
        rosters = build_dataset._build_cup_rosters([
            {"parent_event_id": None, "participants": [{"role": "home", "golfer_entity_ids": ["x"]}]},
            {"parent_event_id": "cup", "participants": [
                {"role": "home", "golfer_entity_ids": ["a", "b"]},
                {"role": None, "golfer_entity_ids": ["ghost"]},
                {"role": "away", "golfer_entity_ids": ["c"]},
            ]},
        ])

        assert {parent: dict(sides) for parent, sides in rosters.items()} == {"cup": {"home": {"a", "b"}, "away": {"c"}}}


class TestProcessTimelineEventMalformed:
    def test_a_match_missing_a_side_builds_no_row(self):
        match_rows, cup_rows = [], []

        build_dataset._process_timeline_event(
            {"event_type": "match_play", "participants": [{"role": "home", "golfer_entity_ids": ["a"]}]},
            {}, {}, 5, match_rows, cup_rows,
        )

        assert match_rows == []
        assert cup_rows == []
