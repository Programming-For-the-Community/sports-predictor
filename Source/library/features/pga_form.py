"""
PGA golfer form beyond the rolling windows in library.features.pga: each
golfer's long-run skill against an average tour field, the strength of this
week's field, and how the golfer and the field are playing this week.
Training (feature-engineering/pga/build_dataset.py) and serving
(aws-lambdas/pga/predict/live_features.py) both build these through this
module.
"""
from library.features.pga import TOURNAMENT_ROUNDS, _as_number, _mean, field_round_averages

SKILL_HALFLIFE_ROUNDS = 50
# Pseudo-rounds of tour-average play every golfer starts with, so a handful
# of rounds can't make a golfer look elite.
SKILL_SHRINK_ROUNDS = 5
ROUND_HOLES = 18
IN_PROGRESS_STATUS = "in_progress"
LEADERBOARD_SPOTS = {"leader": 1, "5th": 5, "10th": 10}


def _round_number(round_result: dict):
    return round_result.get("round")


def completed_rounds(result: dict | None) -> list[dict]:
    """This golfer's rounds with a final score, in order. Stored rounds include
    the round being played, so it is dropped while the golfer is on the course
    with fewer than 18 holes done."""
    result = result or {}
    rounds = sorted((r for r in result.get("rounds") or [] if r.get("round") is not None), key=_round_number)
    thru = _as_number(result.get("thru"))
    if rounds and result.get("status") == IN_PROGRESS_STATUS and (thru is None or thru < ROUND_HOLES):
        return rounds[:-1]
    return rounds


def partial_round(result: dict | None) -> tuple[float, float] | None:
    """(score to par, holes played) of the round this golfer is part-way
    through, or None when not on the course."""
    result = result or {}
    rounds = result.get("rounds") or []
    if not rounds or len(completed_rounds(result)) == len(rounds):
        return None
    current = max(rounds, key=_round_number)
    score = _as_number(current.get("score_to_par"))
    thru = _as_number(result.get("thru")) or 0
    return (score, thru) if score is not None else None


class SkillTracker:
    """Each golfer's recency-weighted strokes per round against an average tour
    field. A round counts as its score minus that round's field average, plus
    the field's own average skill, so beating a strong field counts for more.
    Fold events in date order with add_event; skill() reads the state before
    the next event."""

    def __init__(self, halflife_rounds: float = SKILL_HALFLIFE_ROUNDS, shrink_rounds: float = SKILL_SHRINK_ROUNDS):
        self._decay = 0.5 ** (1 / halflife_rounds)
        self._shrink = shrink_rounds
        self._sum: dict[str, float] = {}
        self._weight: dict[str, float] = {}
        self._rounds: dict[str, int] = {}

    def skill(self, entity_id: str) -> float | None:
        weight = self._weight.get(entity_id)
        return self._sum[entity_id] / (weight + self._shrink) if weight else None

    def rounds_played(self, entity_id: str) -> int:
        return self._rounds.get(entity_id, 0)

    def field_strength(self, entity_ids) -> float | None:
        """Average skill of the golfers in entity_ids that have one."""
        return _mean([s for entity_id in entity_ids if (s := self.skill(entity_id)) is not None])

    def _add_round(self, entity_id: str, value: float) -> None:
        self._sum[entity_id] = self._sum.get(entity_id, 0.0) * self._decay + value
        self._weight[entity_id] = self._weight.get(entity_id, 0.0) * self._decay + 1.0
        self._rounds[entity_id] = self._rounds.get(entity_id, 0) + 1

    def add_event(self, event: dict) -> None:
        averages = field_round_averages(event)
        by_round: dict[int, list[tuple[str, float]]] = {}
        for participant in event.get("participants", []):
            for round_result in (participant.get("result") or {}).get("rounds") or []:
                score = _as_number(round_result.get("score_to_par"))
                if score is not None and round_result.get("round") in averages:
                    by_round.setdefault(round_result["round"], []).append((participant["entity_id"], score))
        strengths = {n: self.field_strength(eid for eid, _ in players) or 0.0 for n, players in by_round.items()}
        for round_number in sorted(by_round):
            for entity_id, score in by_round[round_number]:
                self._add_round(entity_id, score - averages[round_number] + strengths[round_number])


def tracker_before(events: list[dict], before_date: str) -> SkillTracker:
    """A SkillTracker over every field event dated strictly before before_date."""
    tracker = SkillTracker()
    past = [e for e in events if e.get("event_type") == "field" and e.get("event_date", "") < before_date]
    for event in sorted(past, key=lambda e: e.get("event_date", "")):
        tracker.add_event(event)
    return tracker


