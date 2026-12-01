"""
Unit tests for the Season tab's Monte Carlo simulation (regular season +
play-in + playoffs) and the NBA Cup (in-season tournament) simulation. No
AWS involved -- every function here is pure. Private helpers
(_seed_conference, _simulate_play_in, _simulate_bracket) are tested
directly with small custom setups, not only through simulate_season.
"""
import random

import pytest

import season_simulation


class TestSeedConference:
    def test_seeds_ordered_by_record_descending(self):
        wins = {"a": 10, "b": 8, "c": 3, "d": 9}

        seeds = season_simulation._seed_conference(["a", "b", "c", "d"], wins, {})

        assert seeds == ["a", "d", "b", "c"]

    def test_ties_broken_by_point_differential(self):
        wins = {"a": 10, "b": 10}
        point_differential = {"a": -5, "b": 20}

        seeds = season_simulation._seed_conference(["a", "b"], wins, point_differential)

        assert seeds == ["b", "a"]


class TestSimulatePlayIn:
    def test_returns_two_distinct_teams_from_the_four_seeds(self):
        ratings = {team: 1500 for team in ("s7", "s8", "s9", "s10")}
        rng = random.Random(42)

        final_7, final_8 = season_simulation._simulate_play_in("s7", "s8", "s9", "s10", ratings, 55, rng)

        assert final_7 != final_8
        assert {final_7, final_8} <= {"s7", "s8", "s9", "s10"}

    def test_seed_10_can_never_win_the_final_7_seed(self):
        # Seed 10 only ever plays in Game 2 (9v10) -- winning that game
        # sends them to Game 3 for the 8 seed, never Game 1's 7-seed slot.
        ratings = {"s7": 1000, "s8": 1000, "s9": 1000, "s10": 2200}  # s10 wildly favored
        rng = random.Random(1)

        results = [
            season_simulation._simulate_play_in("s7", "s8", "s9", "s10", ratings, 55, rng)
            for _ in range(200)
        ]

        assert all(final_7 != "s10" for final_7, _ in results)

    def test_a_much_stronger_seed_7_reaches_the_bracket_far_more_often(self):
        ratings = {"s7": 2200, "s8": 1500, "s9": 1500, "s10": 1500}
        rng = random.Random(3)

        seven_seed_count = sum(
            1 for _ in range(500)
            if season_simulation._simulate_play_in("s7", "s8", "s9", "s10", ratings, 55, rng)[0] == "s7"
        )

        assert seven_seed_count / 500 > 0.8


class TestSimulateBracket:
    def test_returns_one_of_the_eight_seeds(self):
        seeds = [f"s{i}" for i in range(1, 9)]
        ratings = {team: 1500 for team in seeds}

        champion = season_simulation._simulate_bracket(seeds, ratings, home_advantage=55, rng=random.Random(42))

        assert champion in seeds

    def test_a_much_stronger_top_seed_wins_far_more_often_than_a_coin_flip(self):
        seeds = [f"s{i}" for i in range(1, 9)]
        ratings = {"s1": 2200}  # everyone else defaults to DEFAULT_STARTING_RATING (1500)
        rng = random.Random(1)

        championships = sum(
            1 for _ in range(500)
            if season_simulation._simulate_bracket(seeds, ratings, home_advantage=55, rng=rng) == "s1"
        )

        # A generic 1-in-8 baseline is 12.5% -- a 700-point Elo edge should
        # push this dramatically higher.
        assert championships / 500 > 0.5


