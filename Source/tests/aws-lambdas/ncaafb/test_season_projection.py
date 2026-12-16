"""
Unit tests for the NCAAFB inference Lambda's scheduled season-projection
path: season_projection._season_standings_inputs (wins/losses/ties/point
differential/conference/Elo derivation from stored events) and the
EventBridge-triggered ScheduledSeasonProjection handler branch that runs
season_simulation.simulate_season and writes the result to S3.
_season_standings_inputs also derives each team's conference (no static
division table), and the ScheduledSeasonProjection branch loads the real
national-ranking model before simulate_season can even be called.

The ncaafb_predict module is registered in sys.modules by conftest.py,
whose _reset_ncaafb_singletons fixture (autouse) resets
ncaafb_predict._storage/_model_bucket/_predictions_table before and after
every test here.
"""
from unittest.mock import MagicMock, patch

import ncaafb_predict
import season_projection
import season_simulation

from library.serving import model_loader


def _completed_event(event_key, season, home_id, away_id, home_score, away_score, *,
                      event_id=None, event_date="2025-09-14", season_type="regular", week=1,
                      home_conference="Big Ten", away_conference="SEC"):
    return {
        "event_key": event_key, "event_id": event_id or event_key, "event_date": event_date,
        "season": season, "season_type": season_type, "week": week, "status": "completed",
        "home_conference": home_conference, "away_conference": away_conference,
        "participants": [
            {"entity_id": home_id, "role": "home", "result": {"score": home_score, "won": home_score > away_score}},
            {"entity_id": away_id, "role": "away", "result": {"score": away_score, "won": away_score > home_score}},
        ],
    }


def _scheduled_event(event_key, season, event_date, home_id, away_id, *,
                      event_id=None, season_type="regular", week=1,
                      home_conference="Big Ten", away_conference="SEC"):
    return {
        "event_key": event_key, "event_id": event_id or event_key, "event_date": event_date,
        "season": season, "season_type": season_type, "week": week, "status": "scheduled",
        "home_conference": home_conference, "away_conference": away_conference,
        "participants": [
            {"entity_id": home_id, "role": "home", "result": None},
            {"entity_id": away_id, "role": "away", "result": None},
        ],
    }


def _raw_bucket(rankings: list[dict] | None = None) -> MagicMock:
    bucket = MagicMock()
    bucket.get_json_or_none.return_value = rankings
    return bucket


def _committee_week(week: int, ranks: dict[str, int]) -> dict:
    return {"week": week, "polls": [
        {"poll": "AP Top 25", "ranks": [{"teamId": 999, "rank": 1}]},
        {"poll": "Playoff Committee Rankings", "ranks": [{"teamId": int(t), "rank": r} for t, r in ranks.items()]},
    ]}


def _model_card(version: int) -> dict:
    return {"version": version, "algorithm": "fake", "feature_columns": []}


