"""
Unit tests for the season tab's CFP-bracket reconciliation
(season_projection._bracket_payload) -- a 3-state
design (projected/scheduled/final), adapted for NCAAFB's 12-team
topology and ranking-model-driven seeding. _bracket_payload's own
signature takes an estimator/model_card/teams.
"""
from unittest.mock import MagicMock, patch

import event_prediction
import season_projection
import season_simulation

# 12 teams, so all of them make a 12-team field.
TEAMS = [f"t{i}" for i in range(12)]
TEAM_CONFERENCE = {team_id: f"conf{i}" for i, team_id in enumerate(TEAMS)}


def _model_card() -> dict:
    return {"version": 1, "algorithm": "fake", "feature_columns": []}


def _postseason_event(event_key, season, home_id, away_id, *, status="scheduled",
                       home_score=None, away_score=None, event_id=None):
    participants = [
        {"entity_id": home_id, "role": "home", "result": None if home_score is None else {"score": home_score, "won": home_score > away_score}},
        {"entity_id": away_id, "role": "away", "result": None if away_score is None else {"score": away_score, "won": away_score > home_score}},
    ]
    return {
        "event_key": event_key, "event_id": event_id or event_key, "event_date": "2026-01-03",
        "season": season, "is_playoff_game": True, "week": 16,
        "status": status, "participants": participants,
    }


