import io
import json

from botocore.exceptions import ClientError

from library.normalize.espn import attach_coaches, roster_to_head_coach
from library.storage import roster_coaches
from library.storage.roster_coaches import SavedRosterCoaches

# Shape of a real ESPN site-API roster response's top-level coach list.
ROSTER = {"coach": [{"id": "2232684", "firstName": "Joe", "lastName": "Mazzulla", "experience": 4}], "athletes": []}


def _scoreboard_event(home="2", away="5", completed=False):
    return {
        "status": {"type": {"completed": completed}},
        "competitions": [{"competitors": [
            {"homeAway": "home", "team": {"id": home}},
            {"homeAway": "away", "team": {"id": away}},
        ]}],
    }


class _FakeS3:
    def __init__(self, rosters):
        self.rosters = rosters
        self.reads = []

    def get_object(self, Bucket, Key, ExpectedBucketOwner):
        self.reads.append(Key)
        if Key not in self.rosters:
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")
        return {"Body": io.BytesIO(json.dumps(self.rosters[Key]).encode())}


def test_roster_to_head_coach():
    assert roster_to_head_coach(ROSTER) == {"coach_id": "2232684", "coach_name": "Joe Mazzulla", "experience": 4}
    assert roster_to_head_coach({"coach": []}) is None
    assert roster_to_head_coach({}) is None


def test_attach_coaches_skips_completed_games_and_unknown_teams():
    upcoming, final = _scoreboard_event(), _scoreboard_event(completed=True)
    coach = roster_to_head_coach(ROSTER)
    attach_coaches([upcoming, final], {"2": coach})
    assert upcoming["home_coach"] == coach
    assert "away_coach" not in upcoming
    assert "home_coach" not in final


def test_saved_roster_coaches_reads_each_team_once(monkeypatch):
    monkeypatch.setattr(roster_coaches, "get_account_id", lambda: "000000000000")
    s3 = _FakeS3({"nba/roster/2.json": ROSTER})
    reader = SavedRosterCoaches(s3, "bucket", "nba")
    first, second = _scoreboard_event(), _scoreboard_event()
    reader.attach([first])
    reader.attach([second])
    assert first["home_coach"]["coach_id"] == "2232684"
    assert "away_coach" not in first
    assert second["home_coach"]["coach_id"] == "2232684"
    assert sorted(s3.reads) == ["nba/roster/2.json", "nba/roster/5.json"]


def test_unreadable_roster_never_raises(monkeypatch):
    monkeypatch.setattr(roster_coaches, "get_account_id", lambda: "000000000000")

    class _Broken:
        def get_object(self, **_):
            raise RuntimeError("boom")

    event = _scoreboard_event()
    SavedRosterCoaches(_Broken(), "bucket", "nhl").attach([event])
    assert "home_coach" not in event