class TestSeasonStandingsInputs:
    def test_derives_wins_losses_and_point_differential_from_completed_events(self):
        storage = MagicMock()
        storage.get_all_events.side_effect = lambda sport, status: {
            "completed": [_completed_event("E1", 2025, "12", "24", 27, 20)],
            "scheduled": [],
        }[status]

        inputs = season_projection._season_standings_inputs(storage)

        assert inputs["wins"]["12"] == 1
        assert inputs["losses"]["24"] == 1
        assert inputs["point_differential"]["12"] == 7
        assert inputs["point_differential"]["24"] == -7

    def test_a_tie_counts_toward_neither_teams_wins_or_losses(self):
        storage = MagicMock()
        storage.get_all_events.side_effect = lambda sport, status: {
            "completed": [_completed_event("E1", 2025, "12", "24", 20, 20)],
            "scheduled": [],
        }[status]

        inputs = season_projection._season_standings_inputs(storage)

        assert inputs["ties"]["12"] == 1
        assert inputs["ties"]["24"] == 1
        assert inputs["wins"].get("12", 0) == 0
        assert inputs["losses"].get("12", 0) == 0

    def test_current_season_is_the_max_season_across_both_statuses(self):
        storage = MagicMock()
        storage.get_all_events.side_effect = lambda sport, status: {
            "completed": [_completed_event("E1", 2024, "12", "24", 27, 20)],
            "scheduled": [_scheduled_event("E2", 2025, "2025-09-21", "12", "7")],
        }[status]

        inputs = season_projection._season_standings_inputs(storage)

        assert inputs["current_season"] == 2025
        # The 2024 completed game shouldn't leak into this season's record.
        assert inputs["wins"] == {}

    def test_team_conference_comes_from_each_events_own_conference_fields(self):
        storage = MagicMock()
        storage.get_all_events.side_effect = lambda sport, status: {
            "completed": [_completed_event("E1", 2025, "12", "24", 27, 20, home_conference="Big Ten", away_conference="SEC")],
            "scheduled": [],
        }[status]

        inputs = season_projection._season_standings_inputs(storage)

        assert inputs["team_conference"]["12"] == "Big Ten"
        assert inputs["team_conference"]["24"] == "SEC"

    def test_remaining_games_excludes_a_pairing_missing_a_conference(self):
        # "7" (away) has no conference -- an FCS buy game, excluded from
        # the walk-forward simulation entirely rather than simulated
        # against a meaningless default rating.
        storage = MagicMock()
        storage.get_all_events.side_effect = lambda sport, status: {
            "completed": [],
            "scheduled": [_scheduled_event("E1", 2025, "2025-09-21", "12", "7", away_conference=None)],
        }[status]

        inputs = season_projection._season_standings_inputs(storage)

        assert inputs["remaining_games"] == []
        # team_next_event still reflects the real schedule regardless.
        assert inputs["team_next_event"]["12"] == "E1"

    def test_remaining_games_and_team_next_event_reflect_chronological_order(self):
        storage = MagicMock()
        storage.get_all_events.side_effect = lambda sport, status: {
            "completed": [],
            "scheduled": [
                _scheduled_event("E2", 2025, "2025-09-28", "12", "25"),
                _scheduled_event("E1", 2025, "2025-09-21", "12", "7"),
            ],
        }[status]

        inputs = season_projection._season_standings_inputs(storage)

        assert inputs["remaining_games"] == [("12", "7"), ("12", "25")]
        assert inputs["team_next_event"]["12"] == "E1"  # earliest game, not insertion order
        assert inputs["games_remaining"]["12"] == 2


class TestModelRankings:
    def test_ranks_teams_by_ascending_score_lower_is_better(self):
        season_inputs = {
            "wins": {"a": 5, "b": 5, "c": 5}, "losses": {"a": 0, "b": 0, "c": 0},
            "current_ratings": {"a": 1500.0, "b": 1500.0, "c": 1500.0},
            "avg_points_scored": {}, "avg_points_allowed": {}, "win_streak": {}, "strength_of_schedule": {},
        }
        with patch.object(season_projection, "_batch_score_teams", return_value={"a": 2.0, "b": 0.5, "c": 1.0}):
            rankings = season_projection._model_rankings(MagicMock(), _model_card(1), ["a", "b", "c"], season_inputs)

        assert rankings == {"b": 1, "c": 2, "a": 3}


class TestRealCurrentRanks:
    def test_uses_the_most_recently_dated_ranked_event_per_team(self):
        events = [
            _completed_event("E1", 2025, "12", "24", 27, 20, event_date="2025-09-14"),
            _completed_event("E2", 2025, "12", "36", 30, 10, event_date="2025-09-21"),
        ]
        events[0]["home_current_rank"] = 8
        events[1]["home_current_rank"] = 5

        assert season_projection._real_current_ranks(events) == {"12": 5}

    def test_an_unranked_teams_events_never_carry_a_rank_field(self):
        events = [_completed_event("E1", 2025, "12", "24", 27, 20)]

        assert season_projection._real_current_ranks(events) == {}

    def test_a_scheduled_event_can_carry_the_latest_known_rank(self):
        completed = _completed_event("E1", 2025, "12", "24", 27, 20, event_date="2025-09-14")
        completed["away_current_rank"] = 9
        scheduled = _scheduled_event("E2", 2025, "2025-09-21", "24", "36")
        scheduled["home_current_rank"] = 7

        assert season_projection._real_current_ranks([completed, scheduled]) == {"24": 7}