class TestSeriesWinProbability:
    def test_a_coinflip_series_from_scratch_is_a_coinflip(self):
        assert season_simulation.series_win_probability(0.5, 0, 0) == pytest.approx(0.5)

    def test_already_leading_four_is_a_certain_win_regardless_of_game_probability(self):
        assert season_simulation.series_win_probability(0.01, 4, 2) == 1.0

    def test_already_trailing_four_is_a_certain_loss_regardless_of_game_probability(self):
        assert season_simulation.series_win_probability(0.99, 2, 4) == 0.0

    def test_a_favorite_leading_the_series_has_higher_win_probability_than_starting_fresh(self):
        fresh = season_simulation.series_win_probability(0.6, 0, 0)
        leading = season_simulation.series_win_probability(0.6, 2, 1)
        assert leading > fresh

    def test_a_true_toss_up_series_is_more_certain_than_a_single_game(self):
        # Best-of-7 compounds a per-game edge -- even a small one (55%)
        # should be a much stronger series favorite than a single game.
        single_game = 0.55
        series = season_simulation.series_win_probability(single_game, 0, 0)
        assert series > single_game

    def test_symmetric_for_the_trailing_side(self):
        # P(A wins | A leads 3-2) should equal 1 - P(B wins | B trails 2-3)
        # -- i.e. plugging in B's own game probability and swapping the
        # win counts gives the complementary result.
        a_wins = season_simulation.series_win_probability(0.7, 3, 2)
        b_wins = season_simulation.series_win_probability(0.3, 2, 3)
        assert a_wins == pytest.approx(1 - b_wins)


class TestPredictedSeriesScore:
    def test_a_coinflip_series_from_scratch_predicts_the_longest_close_finish(self):
        # Counter-intuitive but correct: for a true coinflip (p=0.5), 4-2
        # and 4-3 are EACH more probable than 4-0 -- a longer series has
        # combinatorially more ways to reach that exact record (C(5,2)=10,
        # C(6,3)=20) than a sweep has (C(3,0)=1), and that multiplicity
        # advantage outweighs the shrinking p^4*(1-p)^k term through k=2,3
        # at p=0.5 specifically. 4-2/4-3 (and their mirror 2-4/3-4) are an
        # exact 4-way tie for the true maximum.
        assert season_simulation.predicted_series_score(0.5, 0, 0) in {(4, 2), (4, 3), (2, 4), (3, 4)}

    def test_a_big_favorite_is_predicted_to_sweep(self):
        assert season_simulation.predicted_series_score(0.95, 0, 0) == (4, 0)

    def test_already_leading_four_predicts_the_series_already_decided(self):
        assert season_simulation.predicted_series_score(0.5, 4, 2) == (4, 2)

    def test_a_live_in_progress_record_only_predicts_the_games_left_to_play(self):
        # Leading 3-1 with any positive game probability -- the predicted
        # final score's own trailing side can only be 1, 2, or 3 (the
        # already-played record is fixed, not re-predicted).
        predicted_a, predicted_b = season_simulation.predicted_series_score(0.6, 3, 1)
        assert predicted_a == 4
        assert predicted_b in {1, 2, 3}

    def test_symmetric_for_the_trailing_side(self):
        a_perspective = season_simulation.predicted_series_score(0.8, 0, 0)
        b_perspective = season_simulation.predicted_series_score(0.2, 0, 0)
        assert a_perspective == (b_perspective[1], b_perspective[0])


class TestProjectPlayIn:
    def test_seed_ten_can_never_win_the_final_seven_or_eight_seed(self):
        ratings = {team: 1500 for team in ("s7", "s8", "s9", "s10")}

        result = season_simulation.project_play_in("s7", "s8", "s9", "s10", ratings, home_advantage=55)

        assert result["final_7_seed"] != "s10"
        assert result["final_8_seed"] != "s10"

    def test_returns_three_games_and_no_rng_needed(self):
        ratings = {team: 1500 for team in ("s7", "s8", "s9", "s10")}

        first = season_simulation.project_play_in("s7", "s8", "s9", "s10", ratings, home_advantage=55)
        second = season_simulation.project_play_in("s7", "s8", "s9", "s10", ratings, home_advantage=55)

        assert len(first["games"]) == 3
        assert first == second

    def test_a_dominant_seven_seed_wins_the_final_seven_seed_outright(self):
        ratings = {"s7": 2200, "s8": 1500, "s9": 1500, "s10": 1500}

        result = season_simulation.project_play_in("s7", "s8", "s9", "s10", ratings, home_advantage=55)

        assert result["final_7_seed"] == "s7"

    def test_games_are_ordered_to_match_the_quarterfinal_they_feed(self):
        # The bracket UI lays Play-In games out top-to-bottom in list
        # order; Conference Quarterfinals' own (1v8) pair sits above
        # (2v7), so the game deciding the 8 seed must come first and the
        # 7v8 game (which decides the 7 seed) must come last.
        ratings = {team: 1500 for team in ("s7", "s8", "s9", "s10")}

        result = season_simulation.project_play_in("s7", "s8", "s9", "s10", ratings, home_advantage=55)

        assert result["games"][0]["predicted_winner"] == result["final_8_seed"]
        assert {result["games"][-1]["team_a"], result["games"][-1]["team_b"]} == {"s7", "s8"}
        assert result["games"][-1]["predicted_winner"] == result["final_7_seed"]


