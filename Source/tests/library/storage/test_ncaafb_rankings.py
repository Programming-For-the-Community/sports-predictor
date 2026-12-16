"""Unit tests for library.storage.ncaafb_rankings. S3 is mocked."""
import json
from unittest.mock import MagicMock, patch

from library.storage.ncaafb_rankings import (
    latest_committee_ranks,
    save_season_rankings,
    season_rankings_key,
    week_rankings,
)


def _week(week: int, *polls: tuple[str, list[dict]]) -> dict:
    return {"season": 2026, "seasonType": "regular", "week": week, "polls": [{"poll": name, "ranks": ranks} for name, ranks in polls]}


def test_season_rankings_key():
    assert season_rankings_key(2026) == "ncaafb/rankings/2026.json"


def test_save_writes_the_whole_payload_under_the_season_key():
    s3 = MagicMock()
    rankings = [_week(1, ("AP Top 25", [{"rank": 1, "school": "Georgia", "teamId": 61}]))]

    with patch("library.storage.ncaafb_rankings.get_account_id", return_value="owner"):
        save_season_rankings(s3, "bucket", 2026, rankings)

    kwargs = s3.put_object.call_args.kwargs
    assert kwargs["Bucket"] == "bucket"
    assert kwargs["Key"] == "ncaafb/rankings/2026.json"
    assert kwargs["ExpectedBucketOwner"] == "owner"
    assert json.loads(kwargs["Body"]) == rankings


def test_week_rankings_keeps_only_that_week():
    rankings = [_week(6), _week(7), _week(8)]

    assert week_rankings(rankings, 7) == [rankings[1]]
    assert week_rankings(rankings, 9) == []


def test_latest_committee_ranks_uses_the_newest_release_and_ignores_other_polls():
    rankings = [
        _week(12, ("Playoff Committee Rankings", [{"rank": 1, "teamId": 61}, {"rank": 2, "teamId": 87}])),
        _week(13, ("AP Top 25", [{"rank": 1, "teamId": 254}])),
        _week(14, ("AP Top 25", [{"rank": 1, "teamId": 87}]),
              ("Playoff Committee Rankings", [{"rank": 2, "teamId": 61}, {"rank": 1, "teamId": 87}, {"rank": 3, "teamId": None}])),
    ]

    assert latest_committee_ranks(rankings) == {"87": 1, "61": 2}


def test_latest_committee_ranks_empty_before_the_first_release():
    assert latest_committee_ranks([_week(5, ("AP Top 25", [{"rank": 1, "teamId": 61}]))]) == {}
    assert latest_committee_ranks([]) == {}
