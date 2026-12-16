"""
Unit tests for the NCAAFB Season tab's Monte Carlo simulation and
leaderboard projection. No AWS involved -- every function here is pure.
Private helpers (_group_by_conference, _conference_champion,
_select_cfp_field, _simulate_cfp_bracket) are tested directly with small
custom conference setups.
"""
import random

import pytest
import season_simulation


class TestGroupByConference:
    def test_groups_teams_by_their_conference(self):
        team_conference = {"a": "X", "b": "Y", "c": "X"}

        result = season_simulation._group_by_conference(team_conference)

        assert result == {"X": ["a", "c"], "Y": ["b"]}

    def test_a_falsy_conference_is_excluded(self):
        team_conference = {"a": "X", "b": None, "c": ""}

        result = season_simulation._group_by_conference(team_conference)

        assert result == {"X": ["a"]}


class TestConferenceChampion:
    def test_best_record_wins(self):
        assert season_simulation._conference_champion(["a", "b"], {"a": 10, "b": 4}, {}) == "a"

    def test_ties_broken_by_point_differential(self):
        members = ["a", "b"]
        wins = {"a": 10, "b": 10}
        point_differential = {"a": -5, "b": 20}

        assert season_simulation._conference_champion(members, wins, point_differential) == "b"


class TestCfpFormat:
    def test_twelve_teams_through_2026_then_twenty_four(self):
        sizes = {season: season_simulation.cfp_format(season).size for season in (None, 2024, 2026, 2027, 2031)}

        assert sizes == {None: 12, 2024: 12, 2026: 12, 2027: 24, 2031: 24}

    def test_byes_and_campus_rounds(self):
        twelve, twenty_four = season_simulation.TWELVE_TEAMS, season_simulation.TWENTY_FOUR_TEAMS

        assert (twelve.byes, twenty_four.byes) == (4, 8)
        assert twelve.home_advantages(55) == [55, 0.0, 0.0, 0.0]
        assert twenty_four.home_advantages(55) == [55, 55, 0.0, 0.0, 0.0]


class TestConferenceChampionTitleGame:
    def test_a_played_title_game_decides_it(self):
        assert season_simulation._conference_champion(["a", "b", "c"], {"a": 12, "b": 9}, {}, ("b",)) == "b"

    def test_before_it_is_played_only_its_two_teams_count(self):
        assert season_simulation._conference_champion(["a", "b", "c"], {"a": 12, "b": 9, "c": 8}, {}, ("b", "c")) == "b"


class TestSelectCfpField:
    # Ranked t1..t30; power-conference champions t2, t5, t9 and t20, the best
    # other-conference team t18, Notre Dame (87) ranked 11th.
    SCORES = {("87" if n == 11 else f"t{n}"): n for n in range(1, 31)}
    CONFERENCE = {team: "SEC" for team in SCORES} | {"t18": "American", "t25": "Mountain West", "87": "FBS Independents"}
    CHAMPIONS = {"SEC": "t2", "Big Ten": "t5", "ACC": "t9", "Big 12": "t20", "American": "t25"}

    def _field(self, scores=None, fmt=season_simulation.TWELVE_TEAMS):
        return season_simulation._select_cfp_field(scores or self.SCORES, self.CHAMPIONS, self.CONFERENCE, fmt)

    def test_seeded_straight_from_the_ranking_with_guaranteed_teams_at_the_back(self):
        assert self._field() == ["t1", "t2", "t3", "t4", "t5", "t6", "t7", "t8", "t9", "87", "t18", "t20"]

    def test_a_champion_gets_no_bye_for_being_one(self):
        assert self._field()[:4] == ["t1", "t2", "t3", "t4"]

    def test_notre_dame_outside_the_top_twelve_is_not_guaranteed(self):
        scores = {**self.SCORES, "87": 13.5}

        assert "87" not in self._field(scores)

    def test_twenty_four_teams(self):
        field = self._field(fmt=season_simulation.TWENTY_FOUR_TEAMS)

        assert field == sorted(self.SCORES, key=self.SCORES.get)[:24]

    def test_the_best_other_conference_team_need_not_be_a_champion(self):
        assert "t18" in self._field()
        assert "t25" not in self._field()