class TestProjectBracket:
    SEEDS = [f"s{i}" for i in range(1, 9)]

    def test_returns_three_rounds_with_the_right_matchup_counts(self):
        ratings = {team: 1500 for team in self.SEEDS}

        result = season_simulation.project_bracket(self.SEEDS, ratings, home_advantage=55)

        rounds = {r["round"]: r["matchups"] for r in result["rounds"]}
        assert len(rounds["Conference Quarterfinals"]) == 4
        assert len(rounds["Conference Semifinals"]) == 2
        assert len(rounds["Conference Finals"]) == 1
        assert result["champion"] in self.SEEDS

    def test_no_reseeding_first_round_pairs_are_fixed(self):
        ratings = {team: 1500 for team in self.SEEDS}

        result = season_simulation.project_bracket(self.SEEDS, ratings, home_advantage=55)

        first_round_pairs = {frozenset((m["team_a"], m["team_b"])) for m in result["rounds"][0]["matchups"]}
        assert first_round_pairs == {
            frozenset(("s1", "s8")), frozenset(("s4", "s5")), frozenset(("s3", "s6")), frozenset(("s2", "s7")),
        }

    def test_a_much_stronger_top_seed_is_favored_to_win_it_all(self):
        ratings = {"s1": 2200}

        result = season_simulation.project_bracket(self.SEEDS, ratings, home_advantage=55)

        assert result["champion"] == "s1"


class TestProjectConferenceBracket:
    def test_combines_play_in_and_bracket_into_five_rounds(self):
        direct_seeds = [f"s{i}" for i in range(1, 7)]
        ratings = {f"s{i}": 1500 for i in range(1, 11)}

        result = season_simulation.project_conference_bracket(
            direct_seeds, "s7", "s8", "s9", "s10", ratings, home_advantage=55,
        )

        assert [r["round"] for r in result["rounds"]] == [
            "Play-In", "Play-In Elimination", "Conference Quarterfinals", "Conference Semifinals", "Conference Finals",
        ]
        all_teams = {f"s{i}" for i in range(1, 11)}
        assert result["champion"] in all_teams

    def test_play_in_round_has_two_games_and_elimination_round_has_one(self):
        direct_seeds = [f"s{i}" for i in range(1, 7)]
        ratings = {f"s{i}": 1500 for i in range(1, 11)}

        result = season_simulation.project_conference_bracket(
            direct_seeds, "s7", "s8", "s9", "s10", ratings, home_advantage=55,
        )

        rounds = {r["round"]: r["matchups"] for r in result["rounds"]}
        assert len(rounds["Play-In"]) == 2
        assert len(rounds["Play-In Elimination"]) == 1
        # The elimination game's own participants are game 1's loser and
        # game 2's winner -- neither is a fresh seed_7-10 team id on its
        # own, both trace back to one of the first round's two games.
        game1, game2 = rounds["Play-In"]
        elimination = rounds["Play-In Elimination"][0]
        first_round_teams = {game1["team_a"], game1["team_b"], game2["team_a"], game2["team_b"]}
        assert elimination["team_a"] in first_round_teams
        assert elimination["team_b"] in first_round_teams


