"""
PGA (field-event) feature computation. Genuinely different shape from
library.features.common's head-to-head helpers: a golfer's own rolling
history comes directly from events.participants (there's no separate
player_game_stats table for a field-event sport, and no team/opponent
concept at all -- see design/DATA_SCHEMA.md's field-event participants
section), not from a team-vs-team result.
"""

DEFAULT_ROLLING_WINDOW = 5
# Course-fit history is capped by count of past appearances, not calendar
# recency -- since a course recurs roughly once a year, 5 here means "last
# 5 years at this course," a longer span than DEFAULT_ROLLING_WINDOW's
# "last 5 starts." Kept as its own constant so the two can be tuned
# independently.
DEFAULT_COURSE_HISTORY_WINDOW = 5


def _as_number(value):
    """Coerces to int/float, or None for anything else. Applied to every
    value in this module that reaches a Parquet row straight from a
    stored DynamoDB result dict, without going through a
    rolling_*_averages helper first -- one mixed-type column fails
    pyarrow's entire dataset write, not just that one row."""
    return value if isinstance(value, (int, float)) else None

def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def field_round_averages(event: dict) -> dict[int, float]:
    """Round number -> the field's average score to par in that round."""
    by_round: dict[int, list[float]] = {}
    for participant in event.get("participants", []):
        for round_result in (participant.get("result") or {}).get("rounds") or []:
            score = _as_number(round_result.get("score_to_par"))
            if score is not None and round_result.get("round") is not None:
                by_round.setdefault(round_result["round"], []).append(score)
    return {round_number: _mean(scores) for round_number, scores in by_round.items()}


def field_results(event: dict) -> dict[str, dict]:
    """entity_id -> that golfer's result, each round carrying the field's
    average score to par for that round as field_avg_score_to_par."""
    averages = field_round_averages(event)
    results = {}
    for participant in event.get("participants", []):
        result = participant.get("result") or {}
        rounds = [{**r, "field_avg_score_to_par": averages.get(r.get("round"))} for r in result.get("rounds") or []]
        results[participant.get("entity_id")] = {**result, "rounds": rounds}
    return results


def _vs_field(round_result: dict) -> float | None:
    score = _as_number(round_result.get("score_to_par"))
    field_average = _as_number(round_result.get("field_avg_score_to_par"))
    return score - field_average if score is not None and field_average is not None else None


def _rounds_vs_field(round_results: list[dict]) -> float | None:
    return _mean([diff for r in round_results if (diff := _vs_field(r)) is not None])


TOURNAMENT_ROUNDS = 4
FINISHED_STATUS = "finished"


def course_scoring_average(past_course_events: list[dict], round_number: int | None = None) -> float | None:
    """How the course plays: the field's average score to par per round
    across past events at it, each round weighted equally -- only rounds
    numbered round_number when given."""
    averages = []
    for event in past_course_events:
        by_round = field_round_averages(event)
        averages.extend(v for n, v in by_round.items() if round_number is None or n == round_number)
    return _mean(averages)


# Raw ESPN category name -> this project's snake_case feature column
# name, for the 6 season-stat categories golfer_features.parquet carries
# (season_* columns, build_golfer_event_features below). Only categories
# with no other way to compute them (no per-golfer-per-event breakdown in
# ESPN's API, so a season-to-date snapshot is the only source).
# officialAmount/cupPoints/wins/topTenFinishes/cutsMade are excluded --
# this project already computes close equivalents from event history.
SEASON_STAT_CATEGORIES = {
    "yardsPerDrive": "season_driving_distance",
    "driveAccuracyPct": "season_driving_accuracy_pct",
    "greensInRegPct": "season_gir_pct",
    "strokesPerHole": "season_putts_per_hole",
    "birdiesPerRound": "season_birdies_per_round",
    "scoringAverage": "season_scoring_average",
}


