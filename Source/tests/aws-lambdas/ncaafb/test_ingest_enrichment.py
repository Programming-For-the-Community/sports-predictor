"""
Unit tests for aws-lambdas/ncaafb/ingest/enrichment.py -- enrich_games'
overall best-effort wiring only. The coach/rank school-name lookup
builders and coach cache it delegates to are covered by
tests/library/storage/test_ncaafb_coach_cache.py; venue_indoor itself is
covered by tests/library/storage/test_ncaafb_team_cache.py.

The ncaafb_ingest module (which pulls in its sibling enrichment.py via a
plain sys.path entry) is registered in sys.modules by conftest.py.
"""
from unittest.mock import MagicMock, patch

import pytest
from enrichment import enrich_games


def _coach(first, last, school, year, wins, losses, ties=0, hire_year=None):
    return {
        "firstName": first, "lastName": last,
        "hireDate": f"{hire_year}-01-15" if hire_year else None,
        "seasons": [{"school": school, "year": year, "wins": wins, "losses": losses, "ties": ties}],
    }


class TestEnrichGames:
    @pytest.fixture(autouse=True)
    def save_season_rankings(self):
        with patch("enrichment.save_season_rankings") as save:
            yield save

    def _teams(self):
        return [
            {"id": "2", "school": "Georgia", "conference": "SEC", "location": {"dome": False}},
            {"id": "52", "school": "Alabama", "conference": "SEC", "location": {"dome": False}},
        ]

    def test_attaches_coach_and_rank_by_resolving_school_via_teams(self):
        games = [{"id": "1", "homeId": "2", "awayId": "52"}]
        mock_client = MagicMock()
        mock_client.get_rankings.return_value = [{"week": 4, "polls": [
            {"poll": "AP Top 25", "ranks": [{"school": "Georgia", "rank": 1}]},
        ]}]
        mock_s3 = MagicMock()

        with patch("enrichment.attach_venue_indoor"), \
             patch("enrichment.get_cached_teams", return_value=self._teams()), \
             patch("enrichment.get_cached_coaches", return_value=[
                 _coach("Kirby", "Smart", "Georgia", 2025, 11, 1, hire_year=2016),
             ]):
            enrich_games(games, 2025, 4, mock_client, mock_s3, "bucket")

        assert games[0]["home_coach"]["coach_name"] == "Kirby Smart"
        assert games[0]["home_current_rank"] == 1
        assert games[0]["away_coach"] is None
        assert games[0]["away_current_rank"] is None

    def test_a_completed_game_gets_no_coach_but_keeps_its_rank(self):
        # Today's coach record includes the game's own result.
        games = [{"id": "1", "homeId": "2", "awayId": "52", "completed": True}]
        mock_client = MagicMock()
        mock_client.get_rankings.return_value = [{"week": 4, "polls": [
            {"poll": "AP Top 25", "ranks": [{"school": "Georgia", "rank": 1}]},
        ]}]

        with patch("enrichment.attach_venue_indoor"),              patch("enrichment.get_cached_teams", return_value=self._teams()),              patch("enrichment.get_cached_coaches", return_value=[_coach("Kirby", "Smart", "Georgia", 2025, 11, 1)]):
            enrich_games(games, 2025, 4, mock_client, MagicMock(), "bucket")

        assert "home_coach" not in games[0]
        assert games[0]["home_current_rank"] == 1

    def test_coach_fetch_failure_omits_coach_fields_without_raising(self):
        games = [{"id": "1", "homeId": "2", "awayId": "52"}]
        mock_client = MagicMock()
        mock_client.get_rankings.return_value = []
        mock_s3 = MagicMock()

        with patch("enrichment.attach_venue_indoor"), \
             patch("enrichment.get_cached_teams", return_value=self._teams()), \
             patch("enrichment.get_cached_coaches", side_effect=Exception("CFBD timeout")):
            enrich_games(games, 2025, 4, mock_client, mock_s3, "bucket")  # must not raise

        assert games[0]["home_coach"] is None
        assert games[0]["away_coach"] is None

    def test_teams_fetch_failure_omits_coach_and_rank_fields_without_raising(self):
        games = [{"id": "1", "homeId": "2", "awayId": "52"}]
        mock_client = MagicMock()
        mock_client.get_rankings.return_value = [{"week": 4, "polls": [
            {"poll": "AP Top 25", "ranks": [{"school": "Georgia", "rank": 1}]},
        ]}]

        with patch("enrichment.attach_venue_indoor"), \
             patch("enrichment.get_cached_teams", side_effect=Exception("CFBD timeout")), \
             patch("enrichment.get_cached_coaches", return_value=[
                 _coach("Kirby", "Smart", "Georgia", 2025, 11, 1, hire_year=2016),
             ]):
            enrich_games(games, 2025, 4, mock_client, MagicMock(), "bucket")  # must not raise

        # With no team->school mapping, neither side's coach or rank can be resolved.
        assert games[0]["home_coach"] is None
        assert games[0]["home_current_rank"] is None

    def test_rankings_fetch_failure_omits_rank_fields_without_raising(self):
        games = [{"id": "1", "homeId": "2", "awayId": "52"}]
        mock_client = MagicMock()
        mock_client.get_rankings.side_effect = Exception("CFBD timeout")
        mock_s3 = MagicMock()

        with patch("enrichment.attach_venue_indoor"), \
             patch("enrichment.get_cached_teams", return_value=self._teams()), \
             patch("enrichment.get_cached_coaches", return_value=[]):
            enrich_games(games, 2025, 4, mock_client, mock_s3, "bucket")  # must not raise

        assert games[0]["home_current_rank"] is None
        assert games[0]["away_current_rank"] is None

    def test_one_season_wide_rankings_call_saved_whole_with_ap_ranks_from_the_given_week(self, save_season_rankings):
        games = [{"id": "1", "homeId": "2", "awayId": "52"}]
        rankings = [
            {"week": 6, "polls": [{"poll": "AP Top 25", "ranks": [{"school": "Georgia", "rank": 3}]}]},
            {"week": 7, "polls": [
                {"poll": "Playoff Committee Rankings", "ranks": [{"school": "Alabama", "rank": 1, "teamId": 52}]},
                {"poll": "AP Top 25", "ranks": [{"school": "Georgia", "rank": 2}]},
            ]},
        ]
        mock_client = MagicMock()
        mock_client.get_rankings.return_value = rankings
        mock_s3 = MagicMock()

        with patch("enrichment.attach_venue_indoor"), \
             patch("enrichment.get_cached_teams", return_value=self._teams()), \
             patch("enrichment.get_cached_coaches", return_value=[]):
            enrich_games(games, 2025, 7, mock_client, mock_s3, "bucket")

        mock_client.get_rankings.assert_called_once_with(2025)
        save_season_rankings.assert_called_once_with(mock_s3, "bucket", 2025, rankings)
        assert games[0]["home_current_rank"] == 2
        assert games[0]["away_current_rank"] is None

    def test_no_ap_rank_for_a_week_the_poll_has_not_reached(self):
        games = [{"id": "1", "homeId": "2", "awayId": "52"}]
        mock_client = MagicMock()
        mock_client.get_rankings.return_value = [{"week": 4, "polls": [
            {"poll": "AP Top 25", "ranks": [{"school": "Georgia", "rank": 1}]},
        ]}]

        with patch("enrichment.attach_venue_indoor"), \
             patch("enrichment.get_cached_teams", return_value=self._teams()), \
             patch("enrichment.get_cached_coaches", return_value=[]):
            enrich_games(games, 2025, 5, mock_client, MagicMock(), "bucket")

        assert games[0]["home_current_rank"] is None

    def test_a_rankings_save_failure_still_attaches_ranks(self, save_season_rankings):
        games = [{"id": "1", "homeId": "2", "awayId": "52"}]
        mock_client = MagicMock()
        mock_client.get_rankings.return_value = [{"week": 4, "polls": [
            {"poll": "AP Top 25", "ranks": [{"school": "Georgia", "rank": 1}]},
        ]}]
        save_season_rankings.side_effect = Exception("S3 down")

        with patch("enrichment.attach_venue_indoor"), \
             patch("enrichment.get_cached_teams", return_value=self._teams()), \
             patch("enrichment.get_cached_coaches", return_value=[]):
            enrich_games(games, 2025, 4, mock_client, MagicMock(), "bucket")  # must not raise

        assert games[0]["home_current_rank"] == 1

    def test_nothing_saved_when_the_rankings_fetch_fails(self, save_season_rankings):
        mock_client = MagicMock()
        mock_client.get_rankings.side_effect = Exception("CFBD timeout")

        with patch("enrichment.attach_venue_indoor"), \
             patch("enrichment.get_cached_teams", return_value=self._teams()), \
             patch("enrichment.get_cached_coaches", return_value=[]):
            enrich_games([{"id": "1", "homeId": "2", "awayId": "52"}], 2025, 4, mock_client, MagicMock(), "bucket")

        save_season_rankings.assert_not_called()

    def test_venue_indoor_fetch_failure_does_not_block_coach_rank_enrichment(self):
        games = [{"id": "1", "homeId": "2", "awayId": "52"}]
        mock_client = MagicMock()
        mock_client.get_rankings.return_value = [{"week": 4, "polls": [
            {"poll": "AP Top 25", "ranks": [{"school": "Georgia", "rank": 1}]},
        ]}]
        mock_s3 = MagicMock()

        with patch("enrichment.attach_venue_indoor", side_effect=Exception("CFBD timeout")), \
             patch("enrichment.get_cached_teams", return_value=self._teams()), \
             patch("enrichment.get_cached_coaches", return_value=[
                 _coach("Kirby", "Smart", "Georgia", 2025, 11, 1, hire_year=2016),
             ]):
            enrich_games(games, 2025, 4, mock_client, mock_s3, "bucket")  # must not raise

        assert games[0]["home_current_rank"] == 1
