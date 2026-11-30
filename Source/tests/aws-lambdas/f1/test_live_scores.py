"""
Unit tests for aws-lambdas/f1/live-scores/live_scores.py -- the ESPN-
sourced live-timing cache, genuinely different from every other F1
module (Jolpica-sourced). Covers the two cross-provider joins (driver by
normalized name, event by calendar date) plus the refresh/caching logic.
"""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError

import live_scores

_NO_CACHE_YET = ClientError({"Error": {"Code": "NoSuchKey", "Message": "Not Found"}}, "GetObject")


def _field_event(event_id, event_date, participants, status="completed"):
    return {
        "event_key": f"SPORT#F1#EVENT#{event_id}", "event_id": event_id, "event_type": "field",
        "event_date": event_date, "status": status, "participants": participants,
    }


def _sprint_event(event_id, event_date, status="completed"):
    return {
        "event_key": f"SPORT#F1#EVENT#{event_id}", "event_id": event_id, "event_type": "sprint",
        "event_date": event_date, "status": status, "participants": [],
    }


def _espn_competitor(order, name, winner=False):
    return {"order": order, "winner": winner, "athlete": {"fullName": name, "displayName": name}}


def _espn_competition(competition_id, session_type, date, state, competitors):
    return {
        "id": competition_id, "type": {"abbreviation": session_type}, "date": date,
        "status": {"type": {"state": state, "name": f"STATUS_{state.upper()}"}},
        "competitors": competitors,
    }


def _espn_event(name, competitions):
    return {"name": name, "competitions": competitions}


class TestNormalizeName:
    def test_lowercases_and_strips_accents(self):
        assert live_scores._normalize_name("Nico Hülkenberg") == "nico hulkenberg"

    def test_matches_regardless_of_accent_presence(self):
        assert live_scores._normalize_name("Nico Hülkenberg") == live_scores._normalize_name("Nico Hulkenberg")

    def test_collapses_punctuation_and_whitespace(self):
        assert live_scores._normalize_name("  Max   Verstappen! ") == "max verstappen"


class TestCurrentRosterByName:
    def test_resolves_from_the_most_recently_completed_field_race(self):
        older = _field_event("2026-1", "2026-03-08", [{"entity_id": "driver_a"}])
        newer = _field_event("2026-2", "2026-03-15", [{"entity_id": "max_verstappen"}])
        storage = MagicMock()
        storage.get_all_events.return_value = [older, newer]
        storage.get_entity.return_value = {"name": "Max Verstappen"}

        lookup = live_scores._current_roster_by_name(storage, "f1")

        assert lookup == {"max verstappen": "max_verstappen"}

    def test_no_completed_field_race_returns_an_empty_lookup(self):
        storage = MagicMock()
        storage.get_all_events.return_value = []
        assert live_scores._current_roster_by_name(storage, "f1") == {}


class TestCurrentRosterByLastName:
    def test_keeps_a_last_name_unique_within_the_current_roster(self):
        roster_by_name = {"andrea kimi antonelli": "antonelli", "max verstappen": "max_verstappen"}
        assert live_scores._current_roster_by_last_name(roster_by_name) == {
            "antonelli": "antonelli", "verstappen": "max_verstappen",
        }

    def test_drops_a_last_name_shared_by_two_current_drivers(self):
        roster_by_name = {"mick schumacher": "mick_schumacher", "michael schumacher": "michael_schumacher"}
        assert live_scores._current_roster_by_last_name(roster_by_name) == {}


class TestEventIdsByDateAndType:
    def test_builds_from_both_completed_and_scheduled_events(self):
        completed = _field_event("2026-1", "2026-03-08", [])
        scheduled = _sprint_event("2026-5-sprint", "2026-05-24", status="scheduled")
        storage = MagicMock()
        storage.get_all_events.side_effect = lambda sport, status="completed": {
            "completed": [completed], "scheduled": [scheduled],
        }.get(status, [])

        lookup = live_scores._event_ids_by_date_and_type(storage, "f1")

        assert lookup[("2026-03-08", "field")] == "2026-1"
        assert lookup[("2026-05-24", "sprint")] == "2026-5-sprint"