def skill_features(tracker: SkillTracker, entity_id: str, field_strength: float | None) -> dict:
    skill = tracker.skill(entity_id)
    return {
        "skill_strokes_vs_avg_field": skill,
        "skill_rounds_played": tracker.rounds_played(entity_id),
        "field_avg_skill": field_strength,
        "skill_vs_field": skill - field_strength if skill is not None and field_strength is not None else None,
    }


class WeekBoard:
    """The whole field's completed rounds this week."""

    def __init__(self, completed_by_golfer: dict[str, list[dict]]):
        self._scores: dict[str, dict[int, float]] = {
            entity_id: {r["round"]: s for r in rounds if (s := _as_number(r.get("score_to_par"))) is not None}
            for entity_id, rounds in completed_by_golfer.items()
        }
        by_round: dict[int, list[float]] = {}
        for scores in self._scores.values():
            for round_number, score in scores.items():
                by_round.setdefault(round_number, []).append(score)
        self._field_avg = {n: _mean(scores) for n, scores in by_round.items()}
        self._sorted_totals: dict[int, list[float]] = {}

    def total_through(self, entity_id: str, rounds_played: int) -> float | None:
        scores = self._scores.get(entity_id, {})
        wanted = range(1, rounds_played + 1)
        return sum(scores[n] for n in wanted) if all(n in scores for n in wanted) else None

    def _behind(self, total: float | None, rounds_played: int) -> dict:
        totals = self._sorted_totals.get(rounds_played)
        if totals is None:
            totals = sorted(t for eid in self._scores if (t := self.total_through(eid, rounds_played)) is not None)
            self._sorted_totals[rounds_played] = totals
        return {
            f"strokes_behind_{name}": total - totals[spot - 1] if total is not None and len(totals) >= spot else None
            for name, spot in LEADERBOARD_SPOTS.items()
        }

    def features(self, entity_id: str, rounds_played: int, course_field_avg_per_round: float | None = None) -> dict:
        """This golfer's and the field's play over rounds 1..rounds_played."""
        if rounds_played <= 0:
            return {
                "strokes_vs_field_this_week": None, "last_round_vs_field": None,
                "field_avg_score_to_par_this_week": None, "field_this_week_vs_course": None,
                **{f"strokes_behind_{name}": None for name in LEADERBOARD_SPOTS},
            }
        scores = self._scores.get(entity_id, {})
        vs_field = {
            n: scores[n] - self._field_avg[n] for n in range(1, rounds_played + 1)
            if n in scores and self._field_avg.get(n) is not None
        }
        field_avg = _mean([self._field_avg[n] for n in range(1, rounds_played + 1) if self._field_avg.get(n) is not None])
        course = _as_number(course_field_avg_per_round)
        return {
            "strokes_vs_field_this_week": _mean(list(vs_field.values())),
            "last_round_vs_field": vs_field.get(rounds_played),
            "field_avg_score_to_par_this_week": field_avg,
            "field_this_week_vs_course": field_avg - course if field_avg is not None and course is not None else None,
            **self._behind(self.total_through(entity_id, rounds_played), rounds_played),
        }


def golfer_context(
    tracker: SkillTracker, board: WeekBoard, entity_id: str, rounds_played: int,
    field_strength: float | None, course_field_avg_per_round: float | None = None,
) -> dict:
    """Skill and this-week columns for a tournament-grain row after
    rounds_played rounds, plus skill spread over the rounds still to play."""
    skill = skill_features(tracker, entity_id, field_strength)
    rounds_left = max(TOURNAMENT_ROUNDS - rounds_played, 0)
    return {
        **skill,
        **board.features(entity_id, rounds_played, course_field_avg_per_round),
        "skill_expected_remaining": None if skill["skill_vs_field"] is None else skill["skill_vs_field"] * rounds_left,
    }


def round_context(
    tracker: SkillTracker, board: WeekBoard, entity_id: str, rounds_played: int,
    field_strength: float | None, course_field_avg_round: float | None = None,
) -> dict:
    """Skill and this-week columns for a round-grain row predicting a round
    after rounds_played rounds this week."""
    return {
        **skill_features(tracker, entity_id, field_strength),
        **board.features(entity_id, rounds_played, course_field_avg_round),
        "rounds_completed_this_week": rounds_played,
        "score_to_par_this_week_so_far": board.total_through(entity_id, rounds_played) if rounds_played else None,
    }