class TestScheduledSeasonProjection:
    """GET /ncaafb/season is served from predict-read/handler.py, not
    here -- this Lambda instead computes the projection on Terraform/
    scheduler-ncaafb-season-projection.tf's weekly direct EventBridge
    Scheduler invoke and writes it to S3."""

    # 12 teams across 3 conferences -- season_simulation.simulate_season
    # requires >= CFP_FIELD_SIZE (12) tracked teams before it'll even
    # attempt a CFP field, same guard build_season_projection itself
    # checks before bothering to load the ranking model at all.
    TWELVE_TEAM_EVENTS = [
        _completed_event(f"E{i}", 2025, f"t{2*i}", f"t{2*i+1}", 27, 20, home_conference=f"C{i % 3}", away_conference=f"C{(i + 1) % 3}")
        for i in range(6)
    ]

    def test_writes_the_season_projection_to_s3_under_the_expected_key(self, monkeypatch):
        storage = MagicMock()
        monkeypatch.setattr(ncaafb_predict, "_storage", storage)
        model_bucket = MagicMock()
        monkeypatch.setattr(ncaafb_predict, "_model_bucket", model_bucket)
        predictions_table = MagicMock()
        monkeypatch.setattr(ncaafb_predict, "_predictions_table", predictions_table)
        monkeypatch.setattr(ncaafb_predict, "_raw_bucket", _raw_bucket())
        predictions_table.query.return_value = []
        storage.get_all_events.side_effect = lambda sport, status: {
            "completed": [_completed_event("E1", 2025, "12", "24", 27, 20)],
            "scheduled": [],
        }[status]

        with patch.object(season_simulation, "simulate_season", return_value={}):
            response = ncaafb_predict.lambda_handler({"detail-type": "ScheduledSeasonProjection"}, None)

        assert response == {"status": "ok"}
        model_bucket.put_json.assert_called_once()
        key, body = model_bucket.put_json.call_args[0]
        assert key == "season-projections/ncaafb/latest.json"
        assert body["season"] == 2025
        assert body["standings"][0]["wins"] == 1
        assert body["standings"][0]["conference"] == "Big Ten"
        # Team outcomes only -- no player-prop leaderboard.
        assert "leaderboards" not in body

    def test_fewer_than_twelve_tracked_teams_skips_simulation_but_still_writes_standings(self, monkeypatch):
        storage = MagicMock()
        monkeypatch.setattr(ncaafb_predict, "_storage", storage)
        model_bucket = MagicMock()
        monkeypatch.setattr(ncaafb_predict, "_model_bucket", model_bucket)
        predictions_table = MagicMock()
        monkeypatch.setattr(ncaafb_predict, "_predictions_table", predictions_table)
        monkeypatch.setattr(ncaafb_predict, "_raw_bucket", _raw_bucket())
        predictions_table.query.return_value = []
        storage.get_all_events.side_effect = lambda sport, status: {
            "completed": [_completed_event("E1", 2025, "12", "24", 27, 20)],
            "scheduled": [],
        }[status]

        with patch.object(model_loader, "load_current_model", return_value=(MagicMock(), _model_card(1))) as load_current_model, \
             patch.object(season_simulation, "simulate_season") as simulate_season:
            ncaafb_predict.lambda_handler({"detail-type": "ScheduledSeasonProjection"}, None)

        simulate_season.assert_not_called()
        ranking_calls = [call for call in load_current_model.call_args_list if call.args[2] == season_projection.RANKING_MODEL_NAME]
        assert ranking_calls == []
        body = model_bucket.put_json.call_args[0][1]
        assert body["standings"][0]["wins"] == 1
        assert "projected_wins" not in body["standings"][0]

    def test_no_promoted_ranking_model_skips_simulation_but_still_writes_standings(self, monkeypatch):
        storage = MagicMock()
        monkeypatch.setattr(ncaafb_predict, "_storage", storage)
        model_bucket = MagicMock()
        monkeypatch.setattr(ncaafb_predict, "_model_bucket", model_bucket)
        predictions_table = MagicMock()
        monkeypatch.setattr(ncaafb_predict, "_predictions_table", predictions_table)
        monkeypatch.setattr(ncaafb_predict, "_raw_bucket", _raw_bucket())
        predictions_table.query.return_value = []
        storage.get_all_events.side_effect = lambda sport, status: {
            "completed": self.TWELVE_TEAM_EVENTS,
            "scheduled": [],
        }[status]

        with patch.object(model_loader, "load_current_model", side_effect=model_loader.NoPromotedModelError("nope")):
            response = ncaafb_predict.lambda_handler({"detail-type": "ScheduledSeasonProjection"}, None)

        assert response == {"status": "ok"}
        body = model_bucket.put_json.call_args[0][1]
        assert "projected_wins" not in body["standings"][0]

    def test_simulation_runs_and_standings_include_projected_fields_when_enough_teams_are_tracked(self, monkeypatch):
        storage = MagicMock()
        monkeypatch.setattr(ncaafb_predict, "_storage", storage)
        model_bucket = MagicMock()
        monkeypatch.setattr(ncaafb_predict, "_model_bucket", model_bucket)
        predictions_table = MagicMock()
        monkeypatch.setattr(ncaafb_predict, "_predictions_table", predictions_table)
        monkeypatch.setattr(ncaafb_predict, "_raw_bucket", _raw_bucket())
        predictions_table.query.return_value = []
        storage.get_all_events.side_effect = lambda sport, status: {
            "completed": self.TWELVE_TEAM_EVENTS,
            "scheduled": [],
        }[status]

        simulated = {f"t{i}": {"projected_wins": 8.0, "conference_champion_probability": 0.1, "bowl_probability": 0.6, "playoff_probability": 0.2, "championship_probability": 0.01} for i in range(12)}
        # _batch_score_teams is also what powers _model_rankings' own
        # extra (non-simulated) scoring pass -- mocked directly rather
        # than routed through a real adapter/estimator, same reasoning
        # simulate_season itself is mocked here.
        scores = {f"t{i}": float(i) for i in range(12)}

        with patch.object(model_loader, "load_current_model", return_value=(MagicMock(), _model_card(1))), \
             patch.object(season_simulation, "simulate_season", return_value=simulated) as simulate_season, \
             patch.object(season_projection, "_batch_score_teams", return_value=scores):
            ncaafb_predict.lambda_handler({"detail-type": "ScheduledSeasonProjection"}, None)

        simulate_season.assert_called_once()
        body = model_bucket.put_json.call_args[0][1]
        assert body["standings"][0]["projected_wins"] == 8.0
        # t0 has the lowest (best) score -- rank 1.
        by_team = {row["team_id"]: row for row in body["standings"]}
        assert by_team["t0"]["model_rank"] == 1
        assert by_team["t11"]["model_rank"] == 12

    def test_current_rank_comes_from_the_real_ingested_rank_not_the_model(self, monkeypatch):
        events = [
            _completed_event(f"E{i}", 2025, f"t{2*i}", f"t{2*i+1}", 27, 20, home_conference=f"C{i % 3}", away_conference=f"C{(i + 1) % 3}")
            for i in range(6)
        ]
        events[0]["home_current_rank"] = 3
        storage = MagicMock()
        monkeypatch.setattr(ncaafb_predict, "_storage", storage)
        model_bucket = MagicMock()
        monkeypatch.setattr(ncaafb_predict, "_model_bucket", model_bucket)
        predictions_table = MagicMock()
        monkeypatch.setattr(ncaafb_predict, "_predictions_table", predictions_table)
        monkeypatch.setattr(ncaafb_predict, "_raw_bucket", _raw_bucket())
        predictions_table.query.return_value = []
        storage.get_all_events.side_effect = lambda sport, status: {
            "completed": events,
            "scheduled": [],
        }[status]

        with patch.object(model_loader, "load_current_model", side_effect=model_loader.NoPromotedModelError("nope")):
            ncaafb_predict.lambda_handler({"detail-type": "ScheduledSeasonProjection"}, None)

        body = model_bucket.put_json.call_args[0][1]
        by_team = {row["team_id"]: row for row in body["standings"]}
        assert by_team["t0"]["current_rank"] == 3
        # No promoted model this run -- the model's own opinion is absent,
        # independent of the real rank above.
        assert by_team["t0"]["model_rank"] is None
        assert by_team["t1"]["current_rank"] is None

    def test_a_model_rankings_failure_does_not_lose_the_rest_of_the_run(self, monkeypatch):
        # Regression: model_rank is computed in its own try/except,
        # separate from simulate_season above it -- a bug here shouldn't
        # cost the run its already-working simulation output, and
        # standings should still get written (just without model_rank)
        # rather than the whole invocation failing.
        storage = MagicMock()
        monkeypatch.setattr(ncaafb_predict, "_storage", storage)
        model_bucket = MagicMock()
        monkeypatch.setattr(ncaafb_predict, "_model_bucket", model_bucket)
        predictions_table = MagicMock()
        monkeypatch.setattr(ncaafb_predict, "_predictions_table", predictions_table)
        monkeypatch.setattr(ncaafb_predict, "_raw_bucket", _raw_bucket())
        predictions_table.query.return_value = []
        storage.get_all_events.side_effect = lambda sport, status: {
            "completed": self.TWELVE_TEAM_EVENTS,
            "scheduled": [],
        }[status]
        simulated = {f"t{i}": {"projected_wins": 8.0, "conference_champion_probability": 0.1, "bowl_probability": 0.6, "playoff_probability": 0.2, "championship_probability": 0.01} for i in range(12)}

        with patch.object(model_loader, "load_current_model", return_value=(MagicMock(), _model_card(1))), \
             patch.object(season_simulation, "simulate_season", return_value=simulated), \
             patch.object(season_projection, "_model_rankings", side_effect=KeyError("boom")):
            response = ncaafb_predict.lambda_handler({"detail-type": "ScheduledSeasonProjection"}, None)

        assert response == {"status": "ok"}
        body = model_bucket.put_json.call_args[0][1]
        assert body["standings"][0]["projected_wins"] == 8.0
        assert body["standings"][0]["model_rank"] is None


