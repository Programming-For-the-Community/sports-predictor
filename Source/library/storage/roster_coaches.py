"""
Head coaches read from the team rosters ingest saves to the raw bucket
({sport}/roster/{team_id}.json), so schedule-sync can stamp each upcoming
game with its teams' coaches without another ESPN call.
"""
import json
import logging

from botocore.exceptions import ClientError

from library.aws.account import get_account_id
from library.normalize.espn import attach_coaches, roster_to_head_coach

logger = logging.getLogger(__name__)


class SavedRosterCoaches:
    """Reads each team's saved roster at most once per instance."""

    def __init__(self, s3_client, bucket: str, sport: str):
        self._s3 = s3_client
        self._bucket = bucket
        self._sport = sport
        self._by_team: dict[str, dict | None] = {}

    def _coach(self, team_id: str) -> dict | None:
        if team_id not in self._by_team:
            try:
                response = self._s3.get_object(
                    Bucket=self._bucket, Key=f"{self._sport}/roster/{team_id}.json", ExpectedBucketOwner=get_account_id(),
                )
                self._by_team[team_id] = roster_to_head_coach(json.loads(response["Body"].read()))
            except ClientError:
                logger.warning("No saved %s roster for team %s -- its coach stays unset", self._sport, team_id)
                self._by_team[team_id] = None
            except Exception:
                # Coach stamping is best-effort; it never blocks the schedule write.
                logger.exception("Couldn't read the saved %s roster for team %s -- its coach stays unset", self._sport, team_id)
                self._by_team[team_id] = None
        return self._by_team[team_id]

    def attach(self, events: list[dict]) -> None:
        """attach_coaches for every team appearing in `events`."""
        team_ids = {
            str(competitor.get("team", {}).get("id", ""))
            for evt in events for competitor in (evt.get("competitions") or [{}])[0].get("competitors", [])
        }
        coaches = {team_id: coach for team_id in team_ids if team_id and (coach := self._coach(team_id)) is not None}
        attach_coaches(events, coaches)