class TestBracketPayload:
    def test_returns_none_when_fewer_than_twelve_teams_are_tracked(self):
        result = season_projection._bracket_payload(
            MagicMock(), MagicMock(), MagicMock(),
            {"current_season": 2025, "wins": {}, "point_differential": {}, "current_ratings": {}, "team_conference": {}},
            MagicMock(), _model_card(), ["t0", "t1"], {},
        )

        assert result is None

    def test_returns_four_rounds_and_a_champion_when_fully_projected(self):
        storage = MagicMock()
        storage.get_all_events.return_value = []  # no real CFP games yet
        predictions_table = MagicMock()
        predictions_table.query.return_value = []
        season_inputs = {
            "current_season": 2025,
            "wins": {team_id: 10 for team_id in TEAMS},
            "losses": {team_id: 2 for team_id in TEAMS},
            "point_differential": {team_id: 0 for team_id in TEAMS},
            "current_ratings": {},
            "team_conference": TEAM_CONFERENCE,
            "title_games": {}, "real_current_rank": {}, "committee_rank": {},
            "remaining_games": [],  # regular season over -- seeds off real wins/losses above
        }

        with patch.object(season_projection, "_batch_score_teams", return_value={team_id: i for i, team_id in enumerate(TEAMS)}):
            result = season_projection._bracket_payload(
                storage, MagicMock(), predictions_table, season_inputs, MagicMock(), _model_card(), TEAMS, {},
            )

        assert [r["round"] for r in result["rounds"]] == ["First Round", "Quarterfinals", "Semifinals", "National Championship"]
        assert len(result["rounds"][0]["matchups"]) == 4
        assert result["champion"] in TEAMS

    def test_a_real_completed_cfp_game_is_reflected_in_the_bracket(self):
        # model_scores gives t0..t11 seeds 1-12 in order (lower score is
        # better -- see _batch_score_teams' own convention), so the Round
        # of 12's 5v12 slot is deterministically t4 vs t11.
        home_id, away_id = "t4", "t11"
        real_game = _postseason_event("E1", 2025, home_id, away_id, status="completed", home_score=24, away_score=20)
        storage = MagicMock()
        storage.get_all_events.side_effect = lambda sport, status: [real_game] if status == "completed" else []
        predictions_table = MagicMock()
        predictions_table.query.return_value = []
        season_inputs = {
            "current_season": 2025,
            "wins": {team_id: 10 for team_id in TEAMS},
            "losses": {team_id: 2 for team_id in TEAMS},
            "point_differential": {team_id: 0 for team_id in TEAMS},
            "current_ratings": {},
            "team_conference": TEAM_CONFERENCE,
            "title_games": {}, "real_current_rank": {}, "committee_rank": {},
            "remaining_games": [],  # regular season over -- seeds off real wins/losses above
        }

        with patch.object(season_projection, "_batch_score_teams", return_value={team_id: i for i, team_id in enumerate(TEAMS)}):
            result = season_projection._bracket_payload(
                storage, MagicMock(), predictions_table, season_inputs, MagicMock(), _model_card(), TEAMS, {},
            )

        round_of_12 = result["rounds"][0]["matchups"]
        real_matchup = next((m for m in round_of_12 if {m["team_a"], m["team_b"]} == {home_id, away_id}), None)
        assert real_matchup is not None
        assert real_matchup["status"] == "final"
        assert real_matchup["actual_winner"] == home_id

    def test_mid_season_seeds_off_the_simulation_projected_wins_not_todays_real_wins(self):
        # Every team is tied at 0 real wins (so today's real record alone
        # can't distinguish them), but the season simulation projects t0
        # to finish well ahead of everyone else -- with remaining_games
        # non-empty (season still in progress), _bracket_payload must seed
        # off THAT projection, not today's tied-at-0 real record.
        storage = MagicMock()
        storage.get_all_events.return_value = []
        predictions_table = MagicMock()
        predictions_table.query.return_value = []
        season_inputs = {
            "current_season": 2025,
            "wins": {team_id: 0 for team_id in TEAMS},
            "losses": {team_id: 0 for team_id in TEAMS},
            "point_differential": {team_id: 0 for team_id in TEAMS},
            "current_ratings": {},
            "team_conference": TEAM_CONFERENCE,
            "title_games": {}, "real_current_rank": {}, "committee_rank": {},
            "remaining_games": [("t0", "t1")],  # season still in progress
        }
        simulation = {
            team_id: {"projected_wins": 12 - i, "projected_losses": i}
            for i, team_id in enumerate(TEAMS)
        }

        captured = {}

        def fake_score_teams(estimator, model_card, teams, season_inputs, wins, losses, ratings):
            captured["wins"] = dict(wins)
            return {team_id: wins[team_id] for team_id in teams}  # higher wins -> higher (worse) score

        with patch.object(season_projection, "_batch_score_teams", side_effect=fake_score_teams):
            season_projection._bracket_payload(
                storage, MagicMock(), predictions_table, season_inputs, MagicMock(), _model_card(), TEAMS, simulation,
            )

        assert captured["wins"] == {team_id: simulation[team_id]["projected_wins"] for team_id in TEAMS}

    def test_once_no_games_are_left_the_field_is_seeded_by_the_committee(self):
        storage = MagicMock()
        storage.get_all_events.return_value = []
        predictions_table = MagicMock()
        predictions_table.query.return_value = []
        committee = {team_id: 12 - i for i, team_id in enumerate(TEAMS)}  # t11 first, t0 last
        season_inputs = {
            "current_season": 2025,
            "wins": {team_id: 10 for team_id in TEAMS},
            "losses": {team_id: 2 for team_id in TEAMS},
            "point_differential": {team_id: 0 for team_id in TEAMS},
            "current_ratings": {},
            "team_conference": TEAM_CONFERENCE,
            "title_games": {}, "real_current_rank": {}, "committee_rank": committee,
            "remaining_games": [],
        }

        with patch.object(season_projection, "_batch_score_teams", return_value={team_id: i for i, team_id in enumerate(TEAMS)}):
            result = season_projection._bracket_payload(
                storage, MagicMock(), predictions_table, season_inputs, MagicMock(), _model_card(), TEAMS, {},
            )

        seeds = {
            team: seed
            for round_ in result["rounds"] for m in round_["matchups"]
            for team, seed in ((m["team_a"], m["seed_a"]), (m["team_b"], m["seed_b"]))
        }
        assert seeds == committee


def _cfp_game(key, home, away, seeds, **kwargs):
    return {**_postseason_event(key, 2025, home, away, **kwargs), "home_seed": seeds[0], "away_seed": seeds[1]}


