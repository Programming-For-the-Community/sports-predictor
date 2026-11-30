"""
Unit tests for how often library.serving.live_scores_common rewrites a
live-score cache that has no game in progress.
"""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from library.serving import live_scores_common as common

NOW = datetime(2026, 12, 1, 5, tzinfo=timezone.utc)
FINAL = {"1": {"live": False, "completed": True, "home_score": 110, "away_score": 101}}
LIVE = {"1": {"live": True, "completed": False, "home_score": 50, "away_score": 48}}


def _previous(events, age):
    return {"fetched_at": (NOW - age).isoformat(), "events": events}


@pytest.mark.parametrize(
    ("events", "previous", "written"),
    [
        (FINAL, _previous(FINAL, timedelta(minutes=1)), False),
        (FINAL, _previous(FINAL, common.IDLE_REWRITE_AFTER), True),
        (FINAL, _previous(LIVE, timedelta(minutes=1)), True),
        (LIVE, _previous(LIVE, timedelta(minutes=1)), True),
        ({}, {}, True),
    ],
    ids=["idle and fresh", "idle and due", "changed", "in progress", "no cache yet"],
)
def test_writes_only_when_due(events, previous, written):
    s3 = MagicMock()

    common._put_if_due(s3, "raw", "nba/cache/live.json", events, previous, NOW)

    assert s3.put_object.called is written
    if written:
        assert json.loads(s3.put_object.call_args.kwargs["Body"]) == {"fetched_at": NOW.isoformat(), "events": events}


def test_the_cache_survives_a_missed_tick_before_it_reads_as_stale():
    assert common.IDLE_REWRITE_AFTER + timedelta(minutes=1) < common.STALE_AFTER
