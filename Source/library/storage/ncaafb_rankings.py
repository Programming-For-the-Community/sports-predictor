"""
CFBD's /rankings for one NCAAFB season: every poll, every regular-season
week, saved to the raw bucket under season_rankings_key. NCAAFB ingest
refreshes the current season's copy each run; data-backfills/ncaafb wrote
the past seasons' copies under the same key.
"""
import json

from library.aws.account import get_account_id

COMMITTEE_POLL = "Playoff Committee Rankings"


def season_rankings_key(season: int) -> str:
    return f"ncaafb/rankings/{season}.json"


def save_season_rankings(s3, bucket: str, season: int, rankings: list[dict]) -> None:
    s3.put_object(
        Bucket=bucket, Key=season_rankings_key(season), Body=json.dumps(rankings),
        ContentType="application/json", ExpectedBucketOwner=get_account_id(),
    )


def week_rankings(rankings: list[dict], week: int) -> list[dict]:
    """The entries for one week, in the shape a week-scoped /rankings call returns."""
    return [entry for entry in rankings if entry.get("week") == week]


def latest_committee_ranks(rankings: list[dict]) -> dict[str, int]:
    """{team_id: rank} from the newest College Football Playoff committee
    release; empty before the committee's first one."""
    releases = [
        (entry.get("week") or 0, poll)
        for entry in rankings
        for poll in entry.get("polls", [])
        if poll.get("poll") == COMMITTEE_POLL
    ]
    if not releases:
        return {}
    _, poll = max(releases, key=lambda release: release[0])
    return {
        str(row["teamId"]): int(row["rank"])
        for row in poll.get("ranks", [])
        if row.get("teamId") is not None and row.get("rank")
    }