class TestRaceNear:
    def test_asks_only_for_scheduled_events_around_the_date(self):
        storage = MagicMock()
        storage.get_all_events.return_value = [_field_event("2026-23", "2026-12-06", [], status="scheduled")]

        assert live_scores._race_near(storage, "f1", datetime(2026, 12, 6, 13, tzinfo=timezone.utc)) is True
        storage.get_all_events.assert_called_once_with(
            "f1", status="scheduled", since_date="2026-11-29", until_date="2026-12-07",
        )

    def test_nothing_in_the_window_skips_espn_and_the_cache(self):
        storage, s3, client = MagicMock(), MagicMock(), MagicMock()
        storage.get_all_events.return_value = []

        assert live_scores.refresh(storage, s3, "bucket", client, "f1", 2026) == {"polled": 0}
        client.get_scoreboard.assert_not_called()
        s3.put_object.assert_not_called()


@patch.object(live_scores, "_race_near", new=lambda storage, sport, now: True)
class TestRefresh:
    def _storage(self, roster_event, scheduled_events=()):
        """roster_event is the one already-COMPLETED field race
        _current_roster_by_name resolves names from. scheduled_events is
        whatever's still "scheduled" in OUR OWN Jolpica-sourced storage --
        the race a live ESPN poll is actually about is still "scheduled"
        on our own side (Jolpica has no live-timing at all, so it hasn't
        ingested real results for it yet), which is exactly why
        _event_ids_by_date_and_type checks BOTH statuses."""
        storage = MagicMock()

        def _get_all_events(sport, status="completed"):
            if status == "completed":
                return [roster_event]
            if status == "scheduled":
                return list(scheduled_events)
            return []
        storage.get_all_events.side_effect = _get_all_events
        storage.get_entity.return_value = {"name": "Max Verstappen"}
        return storage

    def test_empty_scoreboard_polls_nothing(self):
        storage = MagicMock()
        s3 = MagicMock()
        s3.get_object.side_effect = _NO_CACHE_YET
        client = MagicMock()
        client.get_scoreboard.return_value = {"events": []}

        result = live_scores.refresh(storage, s3, "bucket", client, "f1", 2026)

        assert result == {"polled": 0}

    def test_a_live_race_is_cached_keyed_by_our_own_event_id_with_matched_participants(self):
        roster_event = _field_event("2026-1", "2026-03-01", [{"entity_id": "max_verstappen"}])
        this_race = _field_event("2026-2", "2026-03-08", [], status="scheduled")
        storage = self._storage(roster_event, [this_race])

        s3 = MagicMock()
        s3.get_object.side_effect = _NO_CACHE_YET
        client = MagicMock()
        client.get_scoreboard.return_value = {"events": [
            _espn_event("Australian Grand Prix", [
                _espn_competition("999", "Race", "2026-03-08T04:00Z", "in", [_espn_competitor(1, "Max Verstappen", winner=True)]),
            ]),
        ]}

        result = live_scores.refresh(storage, s3, "bucket", client, "f1", 2026)

        assert result == {"polled": 1}
        cached_body = json.loads(s3.put_object.call_args.kwargs["Body"])
        entry = cached_body["events"]["2026-2"]
        assert entry["event_type"] == "field"
        assert entry["state"] == "in"
        assert entry["participants"]["max_verstappen"] == {"order": 1, "winner": True}

    def test_espns_shorter_display_name_still_matches_via_last_name(self):
        # Regression, confirmed live 2026-09-13: ESPN reported the race
        # winner as "Kimi Antonelli", never matching our own Jolpica-
        # sourced full name "Andrea Kimi Antonelli" -- the race's own
        # winner was missing from the leaderboard for the entire race.
        roster_event = _field_event("2026-1", "2026-03-01", [{"entity_id": "antonelli"}])
        this_race = _field_event("2026-2", "2026-03-08", [], status="scheduled")
        storage = self._storage(roster_event, [this_race])
        storage.get_entity.return_value = {"name": "Andrea Kimi Antonelli"}

        s3 = MagicMock()
        s3.get_object.side_effect = _NO_CACHE_YET
        client = MagicMock()
        client.get_scoreboard.return_value = {"events": [
            _espn_event("Spanish Grand Prix", [
                _espn_competition("999", "Race", "2026-03-08T04:00Z", "post", [_espn_competitor(1, "Kimi Antonelli", winner=True)]),
            ]),
        ]}

        result = live_scores.refresh(storage, s3, "bucket", client, "f1", 2026)

        assert result == {"polled": 1}
        cached_body = json.loads(s3.put_object.call_args.kwargs["Body"])
        assert cached_body["events"]["2026-2"]["participants"]["antonelli"] == {"order": 1, "winner": True}

    def test_an_unmatched_espn_competitor_name_is_skipped_not_a_crash(self):
        roster_event = _field_event("2026-1", "2026-03-01", [{"entity_id": "max_verstappen"}])
        this_race = _field_event("2026-2", "2026-03-08", [], status="scheduled")
        storage = self._storage(roster_event, [this_race])

        s3 = MagicMock()
        s3.get_object.side_effect = _NO_CACHE_YET
        client = MagicMock()
        client.get_scoreboard.return_value = {"events": [
            _espn_event("Australian Grand Prix", [
                _espn_competition("999", "Race", "2026-03-08T04:00Z", "in", [_espn_competitor(1, "Some Unknown Driver")]),
            ]),
        ]}

        result = live_scores.refresh(storage, s3, "bucket", client, "f1", 2026)

        cached_body = json.loads(s3.put_object.call_args.kwargs["Body"])
        assert cached_body["events"]["2026-2"]["participants"] == {}
        assert result == {"polled": 1}

    def test_a_practice_or_qualifying_session_is_never_cached_at_all(self):
        roster_event = _field_event("2026-1", "2026-03-01", [{"entity_id": "max_verstappen"}])
        storage = self._storage(roster_event)

        s3 = MagicMock()
        s3.get_object.side_effect = _NO_CACHE_YET
        client = MagicMock()
        client.get_scoreboard.return_value = {"events": [
            _espn_event("Australian Grand Prix", [
                _espn_competition("111", "FP1", "2026-03-06T04:00Z", "in", [_espn_competitor(1, "Max Verstappen")]),
                _espn_competition("222", "Qual", "2026-03-07T04:00Z", "in", [_espn_competitor(1, "Max Verstappen")]),
            ]),
        ]}

        result = live_scores.refresh(storage, s3, "bucket", client, "f1", 2026)

        assert result == {"polled": 0}

    def test_a_session_with_no_matching_stored_event_is_skipped(self):
        roster_event = _field_event("2026-1", "2026-03-01", [{"entity_id": "max_verstappen"}])
        storage = self._storage(roster_event)  # no event on 2026-03-08 at all

        s3 = MagicMock()
        s3.get_object.side_effect = _NO_CACHE_YET
        client = MagicMock()
        client.get_scoreboard.return_value = {"events": [
            _espn_event("Australian Grand Prix", [
                _espn_competition("999", "Race", "2026-03-08T04:00Z", "in", [_espn_competitor(1, "Max Verstappen")]),
            ]),
        ]}

        result = live_scores.refresh(storage, s3, "bucket", client, "f1", 2026)

        assert result == {"polled": 0}

    def test_a_just_finished_race_stays_cached_while_our_own_storage_is_still_scheduled(self):
        roster_event = _field_event("2026-1", "2026-03-01", [{"entity_id": "max_verstappen"}])
        this_race = _field_event("2026-2", "2026-03-08", [], status="scheduled")
        storage = self._storage(roster_event, [this_race])

        s3 = MagicMock()
        s3.get_object.side_effect = _NO_CACHE_YET
        client = MagicMock()
        client.get_scoreboard.return_value = {"events": [
            _espn_event("Australian Grand Prix", [
                _espn_competition("999", "Race", "2026-03-08T04:00Z", "post", [_espn_competitor(1, "Max Verstappen", winner=True)]),
            ]),
        ]}

        result = live_scores.refresh(storage, s3, "bucket", client, "f1", 2026)

        assert result == {"polled": 1}
        cached_body = json.loads(s3.put_object.call_args.kwargs["Body"])
        assert cached_body["events"]["2026-2"]["participants"]["max_verstappen"] == {"order": 1, "winner": True}

    def test_a_race_finished_long_ago_but_still_scheduled_on_our_own_side_stays_cached(self):
        # Regression: ingest only re-fetches Jolpica's real results once a
        # day, so a race that finished hours ago can easily still be
        # "scheduled" in our own storage well past any short fixed
        # post-race buffer -- previously that meant the live cache
        # (the only real signal the frontend had left) dropped the event
        # entirely, and the whole page reverted to looking like the race
        # -- and even qualifying -- hadn't happened yet.
        roster_event = _field_event("2026-1", "2026-03-01", [{"entity_id": "max_verstappen"}])
        this_race = _field_event("2026-2", "2026-03-08", [], status="scheduled")
        storage = self._storage(roster_event, [this_race])

        s3 = MagicMock()
        s3.get_object.side_effect = _NO_CACHE_YET  # no previous cache needed -- always re-derived from ESPN live
        client = MagicMock()
        client.get_scoreboard.return_value = {"events": [
            _espn_event("Australian Grand Prix", [
                _espn_competition("999", "Race", "2026-03-08T04:00Z", "post", [_espn_competitor(1, "Max Verstappen", winner=True)]),
            ]),
        ]}

        result = live_scores.refresh(storage, s3, "bucket", client, "f1", 2026)

        assert result == {"polled": 1}
        cached_body = json.loads(s3.put_object.call_args.kwargs["Body"])
        assert cached_body["events"]["2026-2"]["state"] == "post"

    def test_a_race_our_own_storage_has_already_completed_is_no_longer_cached(self):
        # Once ingest catches up (this event drops out of
        # get_all_events(status="scheduled") on its own), the frontend's
        # own real result takes over -- no need to keep serving ESPN's
        # copy through this cache any longer.
        roster_event = _field_event("2026-1", "2026-03-01", [{"entity_id": "max_verstappen"}])
        storage = self._storage(roster_event)  # this_race NOT in scheduled_events -- already completed on our side

        s3 = MagicMock()
        s3.get_object.side_effect = _NO_CACHE_YET
        client = MagicMock()
        client.get_scoreboard.return_value = {"events": [
            _espn_event("Australian Grand Prix", [
                _espn_competition("999", "Race", "2026-03-08T04:00Z", "post", [_espn_competitor(1, "Max Verstappen", winner=True)]),
            ]),
        ]}

        result = live_scores.refresh(storage, s3, "bucket", client, "f1", 2026)

        assert result == {"polled": 0}

    def test_a_not_yet_started_session_is_not_cached_even_though_our_own_side_is_still_scheduled(self):
        roster_event = _field_event("2026-1", "2026-03-01", [{"entity_id": "max_verstappen"}])
        this_race = _field_event("2026-2", "2026-03-08", [], status="scheduled")
        storage = self._storage(roster_event, [this_race])

        s3 = MagicMock()
        s3.get_object.side_effect = _NO_CACHE_YET
        client = MagicMock()
        client.get_scoreboard.return_value = {"events": [
            _espn_event("Australian Grand Prix", [
                _espn_competition("999", "Race", "2026-03-08T04:00Z", "pre", [_espn_competitor(None, "Max Verstappen")]),
            ]),
        ]}

        result = live_scores.refresh(storage, s3, "bucket", client, "f1", 2026)

        assert result == {"polled": 0}