class TestCommitteeRanks:
    def test_the_latest_committee_release_from_the_season_rankings_file(self):
        bucket = _raw_bucket([_committee_week(11, {"12": 1, "24": 2}), _committee_week(10, {"24": 1, "12": 2})])

        assert season_projection._committee_ranks(bucket, 2026) == {"12": 1, "24": 2}
        bucket.get_json_or_none.assert_called_once_with("ncaafb/rankings/2026.json")

    def test_empty_before_the_first_release_or_without_a_file(self):
        assert season_projection._committee_ranks(_raw_bucket([{"week": 3, "polls": []}]), 2026) == {}
        assert season_projection._committee_ranks(_raw_bucket(None), 2026) == {}
        assert season_projection._committee_ranks(None, 2026) == {}
        assert season_projection._committee_ranks(_raw_bucket([]), None) == {}

    def test_a_read_failure_leaves_the_model_alone(self):
        bucket = MagicMock()
        bucket.get_json_or_none.side_effect = Exception("S3 down")

        assert season_projection._committee_ranks(bucket, 2026) == {}

    def test_the_scheduled_run_reads_the_committee_rankings_from_the_raw_bucket(self, monkeypatch):
        storage = MagicMock()
        monkeypatch.setattr(ncaafb_predict, "_storage", storage)
        monkeypatch.setattr(ncaafb_predict, "_model_bucket", MagicMock())
        monkeypatch.setattr(ncaafb_predict, "_predictions_table", MagicMock())
        raw_bucket = _raw_bucket(None)
        monkeypatch.setattr(ncaafb_predict, "_raw_bucket", raw_bucket)
        storage.get_all_events.side_effect = lambda sport, status: {
            "completed": [_completed_event("E1", 2025, "12", "24", 27, 20)],
            "scheduled": [],
        }[status]

        ncaafb_predict.lambda_handler({"detail-type": "ScheduledSeasonProjection"}, None)

        raw_bucket.get_json_or_none.assert_called_once_with("ncaafb/rankings/2025.json")


