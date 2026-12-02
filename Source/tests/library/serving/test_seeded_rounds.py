"""Unit tests for bracket_simulation.seeded_rounds and
bracket_projection.apply_bracket_odds."""
from library.serving import bracket_projection
from library.serving.bracket_simulation import seeded_rounds, standard_seed_line


def _play(size, names):
    seeds = [f"s{n}" for n in range(1, size + 1)]
    played = []

    def play_round(name, pairs, home_advantage):
        played.append((name, [(sa, sb) for _, _, sa, sb in pairs], home_advantage))
        return {"round": name, "matchups": pairs}, [(a, sa) for a, _, sa, _ in pairs]

    rounds, champion = seeded_rounds(play_round, seeds, names, [50.0] + [0.0] * (len(names) - 1))
    return played, rounds, champion


def test_seed_line():
    assert standard_seed_line(8) == [1, 8, 4, 5, 2, 7, 3, 6]


def test_twelve_teams():
    played, rounds, champion = _play(12, ["First Round", "Quarterfinals", "Semifinals", "Final"])

    assert set(played[0][1]) == {(5, 12), (6, 11), (7, 10), (8, 9)}
    assert played[1][1] == [(1, 8), (4, 5), (2, 7), (3, 6)]
    assert played[2][1] == [(1, 4), (2, 3)]
    assert [advantage for _, _, advantage in played] == [50.0, 0.0, 0.0, 0.0]
    assert [len(r["matchups"]) for r in rounds] == [4, 4, 2, 1]
    assert champion == "s1"


def test_twenty_four_teams():
    played, _, _ = _play(24, ["First Round", "Second Round", "Quarterfinals", "Semifinals", "Final"])

    assert set(played[0][1]) == {(n, 33 - n) for n in range(9, 17)}
    assert set(played[1][1]) == {(n, 17 - n) for n in range(1, 9)}
    assert [len(pairs) for _, pairs, _ in played] == [8, 8, 4, 2, 1]


def test_bracket_odds_replace_the_standings_probabilities():
    standings = [{"team_id": "a", "title": 0.5, "in": 0.2}, {"team_id": "b", "title": 0.4, "in": 0.9}]
    bracket = {"round_odds": {"columns": ["Final", "Title"], "groups": {"g": [{"team_id": "a", "values": [0.9, 0.7]}]}}}

    bracket_projection.apply_bracket_odds(standings, bracket, {"Title": "title"}, "in")

    assert standings == [{"team_id": "a", "title": 0.7, "in": 1.0}, {"team_id": "b", "title": 0.0, "in": 0.0}]


def test_no_bracket_leaves_the_standings_alone():
    standings = [{"team_id": "a", "title": 0.5}]

    bracket_projection.apply_bracket_odds(standings, None, {"Title": "title"})

    assert standings == [{"team_id": "a", "title": 0.5}]
