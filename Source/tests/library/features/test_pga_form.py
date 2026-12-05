"""Unit tests for library.features.pga_form."""
import pytest

from library.features.pga_form import (
    SkillTracker,
    WeekBoard,
    completed_rounds,
    golfer_context,
    partial_round,
    round_context,
    tracker_before,
)


def _round(number, score):
    return {"round": number, "score_to_par": score}


def _event(date, scores_by_golfer, event_type="field"):
    """scores_by_golfer: {entity_id: [round 1 score, round 2 score, ...]}"""
    return {
        "event_date": date, "event_type": event_type,
        "participants": [
            {"entity_id": eid, "result": {"rounds": [_round(n, s) for n, s in enumerate(scores, start=1)]}}
            for eid, scores in scores_by_golfer.items()
        ],
    }


class TestCompletedRounds:
    def test_a_round_still_being_played_is_left_out(self):
        result = {"status": "in_progress", "thru": 15, "rounds": [_round(2, -4), _round(1, -6)]}

        assert completed_rounds(result) == [_round(1, -6)]
        assert partial_round(result) == (-4, 15)

    def test_eighteen_holes_or_off_the_course_counts_every_round(self):
        rounds = [_round(1, -6), _round(2, -4)]

        assert completed_rounds({"status": "in_progress", "thru": 18, "rounds": rounds}) == rounds
        assert completed_rounds({"status": "finished", "thru": 18, "rounds": rounds}) == rounds
        assert completed_rounds({"status": "cut", "rounds": rounds}) == rounds
        assert partial_round({"status": "finished", "thru": 18, "rounds": rounds}) is None

    def test_no_result_has_no_rounds(self):
        assert completed_rounds(None) == []
        assert partial_round(None) is None


class TestSkillTracker:
    def test_scores_against_the_field_shrunk_toward_tour_average(self):
        tracker = SkillTracker(shrink_rounds=1)
        tracker.add_event(_event("2026-01-01", {"a": [-3], "b": [3]}))

        assert tracker.skill("a") == pytest.approx(-1.5)
        assert tracker.skill("b") == pytest.approx(1.5)
        assert tracker.rounds_played("a") == 1
        assert tracker.skill("unknown") is None
        assert tracker.rounds_played("unknown") == 0

    def test_matching_a_strong_field_counts_as_beating_an_average_one(self):
        tracker = SkillTracker(shrink_rounds=0)
        tracker.add_event(_event("2026-01-01", {"a": [-2], "b": [2]}))
        tracker.add_event(_event("2026-01-08", {"a": [0], "c": [0]}))

        # "c" shot the field average, but the field included "a" (skill -2).
        assert tracker.skill("c") == pytest.approx(-2.0)

    def test_recent_rounds_weigh_more(self):
        tracker = SkillTracker(halflife_rounds=1, shrink_rounds=0)
        tracker.add_event(_event("2026-01-01", {"a": [-4], "b": [4]}))
        tracker.add_event(_event("2026-01-08", {"a": [4], "b": [-4]}))

        assert tracker.skill("a") > 0

    def test_tracker_before_skips_same_day_and_non_field_events(self):
        events = [
            _event("2026-01-01", {"a": [-2], "b": [2]}),
            _event("2026-01-08", {"a": [5], "b": [-5]}),
            _event("2026-01-02", {"a": [5], "b": [-5]}, event_type="match_play"),
        ]

        tracker = tracker_before(events, "2026-01-08")

        assert tracker.rounds_played("a") == 1
        assert tracker.skill("a") < 0


class TestWeekBoard:
    def _board(self):
        return WeekBoard({
            "a": [_round(1, -4), _round(2, -2)],
            "b": [_round(1, 0), _round(2, 2)],
            "c": [_round(1, 1)],
        })

    def test_golfer_and_field_play_through_the_given_round(self):
        features = self._board().features("a", 2, course_field_avg_per_round=-1.0)

        # Field averages: round 1 (-4 + 0 + 1) / 3 = -1, round 2 (-2 + 2) / 2 = 0.
        assert features["field_avg_score_to_par_this_week"] == pytest.approx(-0.5)
        assert features["field_this_week_vs_course"] == pytest.approx(0.5)
        assert features["strokes_vs_field_this_week"] == pytest.approx(-2.5)
        assert features["last_round_vs_field"] == pytest.approx(-2.0)
        assert features["strokes_behind_leader"] == 0
        assert features["strokes_behind_5th"] is None

    def test_only_golfers_through_the_same_round_count_for_the_leaderboard(self):
        assert self._board().features("b", 2)["strokes_behind_leader"] == 8
        assert self._board().features("c", 1)["strokes_behind_leader"] == 5

    def test_before_any_round_everything_is_missing(self):
        assert set(self._board().features("a", 0).values()) == {None}


class TestContexts:
    def test_golfer_context_spreads_skill_over_the_rounds_left(self):
        tracker = SkillTracker(shrink_rounds=0)
        tracker.add_event(_event("2026-01-01", {"a": [-2], "b": [2]}))
        board = WeekBoard({"a": [_round(1, -3)]})

        context = golfer_context(tracker, board, "a", 1, field_strength=0.5)

        assert context["skill_vs_field"] == pytest.approx(-2.5)
        assert context["skill_expected_remaining"] == pytest.approx(-7.5)

    def test_round_context_carries_the_running_score(self):
        board = WeekBoard({"a": [_round(1, -3), _round(2, -1)]})

        context = round_context(SkillTracker(), board, "a", 2, field_strength=None)

        assert context["rounds_completed_this_week"] == 2
        assert context["score_to_par_this_week_so_far"] == -4
        assert context["skill_vs_field"] is None