class TestSelectionScoreTeams:
    INPUTS = {"wins": {"a": 9}, "losses": {"a": 3}, "current_ratings": {}}

    def test_the_model_alone_before_the_committee_ranks_anyone(self):
        def score_teams(wins, losses, ratings):
            return {}

        assert season_projection._selection_score_teams(score_teams, {**self.INPUTS, "committee_rank": {}}) is score_teams

    def test_the_committee_order_when_nothing_changes(self):
        model = {"a": 1.0, "b": 2.0, "c": 3.0, "d": 30.0}
        score = season_projection._selection_score_teams(
            lambda wins, losses, ratings: dict(model), {**self.INPUTS, "committee_rank": {"c": 1, "a": 2}},
        )

        scores = score({}, {}, {})

        assert sorted(scores, key=scores.get) == ["c", "a", "b", "d"]
        assert scores == {"c": 1.0, "a": 2.0, "b": 3.0, "d": 30.0}

    def test_a_team_moves_from_its_committee_rank_by_its_model_change(self):
        today = {"a": 4.0, "b": 9.0}
        simulated = {"a": 4.5, "b": 5.0}
        calls = iter([today, simulated])
        score = season_projection._selection_score_teams(
            lambda wins, losses, ratings: next(calls), {**self.INPUTS, "committee_rank": {"a": 5, "b": 6}},
        )

        assert score({}, {}, {}) == {"a": 5.5, "b": 2.0}