def rolling_golfer_averages(golfer_results: list[dict], window: int = DEFAULT_ROLLING_WINDOW) -> dict:
    """golfer_results: a golfer's own past participants[].result dicts,
    most recent first, not including the tournament being scored.

    top_10_rate/top_20_rate/finish_rate are divided by the number of
    starts in the window, not just the finishes -- missing the cut counts
    against making top 10, not excluded from the denominator. avg_
    score_to_par/avg_finish_position/avg_earnings average only over rows
    that have a value.

    Every value is None (not 0) when the window has no qualifying rows.
    Each numeric field is type-checked before being folded into a sum()."""
    windowed = golfer_results[:window]
    starts = len(windowed)

    finished = [r for r in windowed if isinstance(r.get("finish_position"), (int, float))]
    score_to_par_values = [r["score_to_par"] for r in windowed if isinstance(r.get("score_to_par"), (int, float))]
    earnings_values = [r["earnings"] for r in windowed if isinstance(r.get("earnings"), (int, float))]
    finish_positions = [r["finish_position"] for r in finished]

    return {
        "avg_score_to_par": sum(score_to_par_values) / len(score_to_par_values) if score_to_par_values else None,
        "avg_finish_position": sum(finish_positions) / len(finish_positions) if finish_positions else None,
        "best_finish_position": min(finish_positions) if finish_positions else None,
        "top_10_rate": sum(1 for p in finish_positions if p <= 10) / starts if starts else None,
        "top_20_rate": sum(1 for p in finish_positions if p <= 20) / starts if starts else None,
        "finish_rate": len(finished) / starts if starts else None,
        "avg_earnings": sum(earnings_values) / len(earnings_values) if earnings_values else None,
        "events_played": starts,
        "avg_score_to_par_per_round": _mean([
            r["score_to_par"] / len(r["rounds"]) for r in windowed
            if isinstance(r.get("score_to_par"), (int, float)) and r.get("rounds")
        ]),
        "avg_strokes_vs_field": _rounds_vs_field([round_result for r in windowed for round_result in r.get("rounds") or []]),
    }


def in_tournament_progress_features(rounds_so_far: list[dict] | None) -> dict:
    """How this golfer is doing in this tournament, right now. Every
    other input to build_golfer_event_features is a rolling average over
    other, already-finished tournaments; this is the in-tournament signal.

    rounds_so_far: this golfer's own participant["result"]["rounds"]
    entries for this tournament, already-played rounds only (a live
    caller passes the current result; a training-time caller passes a
    truncated prefix -- see feature-engineering/pga/build_dataset.py's
    snapshot-row generation). None/[] reports 0 rounds played and no
    score, same as a golfer who hasn't teed off yet.

    score_to_par_this_week_so_far sums only rounds with a real numeric
    score -- a withdrawal mid-round can leave a rounds entry with no
    score, which must not silently zero out the running total."""
    rounds = rounds_so_far or []
    scored = [r["score_to_par"] for r in rounds if isinstance(r.get("score_to_par"), (int, float))]
    return {
        "rounds_completed_this_week": len(rounds),
        "score_to_par_this_week_so_far": sum(scored) if scored else None,
    }


def build_golfer_event_features(
    event: dict,
    participant: dict,
    prior_results: list[dict],
    window: int = DEFAULT_ROLLING_WINDOW,
    course_results: list[dict] | None = None,
    course_window: int = DEFAULT_COURSE_HISTORY_WINDOW,
    season_stats: dict[str, float | None] | None = None,
    rounds_so_far: list[dict] | None = None,
    course_field_avg_per_round: float | None = None,
    context: dict | None = None,
) -> dict:
    """One training row: this golfer's rolling form (from prior_results)
    plus this event's field-strength context (purse, is_major,
    field_size), a course-fit block (from course_results, this golfer's
    past results at this event's course_id), a season-stats block (from
    season_stats, this golfer's driving/GIR/putting/scoring numbers as of
    the most recent snapshot before this event), and every label this
    shared dataset trains toward (top-10, top-5, and the continuous
    score_to_par a "field finish order" prediction ranks golfers by at
    serving time).

    field_size is this event's own participant count, not a rolling
    average -- a bigger field mechanically lowers everyone's odds of a
    top-10 finish, so it's a per-event feature like purse/is_major.

    course_results/season_stats both default to None (not [] / {}) so a
    caller that hasn't resolved that history yet still gets every
    course_*/season_* column as an explicit missing value, rather than a
    row whose column set differs from every other row's. rounds_so_far
    similarly defaults to None. course_field_avg_per_round is
    course_scoring_average over this course's past events. context holds
    library.features.pga_form.golfer_context's skill and this-week columns."""
    result = participant.get("result") or {}
    finish_position = _as_number(result.get("finish_position"))
    progress = in_tournament_progress_features(rounds_so_far)
    final_score_to_par = _as_number(result.get("score_to_par"))

    row = {
        "event_key": event["event_key"],
        "entity_id": participant["entity_id"],
        "event_date": event["event_date"],
        "purse": _as_number(event.get("purse")),
        "is_major": bool(event.get("is_major", False)),
        "field_size": len(event.get("participants", [])),
        **progress,
        "label_top_10": 1 if finish_position is not None and finish_position <= 10 else 0,
        "label_top_5": 1 if finish_position is not None and finish_position <= 5 else 0,
        # Remaining score to par over the rounds not yet in
        # score_to_par_this_week_so_far; serving adds it back onto that
        # cumulative. Finishers only: a golfer who missed the cut or
        # withdrew has no 72-hole score, and their partial total would
        # pull every projection toward a 36-hole number.
        "label_remaining_score_to_par": (
            final_score_to_par - (progress["score_to_par_this_week_so_far"] or 0)
            if final_score_to_par is not None and result.get("status") == FINISHED_STATUS else None
        ),
        "course_field_avg_score_to_par_per_round": _as_number(course_field_avg_per_round),
        "course_field_expected_remaining_score_to_par": (
            None if _as_number(course_field_avg_per_round) is None
            else course_field_avg_per_round * max(TOURNAMENT_ROUNDS - progress["rounds_completed_this_week"], 0)
        ),
    }
    row.update(rolling_golfer_averages(prior_results, window))
    row.update({f"course_{key}": value for key, value in rolling_golfer_averages(course_results or [], course_window).items()})
    row.update({
        column_name: _as_number((season_stats or {}).get(raw_category))
        for raw_category, column_name in SEASON_STAT_CATEGORIES.items()
    })
    row.update(context or {})
    return row


