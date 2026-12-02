"""Unit tests for library/serving/ncaambb_tournaments.py -- real conference
tournament and March Madness brackets read from events."""
import pytest

from library.serving import ncaambb_tournaments as tournaments


def _game(note, date, home="-1", away="-2", seeds=(None, None)):
    return {
        "tournament_note": note, "kickoff_time": date, "status": "scheduled", "home_seed": seeds[0], "away_seed": seeds[1],
        "participants": [{"entity_id": home, "role": "home"}, {"entity_id": away, "role": "away"}],
    }


def _conference(*rounds):
    """rounds: (label, [(home, away) or None, ...]) in order, one day each."""
    return [
        _game(f"SEC Tournament - {label}", f"2027-03-{10 + day}", *(teams or ("-1", "-2")))
        for day, (label, games) in enumerate(rounds) for teams in games
    ]


def _play(tree, seed_order, winner=lambda a, b: a):
    played = []

    def play_round(name, pairs, home_advantage):
        played.append((name, [(a, b) for a, b, _, _ in pairs], home_advantage))
        winners = [(winner(a, b), seed_a if winner(a, b) == a else seed_b) for a, b, seed_a, seed_b in pairs]
        return {"round": name, "matchups": pairs}, winners

    _, champion = tree.play(play_round, {t: i + 1 for i, t in enumerate(seed_order)}, 50.0)
    return played, champion


SEEDS = [f"s{n}" for n in range(1, 16)]


class TestConferenceTree:
    # The ACC/SEC-style shape: 15 teams, double byes for the top four.
    SHAPE = (("1st Round", [None] * 3), ("2nd Round", [None] * 4), ("Quarterfinal", [None] * 4), ("Semifinal", [None] * 2), ("Final", [None]))

    def test_byes_follow_the_number_of_games_in_each_round(self):
        played, champion = _play(tournaments.conference_tree(_conference(*self.SHAPE), SEEDS), SEEDS)

        rounds = {name: pairs for name, pairs, _ in played}
        assert set(rounds["1st Round"]) == {("s10", "s15"), ("s11", "s14"), ("s12", "s13")}
        assert set(rounds["2nd Round"]) == {("s5", "s12"), ("s6", "s11"), ("s7", "s10"), ("s8", "s9")}
        assert set(rounds["Quarterfinals"]) == {("s1", "s8"), ("s2", "s7"), ("s3", "s6"), ("s4", "s5")}
        assert set(rounds["Semifinals"]) == {("s1", "s4"), ("s2", "s3")}
        assert champion == "s1"

    def test_only_the_first_round_has_a_home_side(self):
        played, _ = _play(tournaments.conference_tree(_conference(*self.SHAPE), SEEDS), SEEDS)

        assert [advantage for _, _, advantage in played] == [50.0, 0.0, 0.0, 0.0, 0.0]

    def test_real_meetings_replace_the_seeded_ones(self):
        shape = (("Quarterfinal", [("s1", "s5"), ("s2", "s8"), None, None]), ("Semifinal", [None] * 2), ("Final", [None]))

        played, _ = _play(tournaments.conference_tree(_conference(*shape), SEEDS[:8]), SEEDS[:8])

        assert set(played[0][1]) == {("s1", "s5"), ("s2", "s8"), ("s3", "s7"), ("s4", "s6")}

    def test_a_team_whose_first_game_is_later_is_not_put_in_an_earlier_one(self):
        shape = (("1st Round", [None]), ("Semifinal", [("s3", "-2"), None]), ("Final", [None]))

        played, _ = _play(tournaments.conference_tree(_conference(*shape), SEEDS[:5]), SEEDS[:5])

        assert played[0][1] == [("s4", "s5")]

    def test_a_winner_can_sit_out_a_round(self):
        # Horizon League: one 2nd-round game, the other 1st-round winners go straight to the semifinals.
        shape = (
            ("1st Round", [("s1", "s8"), ("s2", "s7"), ("s3", "s6"), ("s4", "s5")]), ("2nd Round", [("s3", "s4")]),
            ("Semifinal", [("s1", "s3")]), ("Final", [None]),
        )
        played, _ = _play(tournaments.conference_tree(_conference(*shape), SEEDS[:8]), SEEDS[:8])

        rounds = {name: pairs for name, pairs, _ in played}
        assert rounds["2nd Round"] == [("s3", "s4")]
        assert rounds["Semifinals"] == [("s1", "s3")]
        assert rounds["Championship"] == [("s1", "s2")]

    @pytest.mark.parametrize("rounds", [
        (),
        (("1st Round", [None] * 4),),  # later rounds not on the schedule yet
        (("Semifinal", [None] * 2), ("Final", [None] * 2)),
        (("Quarterfinal", [None] * 16), ("Final", [None])),  # more places than teams
    ])
    def test_no_tree_without_one_whole_bracket(self, rounds):
        assert tournaments.conference_tree(_conference(*rounds), SEEDS[:4]) is None

    def test_games_that_contradict_the_shape_give_no_tree(self):
        shape = (("Semifinal", [("s1", "s2"), ("s3", "s4")]), ("Final", [("s5", "s6")]))

        assert tournaments.conference_tree(_conference(*shape), SEEDS[:6]) is None


