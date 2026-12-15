"""
Edge cases for season_projection: malformed/partial events are skipped
rather than crashing the weekly projection, per-player feature failures
drop only that player, and each optional payload section fails on its own.
"""
from unittest.mock import MagicMock, patch

import live_features
import season_projection
import season_simulation

from library.serving import model_loader

_NO_SIDES = {"event_key": "X", "event_id": "X", "season": 2026, "season_type": 3, "status": "completed", "participants": []}


def _game(event_key, home_id, away_id, home_score, away_score, status="completed", season_type=2):
    return {
        "event_key": event_key, "event_id": event_key, "event_date": "2026-01-01", "season": 2026,
        "season_type": season_type, "status": status,
        "participants": [
            {"entity_id": home_id, "role": "home", "result": {"score": home_score}},
            {"entity_id": away_id, "role": "away", "result": {"score": away_score}},
        ],
    }


class TestCompletedGameRecords:
    def test_skips_events_missing_a_side_or_a_score(self):
        unscored = _game("E2", "a", "b", None, 100)
        wins, losses, point_differential, _, _ = season_projection._completed_game_records(
            [_NO_SIDES, unscored, _game("E1", "a", "b", 110, 100)],
        )

        assert wins == {"a": 1, "b": 0}
        assert losses == {"a": 0, "b": 1}
        assert point_differential == {"a": 10, "b": -10}


class TestCupGroupTiebreaks:
    def test_only_scored_group_play_games_count(self):
        note = season_projection.CUP_GROUP_PLAY_NOTE
        head_to_head, point_differential = season_projection._cup_group_tiebreaks([
            {**_game("E1", "a", "b", 110, 100), "tournament_note": note},
            {**_game("E2", "b", "a", 90, 97), "tournament_note": note},
            {**_game("E3", "a", "c", None, 100), "tournament_note": note},
            {**_NO_SIDES, "tournament_note": note},
            _game("E4", "c", "a", 120, 80),
        ])

        assert head_to_head == {("a", "b")}
        assert point_differential == {"a": 17, "b": -17}


class TestRemainingGameInputs:
    def test_skips_scheduled_events_missing_a_side(self):
        remaining, _, team_next_event = season_projection._remaining_game_inputs(
            [{**_NO_SIDES, "status": "scheduled"}, _game("S1", "a", "b", None, None, status="scheduled")],
        )

        assert remaining == [("a", "b")]
        assert team_next_event == {"a": "S1", "b": "S1"}


class TestRealPostseasonLookups:
    def _storage(self):
        storage = MagicMock()
        storage.get_all_events.side_effect = lambda sport, status: (
            [_NO_SIDES, _game("P1", "a", "b", 100, 90, season_type=3)] if status == "completed" else []
        )
        return storage

    def test_postseason_games_missing_a_side_are_left_out(self):
        events = season_projection.bracket_projection.real_postseason_events(
            self._storage(), "nba", 2026, lambda e: e.get("season_type") in season_projection.POSTSEASON_TYPES,
        )
        real = season_projection.RealPostseason(events, lambda event: None)
        assert real.record("a", "b") == (1, 0)


class TestFillRemainingFeatureRows:
    def test_keeps_only_players_whose_live_features_built(self):
        season_inputs = {"team_next_event": {"T1": "E-next"}, "current_ratings": {}}
        player_team = {"ok": "T1", "missing-event": "T1", "boom": "T1", "no-team-game": "T2"}

        def _build(_storage, _sport, _event_key, entity_id, **_kwargs):
            if entity_id == "missing-event":
                raise live_features.EventNotFoundError("gone")
            if entity_id == "boom":
                raise RuntimeError("bad row")
            return {"entity_id": entity_id}

        cache: dict = {}
        with patch.object(live_features, "build_live_player_features", side_effect=_build):
            season_projection._fill_remaining_feature_rows(
                MagicMock(), season_inputs, player_team, cache, set(player_team),
            )

        assert cache == {"ok": {"entity_id": "ok"}}


class TestProjectStatLeaderboard:
    def test_no_promoted_model_ranks_on_current_totals_alone(self):
        storage = MagicMock()
        storage.get_entity.return_value = {"name": "Player One"}
        stat = season_projection.PLAYER_PROP_STATS[0]

        with patch.object(season_projection.event_prediction, "get_cached_model", side_effect=model_loader.NoPromotedModelError("none")), \
             patch.object(model_loader, "predict") as predict:
            top = season_projection._project_stat_leaderboard(
                storage, MagicMock(), {}, {"games_remaining": {"T1": 5}}, stat, {"p1"},
                {stat: {"p1": 42.0}}, {"p1": {"f": 1}}, {"p1": "T1"},
            )

        predict.assert_not_called()
        assert top[0]["entity_id"] == "p1"
        assert top[0]["name"] == "Player One"