class TestSimulateCfpBracket:
    SEEDS = [f"s{n}" for n in range(1, 13)]

    def test_returns_one_of_the_twelve_seeds(self):
        ratings = {team: 1500 for team in self.SEEDS}

        champion = season_simulation._simulate_cfp_bracket(self.SEEDS, ratings, home_advantage=55, rng=random.Random(42))

        assert champion in self.SEEDS

    def test_a_much_stronger_top_seed_wins_far_more_often_than_a_naive_baseline(self):
        ratings = {"s1": 2200}  # everyone else defaults to DEFAULT_STARTING_RATING (1500)
        rng = random.Random(1)

        championships = sum(
            1 for _ in range(300)
            if season_simulation._simulate_cfp_bracket(self.SEEDS, ratings, home_advantage=55, rng=rng) == "s1"
        )

        # A generic 1-in-12 baseline is ~8% -- a 700-point Elo edge (plus
        # a bye) should push this dramatically higher.
        assert championships / 300 > 0.35


    def test_a_twenty_four_team_field(self):
        seeds = [f"s{n}" for n in range(1, 25)]

        champion = season_simulation._simulate_cfp_bracket(
            seeds, {"s24": 4000}, home_advantage=55, rng=random.Random(1), fmt=season_simulation.TWENTY_FOUR_TEAMS,
        )

        assert champion == "s24"