class TestProjectFinals:
    def test_home_court_goes_to_the_better_regular_season_record(self):
        ratings = {"a": 1500, "b": 1500}

        result = season_simulation.project_finals(
            "a", "b", wins={"a": 60, "b": 50}, point_differential={}, ratings=ratings, home_advantage=55,
        )

        assert result["team_a"] == "a"

    def test_point_differential_breaks_a_tied_record(self):
        ratings = {"a": 1500, "b": 1500}

        result = season_simulation.project_finals(
            "a", "b", wins={"a": 55, "b": 55}, point_differential={"a": -10, "b": 200},
            ratings=ratings, home_advantage=55,
        )

        assert result["team_a"] == "b"


class TestSimulateSeason:
    # Real ESPN team_ids from library.features.nba_teams.TEAM_DIVISIONS --
    # _teams_by_conference/_teams_by_division read the real table, so a
    # meaningful end-to-end test needs real ids to land in real
    # conferences/divisions. "13"=LAL, "12"=LAC -- both Western Pacific.
    STRONG_TEAM = "13"
    WEAK_TEAM = "12"

    def test_a_much_stronger_team_projects_more_wins_than_a_much_weaker_one(self):
        current_wins = {self.STRONG_TEAM: 5, self.WEAK_TEAM: 5}
        current_losses = {self.STRONG_TEAM: 0, self.WEAK_TEAM: 0}
        remaining_games = [(self.STRONG_TEAM, self.WEAK_TEAM), (self.WEAK_TEAM, self.STRONG_TEAM)]
        current_ratings = {self.STRONG_TEAM: 1900, self.WEAK_TEAM: 1300}

        result = season_simulation.simulate_season(
            current_wins, current_losses, {}, remaining_games, current_ratings,
            simulations=200, rng=random.Random(7),
        )

        assert result[self.STRONG_TEAM]["projected_wins"] > result[self.WEAK_TEAM]["projected_wins"]

    def test_projected_wins_and_losses_sum_to_games_played(self):
        current_wins = {self.STRONG_TEAM: 0, self.WEAK_TEAM: 0}
        current_losses = {self.STRONG_TEAM: 0, self.WEAK_TEAM: 0}
        remaining_games = [(self.STRONG_TEAM, self.WEAK_TEAM), (self.WEAK_TEAM, self.STRONG_TEAM)]
        current_ratings = {self.STRONG_TEAM: 1900, self.WEAK_TEAM: 1300}

        result = season_simulation.simulate_season(
            current_wins, current_losses, {}, remaining_games, current_ratings,
            simulations=200, rng=random.Random(7),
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
            simulations=50, rng=random.Random(3),
        )

        for team_projection in result.values():
            for key in (
                "division_winner_probability", "play_in_probability",
                "playoff_probability", "championship_probability",
            ):
                assert 0.0 <= team_projection[key] <= 1.0

    def test_a_dominant_team_makes_the_playoffs_almost_every_path_without_needing_the_play_in(self):
        # An extreme Elo edge over its entire conference should push a
        # team to a top-6 seed (direct bracket berth) almost every path --
        # playoff_probability high, play_in_probability near zero.
        current_wins = {self.STRONG_TEAM: 20, self.WEAK_TEAM: 0}
        current_losses = {self.STRONG_TEAM: 0, self.WEAK_TEAM: 20}
        current_ratings = {self.STRONG_TEAM: 2400, self.WEAK_TEAM: 1000}

        result = season_simulation.simulate_season(
            current_wins, current_losses, {}, [], current_ratings,
            simulations=100, rng=random.Random(11),
        )

        assert result[self.STRONG_TEAM]["playoff_probability"] > 0.9
        assert result[self.STRONG_TEAM]["play_in_probability"] < 0.1

    def test_same_seed_is_deterministic(self):
        current_wins = {self.STRONG_TEAM: 5, self.WEAK_TEAM: 5}
        current_losses = {self.STRONG_TEAM: 0, self.WEAK_TEAM: 0}
        remaining_games = [(self.STRONG_TEAM, self.WEAK_TEAM)]
        current_ratings = {self.STRONG_TEAM: 1600, self.WEAK_TEAM: 1500}

        first = season_simulation.simulate_season(
            current_wins, current_losses, {}, remaining_games, current_ratings,
            simulations=50, rng=random.Random(99),
        )
        second = season_simulation.simulate_season(
            current_wins, current_losses, {}, remaining_games, current_ratings,
            simulations=50, rng=random.Random(99),
        )

        assert first == second