class TestGetLiveScores:
    def test_no_cache_returns_empty_events(self):
        s3 = MagicMock()
        s3.get_object.side_effect = _NO_CACHE_YET
        assert live_scores.get_live_scores(s3, "bucket") == {"events": {}}

    def test_fresh_cache_returns_its_events(self):
        now = datetime.now(timezone.utc).isoformat()
        s3 = MagicMock()
        s3.get_object.return_value = {
            "Body": MagicMock(read=lambda: json.dumps({"fetched_at": now, "events": {"2026-2": {"state": "in"}}}).encode()),
        }
        assert live_scores.get_live_scores(s3, "bucket") == {"events": {"2026-2": {"state": "in"}}}

    def test_stale_cache_returns_empty_events(self):
        old = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        s3 = MagicMock()
        s3.get_object.return_value = {
            "Body": MagicMock(read=lambda: json.dumps({"fetched_at": old, "events": {"2026-2": {"state": "in"}}}).encode()),
        }
        assert live_scores.get_live_scores(s3, "bucket") == {"events": {}}


class TestLiveScoresEdgeCases:
    def test_a_competitor_with_no_name_is_skipped(self):
        competition = {"competitors": [{"athlete": {}}, {"athlete": {"fullName": "Max Verstappen"}, "order": 1}]}

        participants = live_scores._competition_participants(competition, {"max verstappen": "max_verstappen"}, {})

        assert list(participants) == ["max_verstappen"]

    def test_a_finished_session_already_stored_as_final_is_left_alone(self):
        competition = {"type": {"abbreviation": "Race"}, "date": "2026-03-08T05:00Z", "status": {"type": {"state": "post"}}}
        events_out = {}

        live_scores._apply_competition_state(
            competition, "Australian GP", {("2026-03-08", "field"): "2026-1"}, set(), {}, {}, events_out,
        )

        assert events_out == {}