REGIONS = ["East", "Midwest", "South", "West"]
NOTE = "NCAA Men's Basketball Championship - "


def _field_events(first_four=True):
    events = [
        _game(f"{NOTE}{region} Region - 1st Round", "2027-03-18", f"{region}{seed}", f"{region}{17 - seed}", (seed, 17 - seed))
        for region in REGIONS for seed in range(1, 9)
    ]
    if first_four:
        events.append(_game(f"{NOTE}South Region - First Four", "2027-03-16", "South11", "Extra", (11, 11)))
    return events


def _is_team(team):
    return not team.startswith("-")


class TestMarchMadnessRound:
    @pytest.mark.parametrize("note, expected", [
        (f"{NOTE}West Region - First Four", ("West", "First Four")),
        ("Men's Basketball Championship - East Region - Sweet 16", ("East", "Sweet 16")),
        (f"{NOTE}Final Four", (None, "Final Four")),
        ("NIT - First Round", None),
        (None, None),
    ])
    def test_region_and_round(self, note, expected):
        assert tournaments.march_madness_round({"tournament_note": note}) == expected


class TestMarchMadnessField:
    def test_every_seed_by_region_with_first_four_pairs(self):
        field = tournaments.march_madness_field(_field_events(), REGIONS, [], _is_team)

        assert field.regions["East"][16] == ("East16",)
        assert field.regions["South"][11] == ("South11", "Extra")
        assert field.region_order == REGIONS

    def test_a_first_four_pair_fills_a_place_whose_winner_is_not_known(self):
        events = [e for e in _field_events() if "South11" not in {p["entity_id"] for p in e["participants"]} or "First Four" in e["tournament_note"]]
        events.append(_game(f"{NOTE}South Region - 1st Round", "2027-03-18", "South6", "-2", (6, None)))

        field = tournaments.march_madness_field(events, REGIONS, [], _is_team)

        assert field.regions["South"][6] == ("South6",)
        assert field.regions["South"][11] == ("South11", "Extra")

    def test_none_until_every_place_is_known(self):
        assert tournaments.march_madness_field(_field_events()[1:], REGIONS, [], _is_team) is None

    def test_a_real_final_four_game_sets_the_region_pairs(self):
        events = [*_field_events(), _game(f"{NOTE}Final Four", "2027-04-03", "West1", "Midwest2", (1, 2))]

        assert tournaments.march_madness_field(events, REGIONS, [("East", "West")], _is_team).region_order == ["Midwest", "West", "East", "South"]

    def test_the_announced_pairs_are_used_before_then(self):
        field = tournaments.march_madness_field(_field_events(), REGIONS, [("South", "East")], _is_team)

        assert field.region_order == ["East", "South", "Midwest", "West"]