class TestRealField:
    FIRST_ROUND = [
        _cfp_game("R1", "t11", "t0", (5, 12), status="completed", home_score=30, away_score=10),
        _cfp_game("R2", "t10", "t1", (6, 11)), _cfp_game("R3", "t9", "t2", (7, 10)), _cfp_game("R4", "t8", "t3", (8, 9)),
    ]
    PROJECTED = TEAMS
    RANKS = {"t7": 1, "t6": 2, "t5": 3}

    def test_byes_come_from_the_poll_then_the_projection(self):
        assert season_projection._real_cfp_field(self.FIRST_ROUND, self.PROJECTED, self.RANKS) == [
            "t7", "t6", "t5", "t4", "t11", "t10", "t9", "t8", "t3", "t2", "t1", "t0",
        ]

    def test_the_bracket_fills_byes_from_the_committee_over_the_poll(self):
        storage = MagicMock()
        storage.get_all_events.side_effect = lambda sport, status: [e for e in self.FIRST_ROUND if e["status"] == status]
        season_inputs = {
            "current_season": 2025, "wins": {}, "losses": {}, "point_differential": {}, "current_ratings": {},
            "team_conference": TEAM_CONFERENCE, "remaining_games": [], "title_games": {},
            "real_current_rank": self.RANKS, "committee_rank": {"t5": 1, "t6": 2, "t7": 3},
        }

        with patch.object(season_projection, "_batch_score_teams", return_value={t: i for i, t in enumerate(TEAMS)}), \
             patch.object(season_projection.bracket_projection, "logged_home_probability", return_value=lambda event: None):
            bracket = season_projection._bracket_payload(
                storage, MagicMock(), MagicMock(), season_inputs, MagicMock(), _model_card(), TEAMS, {},
            )

        quarterfinals = bracket["rounds"][1]["matchups"]
        assert {m["team_a"]: m["seed_a"] for m in quarterfinals if m["seed_a"] <= 4} == {"t5": 1, "t6": 2, "t7": 3, "t4": 4}

    def test_a_quarterfinal_names_its_bye_seed(self):
        events = [*self.FIRST_ROUND, _cfp_game("Q1", "t4", "t11", (4, 5))]

        assert season_projection._real_cfp_field(events, self.PROJECTED, {})[3] == "t4"

    def test_none_until_the_first_round_is_set(self):
        assert season_projection._real_cfp_field(self.FIRST_ROUND[:3] + [], self.PROJECTED, self.RANKS) is None
        assert season_projection._real_cfp_field([], self.PROJECTED, self.RANKS) is None

    def test_a_twenty_four_team_field_is_read_from_its_seeds(self):
        teams = [f"x{n}" for n in range(1, 25)]
        events = [_cfp_game(f"R{n}", f"x{n}", f"x{33 - n}", (n, 33 - n)) for n in range(9, 17)]

        assert season_projection._real_cfp_field(events, teams, {}) == teams

    def test_the_bracket_uses_the_real_field_over_the_projection(self):
        storage = MagicMock()
        storage.get_all_events.side_effect = lambda sport, status: [e for e in self.FIRST_ROUND if e["status"] == status]
        season_inputs = {
            "current_season": 2025, "wins": {}, "losses": {}, "point_differential": {}, "current_ratings": {},
            "team_conference": TEAM_CONFERENCE, "remaining_games": [], "title_games": {}, "real_current_rank": self.RANKS, "committee_rank": {},
        }

        with patch.object(season_projection, "_batch_score_teams", return_value={t: i for i, t in enumerate(TEAMS)}), \
             patch.object(season_projection.bracket_projection, "logged_home_probability", return_value=lambda event: None):
            bracket = season_projection._bracket_payload(
                storage, MagicMock(), MagicMock(), season_inputs, MagicMock(), _model_card(), TEAMS, {},
            )

        assert bracket["real_field"] is True
        first = {frozenset((m["team_a"], m["team_b"])): m for m in bracket["rounds"][0]["matchups"]}
        assert first[frozenset(("t11", "t0"))]["actual_winner"] == "t11"
        assert frozenset(("t4", "t11")) in {frozenset((m["team_a"], m["team_b"])) for m in bracket["rounds"][1]["matchups"]}


class TestTitleGames:
    def test_the_winner_once_played_else_both_teams(self):
        def game(key, home, away, **kwargs):
            return {**_postseason_event(key, 2025, home, away, **kwargs), "conference_title_game": True}

        games = season_projection._title_games(
            [game("A", "t0", "t1", status="completed", home_score=10, away_score=20), game("B", "t2", "t3"), _postseason_event("C", 2025, "t4", "t5")],
            TEAM_CONFERENCE,
        )

        assert games == {"conf0": ("t1",), "conf2": ("t2", "t3")}