def rolling_round_averages(round_results: list[dict], window: int = DEFAULT_ROLLING_WINDOW) -> dict:
    """round_results: this golfer's own past rounds specifically at the
    same round number being scored, most recent first, not including the
    round being scored. Each dict has the shape library/normalize/
    pga.py's _parse_rounds produces (round, score_to_par, total_strokes)
    -- no finish_position/earnings at the round grain, which is why this
    is its own function rather than reusing rolling_golfer_averages."""
    windowed = round_results[:window]
    score_to_par_values = [r["score_to_par"] for r in windowed if isinstance(r.get("score_to_par"), (int, float))]
    return {
        "avg_score_to_par": sum(score_to_par_values) / len(score_to_par_values) if score_to_par_values else None,
        "rounds_played": len(windowed),
        "avg_strokes_vs_field": _rounds_vs_field(windowed),
    }


def build_round_event_features(
    event: dict,
    participant: dict,
    round_result: dict,
    prior_overall_results: list[dict],
    prior_same_round_results: list[dict],
    window: int = DEFAULT_ROLLING_WINDOW,
    course_field_avg_round_score_to_par: float | None = None,
    course_results: list[dict] | None = None,
    context: dict | None = None,
) -> dict:
    """One row per (golfer, tournament, round actually played) -- finer
    grain than build_golfer_event_features' one-row-per-tournament.
    round_result is one entry from participant["result"]["rounds"]
    (library/normalize/pga.py's _parse_rounds).

    A cut golfer's `rounds` list naturally has only 2 entries, not 4, so
    this function is simply never called for a round 3/4 that didn't
    happen.

    prior_overall_results feeds the golfer's usual tournament-level
    rolling averages (rolling_golfer_averages, `overall_`-prefixed);
    prior_same_round_results feeds their round-number-specific history
    (rolling_round_averages, `same_round_`-prefixed). course_results is
    this golfer's past results at this course, most recent first.
    course_field_avg_round_score_to_par is course_scoring_average for this
    round number over the course's past events. context holds
    library.features.pga_form.round_context's skill and this-week columns."""
    row = {
        "event_key": event["event_key"],
        "entity_id": participant["entity_id"],
        "event_date": event["event_date"],
        "round_number": round_result["round"],
        "purse": _as_number(event.get("purse")),
        "is_major": bool(event.get("is_major", False)),
        "field_size": len(event.get("participants", [])),
        "label_round_score_to_par": _as_number(round_result.get("score_to_par")),
        "course_field_avg_round_score_to_par": _as_number(course_field_avg_round_score_to_par),
    }
    row.update({f"overall_{key}": value for key, value in rolling_golfer_averages(prior_overall_results, window).items()})
    row.update({f"same_round_{key}": value for key, value in rolling_round_averages(prior_same_round_results, window).items()})
    course = rolling_golfer_averages(course_results or [], DEFAULT_COURSE_HISTORY_WINDOW)
    row["course_avg_strokes_vs_field"] = course["avg_strokes_vs_field"]
    row["course_events_played"] = course["events_played"]
    row.update(context or {})
    return row


def _average_side(per_golfer_dicts: list[dict]) -> dict:
    """Element-wise mean across 1+ same-shaped stat dicts (each one
    golfer's own rolling_golfer_averages output) -- how a match-play
    side's combined skill is approximated from its 1 (singles/WGC) or 2
    (foursomes/fourball) golfers' individual form. None for a key where
    every contributing golfer's value is None. Empty input returns {},
    not a dict of Nones."""
    if not per_golfer_dicts:
        return {}
    keys = per_golfer_dicts[0].keys()
    result = {}
    for key in keys:
        values = [d[key] for d in per_golfer_dicts if d.get(key) is not None]
        result[key] = sum(values) / len(values) if values else None
    return result