class TestSimulateSeason:
    TEAMS = [f"t{i}" for i in range(12)]
    TEAM_CONFERENCE = {team: f"C{i // 4}" for i, team in enumerate(TEAMS)}
    STRONG_TEAM = "t0"
    WEAK_TEAM = "t1"

    @staticmethod
    def _score_teams(wins, losses, ratings):
        # More wins -> a lower (better) score, so the CFP-field machinery
        # has something meaningful to sort by without depending on a real
        # model in these pure-function tests.
        return {team: -wins.get(team, 0) for team in TestSimulateSeason.TEAMS}

    def test_a_much_stronger_team_projects_more_wins_than_a_much_weaker_one(self):
        current_wins = {self.STRONG_TEAM: 5, self.WEAK_TEAM: 5}
        current_losses = {self.STRONG_TEAM: 0, self.WEAK_TEAM: 0}
        remaining_games = [(self.STRONG_TEAM, self.WEAK_TEAM), (self.WEAK_TEAM, self.STRONG_TEAM)]
        current_ratings = {self.STRONG_TEAM: 1900, self.WEAK_TEAM: 1300}

        result = season_simulation.simulate_season(
            current_wins, current_losses, {}, remaining_games, current_ratings,
            self.TEAM_CONFERENCE, self._score_teams, simulations=200, rng=random.Random(7),
        )

        assert result[self.STRONG_TEAM]["projected_wins"] > result[self.WEAK_TEAM]["projected_wins"]

    def test_projected_wins_and_losses_sum_to_games_played(self):
        current_wins = {self.STRONG_TEAM: 0, self.WEAK_TEAM: 0}
        current_losses = {self.STRONG_TEAM: 0, self.WEAK_TEAM: 0}
        remaining_games = [(self.STRONG_TEAM, self.WEAK_TEAM), (self.WEAK_TEAM, self.STRONG_TEAM)]
        current_ratings = {self.STRONG_TEAM: 1900, self.WEAK_TEAM: 1300}

        result = season_simulation.simulate_season(
            current_wins, current_losses, {}, remaining_games, current_ratings,
            self.TEAM_CONFERENCE, self._score_teams, simulations=200, rng=random.Random(7),
        )

        for team_id in (self.STRONG_TEAM, self.WEAK_TEAM):
            total = result[team_id]["projected_wins"] + result[team_id]["projected_losses"]
            assert total == pytest.approx(2.0)

    def test_probabilities_are_fractions_between_zero_and_one(self):
        current_wins = {self.STRONG_TEAM: 5, self.WEAK_TEAM: 5}
        current_losses = {self.STRONG_TEAM: 0, self.WEAK_TEAM: 0}
        remaining_games = [(self.STRONG_TEAM, self.WEAK_TEAM)]
        current_ratings = {self.STRONG_TEAM: 1600, self.WEAK_TEAM: 1500}

        result = season_simulation.simulate_season(
            current_wins, current_losses, {}, remaining_games, current_ratings,
            self.TEAM_CONFERENCE, self._score_teams, simulations=50, rng=random.Random(3),
        )

        for team_projection in result.values():
            for key in ("conference_champion_probability", "bowl_probability", "playoff_probability", "championship_probability"):
                assert 0.0 <= team_projection[key] <= 1.0

    def test_a_team_already_past_the_bowl_bar_with_no_games_left_is_certain(self):
        current_wins = {team: 6 for team in self.TEAMS}
        current_losses = {team: 0 for team in self.TEAMS}
        current_ratings = {team: 1500 for team in self.TEAMS}

        result = season_simulation.simulate_season(
            current_wins, current_losses, {}, [], current_ratings,
            self.TEAM_CONFERENCE, self._score_teams, simulations=10, rng=random.Random(1),
        )

        assert result[self.STRONG_TEAM]["bowl_probability"] == 1.0

    def test_a_team_short_of_the_bowl_bar_with_no_games_left_is_zero(self):
        current_wins = {team: 2 for team in self.TEAMS}
        current_losses = {team: 4 for team in self.TEAMS}
        current_ratings = {team: 1500 for team in self.TEAMS}

        result = season_simulation.simulate_season(
            current_wins, current_losses, {}, [], current_ratings,
            self.TEAM_CONFERENCE, self._score_teams, simulations=10, rng=random.Random(1),
        )

        assert result[self.STRONG_TEAM]["bowl_probability"] == 0.0

    def test_same_seed_is_deterministic(self):
        current_wins = {self.STRONG_TEAM: 5, self.WEAK_TEAM: 5}
        current_losses = {self.STRONG_TEAM: 0, self.WEAK_TEAM: 0}
        remaining_games = [(self.STRONG_TEAM, self.WEAK_TEAM)]
        current_ratings = {self.STRONG_TEAM: 1600, self.WEAK_TEAM: 1500}

        first = season_simulation.simulate_season(
            current_wins, current_losses, {}, remaining_games, current_ratings,
            self.TEAM_CONFERENCE, self._score_teams, simulations=50, rng=random.Random(99),
        )
        second = season_simulation.simulate_season(
            current_wins, current_losses, {}, remaining_games, current_ratings,
            self.TEAM_CONFERENCE, self._score_teams, simulations=50, rng=random.Random(99),
        )

        assert first == second

    def test_a_game_against_an_untracked_team_is_skipped_not_a_crash(self):
        # "fcs" has no entry in TEAM_CONFERENCE -- a remaining_games
        # pairing like this should never reach here in production; this
        # is the defensive guard in case one does.
        current_wins = {self.STRONG_TEAM: 5}
        current_losses = {self.STRONG_TEAM: 0}
        remaining_games = [(self.STRONG_TEAM, "fcs")]
        current_ratings = {self.STRONG_TEAM: 1600}

        result = season_simulation.simulate_season(
            current_wins, current_losses, {}, remaining_games, current_ratings,
            self.TEAM_CONFERENCE, self._score_teams, simulations=10, rng=random.Random(1),
        )

        assert result[self.STRONG_TEAM]["projected_wins"] == pytest.approx(5.0)