class TestSimulateCup:
    def test_none_when_season_is_not_in_cup_groups(self):
        result = season_simulation.simulate_cup(2099, {}, {}, [], {}, simulations=10, rng=random.Random(1))
        assert result is None

    def test_none_when_season_is_none(self):
        result = season_simulation.simulate_cup(None, {}, {}, [], {}, simulations=10, rng=random.Random(1))
        assert result is None

    def test_returns_every_team_in_the_seasons_groups(self):
        result = season_simulation.simulate_cup(2026, {}, {}, [], {}, simulations=10, rng=random.Random(1))

        assert result is not None
        assert len(result) == 30

    def test_probabilities_are_fractions_between_zero_and_one(self):
        result = season_simulation.simulate_cup(2026, {}, {}, [], {}, simulations=50, rng=random.Random(2))

        for team_projection in result.values():
            for key in ("group_winner_probability", "knockout_probability", "cup_finalist_probability", "champion_probability"):
                assert 0.0 <= team_projection[key] <= 1.0

    def test_group_field_matches_nba_cup_groups(self):
        result = season_simulation.simulate_cup(2026, {}, {}, [], {}, simulations=10, rng=random.Random(1))

        assert result["2"]["group"] == "Eastern B"  # BOS

    def test_real_group_wins_losses_are_carried_through_untouched(self):
        result = season_simulation.simulate_cup(
            2026, cup_wins={"2": 4}, cup_losses={"2": 1}, remaining_cup_games=[], current_ratings={},
            simulations=10, rng=random.Random(1),
        )

        assert result["2"]["group_wins"] == 4
        assert result["2"]["group_losses"] == 1

    def test_a_dominant_team_wins_its_group_far_more_often_than_a_coin_flip(self):
        # BOS ("2") is in Eastern B alongside ORL/DET/PHI/BKN -- a huge
        # rating edge over the whole group should push group_winner_
        # probability well above a generic 1-in-5 baseline (20%).
        ratings = {"2": 2400}  # everyone else defaults to DEFAULT_STARTING_RATING
        remaining = [("2", "19"), ("8", "2"), ("2", "20"), ("17", "2")]  # BOS vs each groupmate once

        result = season_simulation.simulate_cup(
            2026, cup_wins={}, cup_losses={}, remaining_cup_games=remaining, current_ratings=ratings,
            simulations=300, rng=random.Random(5),
        )

        assert result["2"]["group_winner_probability"] > 0.5

    def test_an_unrecognized_team_id_in_remaining_games_is_skipped_defensively(self):
        remaining = [("2", "999")]  # "999" isn't a real franchise id

        result = season_simulation.simulate_cup(
            2026, cup_wins={}, cup_losses={}, remaining_cup_games=remaining, current_ratings={},
            simulations=10, rng=random.Random(1),
        )

        assert result is not None  # doesn't raise -- the bad pair is simply skipped


class TestProjectCupKnockoutField:
    def test_none_when_season_is_not_in_cup_groups(self):
        assert season_simulation.project_cup_knockout_field(2099, {}, {}, [], {}) is None

    def test_none_when_season_is_none(self):
        assert season_simulation.project_cup_knockout_field(None, {}, {}, [], {}) is None

    def test_three_group_winners_then_a_wildcard_per_conference(self):
        groups = season_simulation.CUP_GROUPS[2026]["Eastern"]
        winners = [team_ids[0] for team_ids in groups.values()]
        wildcard = list(groups.values())[0][1]
        cup_wins = {winners[0]: 4, winners[1]: 3, winners[2]: 2, wildcard: 3}

        fields = season_simulation.project_cup_knockout_field(2026, cup_wins, {}, [], {})

        assert set(fields) == {"Eastern", "Western"}
        assert fields["Eastern"] == [winners[0], winners[1], winners[2], wildcard]

    def test_remaining_group_games_count_toward_the_projected_record(self):
        group = list(season_simulation.CUP_GROUPS[2026]["Eastern"].values())[0]
        leader, chaser = group[0], group[1]
        cup_wins = {leader: 2, chaser: 1}
        remaining = [(chaser, group[2]), (chaser, group[3])]
        ratings = {chaser: 2400}

        fields = season_simulation.project_cup_knockout_field(2026, cup_wins, {}, remaining, ratings)

        assert fields["Eastern"][0] == chaser