class TestLoggedProbabilityComputeFailure:
    def test_a_failed_live_prediction_falls_back_to_none_instead_of_raising(self):
        event = _game("E1", "a", "b", None, None, status="scheduled", season_type=3)
        predictions_table = MagicMock()
        predictions_table.query.return_value = []
        lookup = season_projection.bracket_projection.logged_home_probability(
            season_projection.event_prediction, MagicMock(), MagicMock(), predictions_table, season_projection.logger,
        )

        with patch.object(season_projection.event_prediction, "compute_and_cache_event", side_effect=RuntimeError("boom")):
            assert lookup(event) is None


class TestBuildSeasonProjectionSectionFailures:
    def test_cup_bracket_and_bracket_failures_each_fall_back_to_none(self):
        season_inputs = {"current_season": 2026, "wins": {}, "losses": {}, "point_differential": {}, "remaining_games": [], "current_ratings": {}}
        with patch.object(season_projection, "_season_standings_inputs", return_value=season_inputs), \
             patch.object(season_simulation, "simulate_season", return_value={}), \
             patch.object(season_projection, "enrich_team_standings", side_effect=lambda storage, sport, rows: rows), \
             patch.object(season_projection, "_cup_payload", return_value={"groups": {}}), \
             patch.object(season_projection, "_cup_bracket_payload", side_effect=RuntimeError("boom")), \
             patch.object(season_projection, "_leaderboards", return_value={}), \
             patch.object(season_projection, "_bracket_payload", side_effect=RuntimeError("boom")):
            result = season_projection.build_season_projection(MagicMock(), MagicMock(), MagicMock())

        assert result["cup"] == {"groups": {}}
        assert result["cup_bracket"] is None
        assert result["leaderboards"] == {}
        assert result["bracket"] is None


def _playoff(key, home, away, season_type, note="", home_score=None, away_score=None, date="2026-04-18"):
    status = "completed" if home_score is not None else "scheduled"
    return {**_game(key, home, away, home_score, away_score, status=status, season_type=season_type), "tournament_note": note, "event_date": date}


class TestRealSeeds:
    TEAMS = [f"s{n}" for n in range(1, 11)]
    PLAY_IN = [
        _playoff("P1", "s8", "s7", 5, "NBA Play-In - East - 7th Place vs 8th Place", 90, 100, "2026-04-14"),
        _playoff("P2", "s10", "s9", 5, "NBA Play-In - East - 9th Place vs 10th Place", 100, 90, "2026-04-14"),
        _playoff("P3", "s8", "s10", 5, "NBA Play-In - East - 8th Seed Game", 100, 90, "2026-04-16"),
    ]
    # 3 and 4 swapped from the projection; s7 (the real 8) won its way to the 7 seed.
    SERIES = [_playoff(f"S{h}", f"s{h}", f"s{v}", 3) for h, v in ((1, 8), (2, 7), (3, 5), (4, 6))]

    def test_play_in_headlines_give_seeds_seven_to_ten(self):
        assert season_projection._real_seeds(self.TEAMS, self.PLAY_IN, set(self.TEAMS))[6:] == ["s8", "s7", "s10", "s9"]

    def test_first_round_series_give_the_top_six(self):
        seeds = season_projection._real_seeds(self.TEAMS, self.PLAY_IN + self.SERIES, set(self.TEAMS))

        assert seeds == ["s1", "s2", "s3", "s4", "s6", "s5", "s8", "s7", "s10", "s9"]

    def test_the_second_round_settles_which_series_is_three_and_four(self):
        second_round = _playoff("T1", "s1", "s3", 3, date="2026-05-04")

        seeds = season_projection._real_seeds(self.TEAMS, [*self.PLAY_IN, *self.SERIES, second_round], set(self.TEAMS))

        assert seeds[:6] == ["s1", "s2", "s4", "s3", "s5", "s6"]

    def test_the_projection_stands_before_any_real_game(self):
        assert season_projection._real_seeds(self.TEAMS, [], set(self.TEAMS)) == self.TEAMS

    def test_only_this_conferences_games_count(self):
        assert season_projection._real_seeds(self.TEAMS, self.PLAY_IN, {"x"}) == self.TEAMS


class TestRegularSeasonOnly:
    def test_postseason_and_the_cup_final_stay_out_of_the_standings(self):
        games = [
            _game("E1", "a", "b", 110, 100, season_type=2),
            _game("E2", "b", "a", 110, 100, season_type=3),
            {**_game("E3", "b", "a", 110, 100, season_type=2), "tournament_note": "NBA Cup Championship"},
        ]

        assert [e["event_key"] for e in games if season_projection._is_regular_season_game(e)] == ["E1"]

    def test_head_to_head_breaks_a_tie_before_point_differential(self):
        head_to_head = season_projection._head_to_head([_game("E1", "a", "b", 110, 100), _game("E2", "a", "b", None, 1)])

        assert season_projection.season_simulation._seed_conference(["b", "a"], {"a": 50, "b": 50}, {"b": 300}, head_to_head) == ["a", "b"]