def build_match_event_features(
    match_event: dict,
    home_prior_results_by_golfer: dict[str, list[dict]],
    away_prior_results_by_golfer: dict[str, list[dict]],
    window: int = DEFAULT_ROLLING_WINDOW,
) -> dict:
    """One training row: home-side vs. away-side rolling stroke-play form
    for the match win-probability model -- one row per individual match
    (event_type "match_play"), covers both team match play (Ryder Cup/
    Presidents Cup foursomes/fourball/singles) and individual match play
    (WGC Match Play) uniformly, since both share the same
    participants[].golfer_entity_ids shape.

    home_prior_results_by_golfer/away_prior_results_by_golfer map each
    side's golfer_entity_ids to that golfer's prior regular-tour
    (event_type "field") results, most-recent-first, not including this
    match -- match-play wins/losses never feed this history.

    label_home_won is None (excluded from training) for a halved (tied)
    match."""
    home = next(p for p in match_event["participants"] if p.get("role") == "home")
    away = next(p for p in match_event["participants"] if p.get("role") == "away")

    home_form = _average_side([
        rolling_golfer_averages(home_prior_results_by_golfer.get(gid, []), window)
        for gid in home.get("golfer_entity_ids", [])
    ])
    away_form = _average_side([
        rolling_golfer_averages(away_prior_results_by_golfer.get(gid, []), window)
        for gid in away.get("golfer_entity_ids", [])
    ])

    home_result = home.get("result") or {}
    row = {
        "event_key": match_event["event_key"],
        "event_date": match_event["event_date"],
        "match_format": match_event.get("match_format"),
        "is_singles": match_event.get("match_format") == "singles",
        "label_home_won": None if home_result.get("halved") else bool(home_result.get("won")),
    }
    row.update({f"home_{key}": value for key, value in home_form.items()})
    row.update({f"away_{key}": value for key, value in away_form.items()})
    return row


def build_cup_event_features(
    cup_event: dict,
    home_roster_prior_results: dict[str, list[dict]],
    away_roster_prior_results: dict[str, list[dict]],
    window: int = DEFAULT_ROLLING_WINDOW,
) -> dict:
    """One training row: home-team vs. away-team rolling stroke-play form
    for the Cup (team win-probability) model -- one row per Ryder Cup/
    Presidents Cup (event_type "cup"). Unlike build_match_event_features'
    per-match golfer_entity_ids, home_roster_prior_results/away_roster_
    prior_results here cover each team's full roster (every golfer who
    played any session of this Cup), since a Cup event's own participants
    carry only the two teams' final point totals, not a player roster."""
    home = next(p for p in cup_event["participants"] if p.get("role") == "home")

    home_form = _average_side([rolling_golfer_averages(results, window) for results in home_roster_prior_results.values()])
    away_form = _average_side([rolling_golfer_averages(results, window) for results in away_roster_prior_results.values()])

    home_result = home.get("result") or {}
    row = {
        "event_key": cup_event["event_key"],
        "event_date": cup_event["event_date"],
        "tournament_name": cup_event.get("tournament_name"),
        # None (excluded from training) for a halved Cup.
        "label_home_won": None if home_result.get("halved") else bool(home_result.get("won")),
    }
    row.update({f"home_{key}": value for key, value in home_form.items()})
    row.update({f"away_{key}": value for key, value in away_form.items()})
    return row


def build_cutline_event_features(
    event: dict, prior_course_cut_scores: list[float] | None = None, window: int = DEFAULT_COURSE_HISTORY_WINDOW,
) -> dict:
    """One row per completed medal-scoring tournament -- the projected-
    cut-line model's own grain, tournament-level rather than golfer-level.
    Includes every tournament, cut or not -- train_cutline_model.py
    filters to cut_count > 0 at train time (a no-cut tournament reports
    cut_score/cut_round/cut_count all as a real 0, not a missing value).

    prior_course_cut_scores: this same course's past cut_score values,
    most recent first, if a course_id is known."""
    windowed = [v for v in (prior_course_cut_scores or [])[:window] if isinstance(v, (int, float))]
    return {
        "event_key": event["event_key"],
        "event_date": event["event_date"],
        "purse": _as_number(event.get("purse")),
        "is_major": bool(event.get("is_major", False)),
        "field_size": len(event.get("participants", [])),
        "course_avg_cut_score": sum(windowed) / len(windowed) if windowed else None,
        "cut_count": _as_number(event.get("cut_count")),
        "label_cut_score": _as_number(event.get("cut_score")),
    }