class TestCupTiebreaks2026:
    """The 2026-27 Cup's real final group tables; ESPN's quarterfinals were
    BOS at DET, PHI at ATL, SA at DAL and MEM at POR."""

    WINS = {
        "28": 3, "8": 3, "19": 3, "17": 1, "15": 0, "20": 3, "14": 3, "5": 2, "11": 1, "18": 1,
        "1": 3, "2": 3, "4": 2, "27": 2, "30": 0, "6": 4, "7": 3, "10": 2, "21": 1, "26": 0,
        "29": 3, "16": 3, "25": 2, "12": 1, "3": 1, "24": 3, "22": 3, "13": 2, "9": 2, "23": 0,
    }
    HEAD_TO_HEAD = {("8", "19"), ("19", "28"), ("28", "8"), ("20", "14"), ("1", "2"), ("29", "16"), ("22", "24")}
    DIFFERENTIAL = {
        "8": 46, "28": 34, "19": -1, "20": 12, "14": 28, "1": 14, "2": 67,
        "6": 27, "7": 10, "29": 23, "16": 34, "22": 34, "24": 51,
    }

    def _losses(self):
        return {team: 4 - wins for team, wins in self.WINS.items()}

    def test_the_field_matches_the_real_one(self):
        fields = season_simulation.project_cup_knockout_field(
            2027, self.WINS, self._losses(), [], {}, head_to_head=self.HEAD_TO_HEAD, point_differential=self.DIFFERENTIAL,
        )

        assert fields == {"Eastern": ["8", "1", "20", "2"], "Western": ["6", "22", "29", "24"]}

    def test_the_simulation_settles_on_the_same_field(self):
        result = season_simulation.simulate_cup(
            2027, self.WINS, self._losses(), [], {}, simulations=5, rng=random.Random(1),
            head_to_head=self.HEAD_TO_HEAD, point_differential=self.DIFFERENTIAL,
        )

        assert {t for t, row in result.items() if row["knockout_probability"] == 1.0} == {"8", "1", "20", "2", "6", "22", "29", "24"}
        assert {t for t, row in result.items() if row["group_winner_probability"] == 1.0} == {"8", "1", "20", "6", "22", "29"}


def _play_to_favourite(fields, ratings):
    """Runs cup_bracket_topology once, the better-rated side always winning."""
    played = []

    def play_round(round_name, pairs, home_advantage=0.0):
        rows, advancing = [], []
        for a, b, seed_a, seed_b in pairs:
            winner = a if ratings.get(a, 1500) >= ratings.get(b, 1500) else b
            played.append((round_name, a, b, home_advantage))
            rows.append({"team_a": a, "team_b": b})
            advancing.append((winner, seed_a if winner == a else seed_b))
        return {"round": round_name, "matchups": rows}, advancing

    return season_simulation.cup_bracket_topology(fields, 0.3)(play_round), played


class TestCupBracketTopology:
    FIELDS = {"Eastern": ["e1", "e2", "e3", "e4"], "Western": ["w1", "w2", "w3", "w4"]}

    def test_rounds_per_conference_then_a_neutral_championship(self):
        bracket, played = _play_to_favourite(self.FIELDS, {"e4": 2000, "w1": 2100})

        for rounds in bracket["conferences"].values():
            assert [r["round"] for r in rounds] == ["Semifinals", "Conference Final"]
        assert [(a, b) for name, a, b, _ in played if name == "Semifinals"] == [
            ("e1", "e4"), ("e2", "e3"), ("w1", "w4"), ("w2", "w3"),
        ]
        assert bracket["champion"] == "w1"
        assert bracket["championship"] == {"team_a": "e4", "team_b": "w1"}

    def test_the_better_seed_hosts_the_conference_final(self):
        _, played = _play_to_favourite(self.FIELDS, {"e4": 2000})

        assert [(a, b) for name, a, b, _ in played if name == "Conference Final"] == [("e2", "e4"), ("w1", "w2")]

    def test_every_round_but_the_championship_has_a_home_side(self):
        _, played = _play_to_favourite(self.FIELDS, {})

        assert {name: edge for name, _, _, edge in played} == {
            "Semifinals": 0.3, "Conference Final": 0.3, "NBA Cup Championship": 0.0,
        }


class TestProjectLeaderboard:
    def test_projects_current_plus_per_game_times_remaining(self):
        result = season_simulation.project_leaderboard(
            current_totals={"p1": 800.0},
            per_game_projections={"p1": 25.0},
            games_remaining={"p1": 4},
            top_n=10,
        )

        assert result[0]["projected_total"] == pytest.approx(800.0 + 25.0 * 4)

    def test_sorted_descending_and_capped_at_top_n(self):
        current_totals = {"p1": 100.0, "p2": 900.0, "p3": 500.0}
        per_game_projections = {"p1": 0.0, "p2": 0.0, "p3": 0.0}
        games_remaining = {"p1": 0, "p2": 0, "p3": 0}

        result = season_simulation.project_leaderboard(
            current_totals, per_game_projections, games_remaining, top_n=2,
        )

        assert [row["entity_id"] for row in result] == ["p2", "p3"]

    def test_ranks_by_current_total_not_projected_end_of_season_value(self):
        # p_hot leads today; p_proj is projected to overtake by season's end.
        result = season_simulation.project_leaderboard(
            current_totals={"p_hot": 900.0, "p_proj": 500.0},
            per_game_projections={"p_hot": 10.0, "p_proj": 100.0},
            games_remaining={"p_hot": 5, "p_proj": 10},
            top_n=10,
        )

        assert [row["entity_id"] for row in result] == ["p_hot", "p_proj"]
        assert result[0]["projected_total"] < result[1]["projected_total"]

    def test_current_leader_outside_the_projected_top_n_is_still_included(self):
        current_totals = {"p_lead": 300.0, **{f"p{i}": 100.0 for i in range(5)}}
        per_game = {"p_lead": 0.0, **{f"p{i}": 50.0 for i in range(5)}}
        games_remaining = {"p_lead": 4, **{f"p{i}": 4 for i in range(5)}}

        result = season_simulation.project_leaderboard(current_totals, per_game, games_remaining, top_n=2)

        assert result[0]["entity_id"] == "p_lead"

    def test_with_no_current_stats_yet_ties_break_on_projected_total(self):
        result = season_simulation.project_leaderboard(
            current_totals={"a": 0.0, "b": 0.0},
            per_game_projections={"a": 5.0, "b": 9.0},
            games_remaining={"a": 17, "b": 17},
            top_n=10,
        )

        assert [row["entity_id"] for row in result] == ["b", "a"]

    def test_missing_projection_or_games_remaining_defaults_to_no_growth(self):
        result = season_simulation.project_leaderboard(
            current_totals={"p1": 100.0}, per_game_projections={}, games_remaining={}, top_n=10,
        )

        assert result[0]["projected_total"] == 100.0


class TestSimulateFinalsHomeCourt:
    class _AlwaysHome:
        def random(self):
            return 0.0  # every coin flip/game goes to the home side

    def test_the_better_regular_season_record_hosts(self):
        champions = [("east", 60, 300), ("west", 55, 400)]

        assert season_simulation._simulate_finals(champions, {}, 0.0, self._AlwaysHome()) == "east"
        assert season_simulation._simulate_finals(champions[::-1], {}, 0.0, self._AlwaysHome()) == "east"

    def test_point_differential_breaks_a_tied_record(self):
        champions = [("east", 58, 100), ("west", 58, 250)]

        assert season_simulation._simulate_finals(champions, {}, 0.0, self._AlwaysHome()) == "west"


def test_simulates_on_the_sports_own_elo_scale():
    from library.features.elo import params_for

    assert season_simulation.DEFAULT_HOME_ADVANTAGE == params_for("nba").home_advantage
    assert season_simulation.DEFAULT_K_FACTOR == params_for("nba").k_factor
