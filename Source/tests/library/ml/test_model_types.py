"""
Unit tests for library/ml/model_types.py's algorithm adapters.

Hyperparameter search (RandomizedSearchCV/GridSearchCV) and the
sklearn/xgboost estimator classes are always mocked -- same boundary
Source/tests/model-training/nfl's existing tests already draw around real
fitting, just now scoped to the adapters these were refactored out of.
"""
import sys
import types
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest
import xgboost as xgb

from library.ml import model_types


def _df(n=4, columns=("a", "b")):
    return pd.DataFrame({col: [float(i) for i in range(n)] for col in columns})


class TestTimeSeriesSplits:
    """Real crash, 2026-08-27 (project-pga-onboarding memory): PGA's
    cup-win-probability target has only 8 rows total (one Ryder/
    Presidents Cup a year) -- 6 after the chronological train/test split
    -- and every adapter's hardcoded TimeSeriesSplit(n_splits=8) requires
    at least 9 samples, crashing before a single candidate could be
    scored."""

    def test_unchanged_for_a_normal_sized_dataset(self):
        assert model_types._time_series_splits(8, 100) == 8

    def test_clamps_down_for_a_small_dataset(self):
        assert model_types._time_series_splits(8, 6) == 5  # the real cup-win-probability case

    def test_floors_at_two(self):
        assert model_types._time_series_splits(8, 3) == 2

    def test_raises_when_even_the_floor_cant_be_satisfied(self):
        with pytest.raises(ValueError, match="Not enough rows"):
            model_types._time_series_splits(8, 2)


class TestBinaryLogLossScorer:
    """Real crash, 2026-09-02: PGA's cup-win-probability again -- even
    after TestTimeSeriesSplits' own fix (clamping n_splits down to what
    the data can support), a TimeSeriesSplit validation fold that small
    can still land on a single class, and sklearn's default "neg_log_loss"
    scoring string infers its label set from that one fold's own y_true,
    raising ValueError instead of scoring it. _binary_log_loss_scorer
    passes labels=[0, 1] explicitly so a degenerate fold scores instead of
    crashing the whole search."""

    def test_scores_a_single_class_validation_fold_without_raising(self):
        from sklearn.linear_model import LogisticRegression

        model = LogisticRegression().fit(
            pd.DataFrame({"a": [1.0, 2.0, 3.0, 4.0]}), pd.Series([0, 1, 0, 1]),
        )
        # A degenerate fold, same shape as the real crash -- every label
        # in this particular (small) validation slice happens to be 0.
        X_val = pd.DataFrame({"a": [1.5, 2.5]})
        y_val = pd.Series([0, 0])

        score = model_types._binary_log_loss_scorer(model, X_val, y_val)

        assert isinstance(score, float)

    @pytest.mark.parametrize("label", [0, 1])
    def test_scores_an_estimator_trained_on_a_single_class(self, label):
        from sklearn.ensemble import RandomForestClassifier

        X = pd.DataFrame({"a": [1.0, 2.0]})
        model = RandomForestClassifier(n_estimators=2).fit(X, pd.Series([label, label]))

        right = model_types._binary_log_loss_scorer(model, X, pd.Series([label, label]))
        wrong = model_types._binary_log_loss_scorer(model, X, pd.Series([1 - label, 1 - label]))

        assert right == pytest.approx(0.0, abs=1e-9)
        assert np.isfinite(wrong) and wrong < -10

    def test_the_default_neg_log_loss_string_scorer_really_does_crash_on_the_same_fold(self):
        """Confirms this is a genuine before/after, not a test that would
        have passed either way."""
        from sklearn.linear_model import LogisticRegression
        from sklearn.metrics import get_scorer

        model = LogisticRegression().fit(
            pd.DataFrame({"a": [1.0, 2.0, 3.0, 4.0]}), pd.Series([0, 1, 0, 1]),
        )
        X_val = pd.DataFrame({"a": [1.5, 2.5]})
        y_val = pd.Series([0, 0])
        scorer = get_scorer("neg_log_loss")

        with pytest.raises(ValueError, match="y_true contains only one label"):
            scorer(model, X_val, y_val)


class TestXGBoostAdapterPredict:
    """predict() always means "the model's raw output" -- probability for
    a classification-task booster, a continuous value for a
    regression-task one -- so a single implementation on the shared base
    class covers both, and this test doesn't need to care which task the
    booster underneath was trained for."""

    def test_builds_a_dmatrix_from_the_frames_own_columns_and_returns_raw_output(self):
        adapter = model_types.XGBoostAdapter()
        mock_booster = MagicMock()
        mock_booster.predict.return_value = np.array([0.7, 0.2])

        result = adapter.predict(mock_booster, _df(2))

        assert list(result) == [0.7, 0.2]
        called_matrix = mock_booster.predict.call_args.args[0]
        assert isinstance(called_matrix, xgb.DMatrix)

    def test_base_adapter_refuses_to_train_without_a_task(self):
        adapter = model_types.XGBoostAdapter()
        features, labels = _df(), pd.Series([0, 1, 0, 1])
        with pytest.raises(NotImplementedError):
            adapter.tune_and_fit(features, labels)


class TestXGBoostAdapterSerialization:
    def test_serialize_calls_save_raw(self):
        adapter = model_types.XGBoostAdapter()
        mock_booster = MagicMock()
        mock_booster.save_raw.return_value = b"raw-bytes"

        assert adapter.serialize(mock_booster) == b"raw-bytes"

    def test_deserialize_loads_a_booster_from_bytes(self):
        adapter = model_types.XGBoostAdapter()
        with patch.object(model_types.xgb, "Booster") as mock_booster_cls:
            mock_booster = MagicMock()
            mock_booster_cls.return_value = mock_booster

            result = adapter.deserialize(b"raw-bytes")

        mock_booster.load_model.assert_called_once_with(bytearray(b"raw-bytes"))
        assert result is mock_booster


class TestXGBoostAdapterFeatureImportances:
    def test_defaults_missing_features_to_zero_and_sorts_descending(self):
        adapter = model_types.XGBoostAdapter()
        mock_booster = MagicMock()
        mock_booster.get_score.return_value = {"a": 3.0}

        importances = adapter.feature_importances(mock_booster, ["a", "b", "c"])

        assert importances == {"a": 3.0, "b": 0.0, "c": 0.0}
        assert list(importances.keys()) == ["a", "b", "c"]


class TestRunRandomizedSearchWithEarlyStopping:
    """_run_randomized_search_with_early_stopping batches RandomizedSearchCV
    instead of one big n_iter call -- these tests drive it directly via a
    scripted sequence of mocked RandomizedSearchCV instances (one per
    expected batch), rather than through a real adapter, so the batch/
    patience/threshold logic itself is exercised in isolation."""

    def _mock_search(self, best_score, best_params, scores=None):
        search = MagicMock()
        search.best_score_ = best_score
        search.best_params_ = best_params
        search.cv_results_ = {"mean_test_score": scores or [best_score], "params": [best_params]}
        return search

    def test_stops_after_patience_batches_of_no_improvement(self):
        # max_iter=100, batch_size=10 (10% of 100) -> batch 1 improves to
        # -1.0, batches 2-5 all repeat -1.0 (no improvement) -- with
        # patience=4, the 4th consecutive stale batch (batch 5) should
        # trigger the stop, leaving batches 6-10 never run.
        searches = [self._mock_search(-1.0, {"x": 1})] + [self._mock_search(-1.0, {"x": 1}) for _ in range(9)]

        with patch.object(model_types, "RandomizedSearchCV", side_effect=searches) as mock_search_cls:
            result = model_types._run_randomized_search_with_early_stopping(
                MagicMock(), {"x": [1]}, _df(), pd.Series([1.0, 2.0, 3.0, 4.0]),
                "neg_root_mean_squared_error", MagicMock(), max_iter=100, random_state=0, n_jobs=1, verbose=0, label="test",
            )

        assert mock_search_cls.call_count == 1 + model_types._EARLY_STOP_PATIENCE_BATCHES
        assert result.best_params_ == {"x": 1}
        assert result.best_score_ == -1.0

    def test_raises_when_no_iteration_has_a_finite_score(self):
        searches = [self._mock_search(float("nan"), {"x": 1}) for _ in range(5)]

        with patch.object(model_types, "RandomizedSearchCV", side_effect=searches), pytest.raises(ValueError, match="no finite score"):
            model_types._run_randomized_search_with_early_stopping(
                MagicMock(), {"x": [1]}, _df(), pd.Series([1.0, 2.0, 3.0, 4.0]),
                "neg_root_mean_squared_error", MagicMock(), max_iter=50, random_state=0, n_jobs=1, verbose=0, label="test",
            )

    def test_does_not_stop_while_still_improving(self):
        # Every batch improves by a lot -- should run the full max_iter's
        # worth of batches (10 batches of 10 for max_iter=100), never
        # triggering the patience stop.
        searches = [self._mock_search(-10.0 + i, {"x": i}) for i in range(10)]

        with patch.object(model_types, "RandomizedSearchCV", side_effect=searches) as mock_search_cls:
            result = model_types._run_randomized_search_with_early_stopping(
                MagicMock(), {"x": [1]}, _df(), pd.Series([1.0, 2.0, 3.0, 4.0]),
                "neg_root_mean_squared_error", MagicMock(), max_iter=100, random_state=0, n_jobs=1, verbose=0, label="test",
            )

        assert mock_search_cls.call_count == 10
        assert result.best_params_ == {"x": 9}

    def test_a_tiny_relative_improvement_does_not_reset_patience(self):
        # -1.0 -> -0.9999 is a ~0.01% relative change, below the 0.05%
        # threshold -- should NOT count as real improvement.
        searches = [self._mock_search(-1.0, {"x": 1})] + [self._mock_search(-0.9999, {"x": 2}) for _ in range(9)]

        with patch.object(model_types, "RandomizedSearchCV", side_effect=searches) as mock_search_cls:
            result = model_types._run_randomized_search_with_early_stopping(
                MagicMock(), {"x": [1]}, _df(), pd.Series([1.0, 2.0, 3.0, 4.0]),
                "neg_root_mean_squared_error", MagicMock(), max_iter=100, random_state=0, n_jobs=1, verbose=0, label="test",
            )

        assert mock_search_cls.call_count == 1 + model_types._EARLY_STOP_PATIENCE_BATCHES
        assert result.best_params_ == {"x": 1}  # the tiny "improvement" never won

    def test_a_meaningful_relative_improvement_resets_patience(self):
        # -1.0 -> -0.5 is a real (50%) relative improvement -- patience
        # resets, so the search keeps going instead of stopping at batch 5.
        searches = (
            [self._mock_search(-1.0, {"x": 1})]
            + [self._mock_search(-1.0, {"x": 1}) for _ in range(3)]  # 3 stale batches, not yet at patience=4
            + [self._mock_search(-0.5, {"x": 2})]  # real improvement resets the counter
            + [self._mock_search(-0.5, {"x": 2}) for _ in range(9)]
        )

        with patch.object(model_types, "RandomizedSearchCV", side_effect=searches):
            result = model_types._run_randomized_search_with_early_stopping(
                MagicMock(), {"x": [1]}, _df(), pd.Series([1.0, 2.0, 3.0, 4.0]),
                "neg_root_mean_squared_error", MagicMock(), max_iter=200, random_state=0, n_jobs=1, verbose=0, label="test",
            )

        assert result.best_params_ == {"x": 2}

    def test_each_batch_uses_a_distinct_random_state(self):
        searches = [self._mock_search(-1.0, {"x": 1}) for _ in range(5)]

        with patch.object(model_types, "RandomizedSearchCV", side_effect=searches) as mock_search_cls:
            model_types._run_randomized_search_with_early_stopping(
                MagicMock(), {"x": [1]}, _df(), pd.Series([1.0, 2.0, 3.0, 4.0]),
                "neg_root_mean_squared_error", MagicMock(), max_iter=100, random_state=42, n_jobs=1, verbose=0, label="test",
            )

        random_states = [call.kwargs["random_state"] for call in mock_search_cls.call_args_list]
        assert random_states == [42, 43, 44, 45, 46]

    def test_cv_results_are_merged_across_every_batch_that_ran(self):
        searches = [
            self._mock_search(-1.0, {"x": 1}, scores=[-2.0, -1.0]),
            self._mock_search(-1.0, {"x": 1}, scores=[-1.5, -1.0]),
        ] + [self._mock_search(-1.0, {"x": 1}, scores=[-1.0]) for _ in range(8)]

        with patch.object(model_types, "RandomizedSearchCV", side_effect=searches):
            result = model_types._run_randomized_search_with_early_stopping(
                MagicMock(), {"x": [1]}, _df(), pd.Series([1.0, 2.0, 3.0, 4.0]),
                "neg_root_mean_squared_error", MagicMock(), max_iter=100, random_state=0, n_jobs=1, verbose=0, label="test",
            )

        # Batch 1 (2 scores, establishes the best) + batch 2 (2 scores,
        # 1st stale batch) + _EARLY_STOP_PATIENCE_BATCHES - 1 further
        # single-score stale batches before the patience threshold stops it.
        assert result.cv_results_["mean_test_score"][:4] == [-2.0, -1.0, -1.5, -1.0]
        assert len(result.cv_results_["mean_test_score"]) == 4 + (model_types._EARLY_STOP_PATIENCE_BATCHES - 1)


class TestLogSearchConvergence:
    def _search(self, scores):
        search = MagicMock()
        search.cv_results_ = {"mean_test_score": scores}
        return search

    def test_logs_running_best_at_checkpoints(self, caplog):
        # 10 trials, worsening after the 5th -- running best should stay
        # flat at trial 5's score from there on.
        scores = [-1.0, -0.8, -0.6, -0.5, -0.4, -0.9, -0.7, -0.6, -0.9, -0.95]
        with caplog.at_level("INFO"):
            model_types._log_search_convergence("some_algorithm", self._search(scores))

        [record] = [r for r in caplog.records if "some_algorithm" in r.message]
        assert "1/10=-1.00000" in record.message
        assert "5/10=-0.40000" in record.message  # best reached at trial 5
        assert "10/10=-0.40000" in record.message  # never improves after

    def test_malformed_cv_results_does_not_raise(self, caplog):
        search = MagicMock()
        search.cv_results_ = {}  # missing "mean_test_score" entirely

        with caplog.at_level("INFO"):
            model_types._log_search_convergence("some_algorithm", search)  # must not raise

        assert not any("some_algorithm" in r.message and r.levelname == "INFO" for r in caplog.records)


class TestXGBoostClassifierAdapter:
    def test_tune_and_fit_searches_with_binary_logistic_objective_and_log_loss_scoring(self):
        adapter = model_types.XGBoostClassifierAdapter()
        mock_search = MagicMock()
        mock_search.best_params_ = {"max_depth": 3}
        mock_search.best_score_ = -0.5
        mock_search.cv_results_ = {"mean_test_score": [-0.5], "params": [{"max_depth": 3}]}
        mock_fitted = MagicMock()
        mock_fitted.get_booster.return_value = "the-booster"

        with patch.object(model_types, "RandomizedSearchCV", return_value=mock_search) as mock_search_cls, \
             patch.object(model_types.xgb, "XGBClassifier", return_value=mock_fitted) as mock_cls:
            estimator, params = adapter.tune_and_fit(_df(), pd.Series([0, 1, 0, 1]))

        assert mock_search_cls.call_args.kwargs["scoring"] is model_types._binary_log_loss_scorer
        mock_cls.assert_called_with(objective="binary:logistic", eval_metric="logloss", max_depth=3)
        assert estimator == "the-booster"
        assert params == {"max_depth": 3}

    def test_task_is_classification(self):
        assert model_types.XGBoostClassifierAdapter().task == "classification"

    def test_tune_and_fit_clamps_cv_splits_for_a_small_training_set(self):
        """Real crash, 2026-08-27: PGA's cup-win-probability target had
        only 6 training rows, and the hardcoded n_splits=8 raised before
        _run_randomized_search_with_early_stopping's first batch could
        even run. tune_and_fit must pass a TimeSeriesSplit sized to what
        this X_train can actually support, not the raw constant."""
        adapter = model_types.XGBoostClassifierAdapter()
        mock_search = MagicMock()
        mock_search.best_params_ = {"max_depth": 3}
        mock_search.best_score_ = -0.5
        mock_search.cv_results_ = {"mean_test_score": [-0.5], "params": [{"max_depth": 3}]}
        mock_fitted = MagicMock()
        mock_fitted.get_booster.return_value = "the-booster"

        with patch.object(model_types, "RandomizedSearchCV", return_value=mock_search) as mock_search_cls, \
             patch.object(model_types.xgb, "XGBClassifier", return_value=mock_fitted):
            adapter.tune_and_fit(_df(6), pd.Series([0, 1, 0, 1, 0, 1]))

        assert mock_search_cls.call_args.kwargs["cv"].n_splits == 5  # min(8, 6 - 1)


class TestXGBoostRegressorAdapter:
    def test_tune_and_fit_searches_with_squared_error_objective_and_rmse_scoring(self):
        adapter = model_types.XGBoostRegressorAdapter()
        mock_search = MagicMock()
        mock_search.best_params_ = {"max_depth": 4}
        mock_search.best_score_ = -1.5
        mock_search.cv_results_ = {"mean_test_score": [-1.5], "params": [{"max_depth": 4}]}
        mock_fitted = MagicMock()
        mock_fitted.get_booster.return_value = "the-booster"

        with patch.object(model_types, "RandomizedSearchCV", return_value=mock_search) as mock_search_cls, \
             patch.object(model_types.xgb, "XGBRegressor", return_value=mock_fitted) as mock_cls:
            estimator, params = adapter.tune_and_fit(_df(), pd.Series([10.0, 20.0, 30.0, 40.0]))

        assert mock_search_cls.call_args.kwargs["scoring"] == "neg_root_mean_squared_error"
        mock_cls.assert_called_with(objective="reg:squarederror", max_depth=4)
        assert estimator == "the-booster"

    def test_task_is_regression(self):
        assert model_types.XGBoostRegressorAdapter().task == "regression"


class TestLogisticRegressionAdapter:
    def test_pipeline_imputes_and_scales_before_the_model(self):
        pipeline = model_types.LogisticRegressionAdapter()._build_pipeline()

        assert [name for name, _ in pipeline.steps] == ["impute", "scale", "model"]
        assert pipeline.named_steps["model"].solver == "liblinear"

    def _mock_pipeline(self, coefficients=(0.5, -0.3)):
        mock_pipeline = MagicMock()
        mock_pipeline.set_params.return_value = mock_pipeline
        mock_pipeline.predict_proba.return_value = np.array([[0.1, 0.9], [0.8, 0.2]])
        mock_pipeline.named_steps = {"model": MagicMock(coef_=np.array([list(coefficients)]))}
        return mock_pipeline

    def test_predict_returns_positive_class_probability(self):
        adapter = model_types.LogisticRegressionAdapter()
        pipeline = self._mock_pipeline()

        result = adapter.predict(pipeline, _df(2))

        assert list(result) == [0.9, 0.2]

    def test_tune_and_fit_strips_pipeline_prefix_from_hyperparameters(self):
        adapter = model_types.LogisticRegressionAdapter()
        mock_search = MagicMock()
        mock_search.best_params_ = {"model__C": 1.0, "model__penalty": "l2"}
        mock_pipeline = self._mock_pipeline()

        with patch.object(model_types, "GridSearchCV", return_value=mock_search) as mock_search_cls, \
             patch.object(adapter, "_build_pipeline", return_value=mock_pipeline):
            estimator, params = adapter.tune_and_fit(_df(), pd.Series([0, 1, 0, 1]))

        assert params == {"C": 1.0, "penalty": "l2"}
        assert mock_search_cls.call_args.kwargs["scoring"] is model_types._binary_log_loss_scorer
        mock_pipeline.set_params.assert_called_once_with(model__C=1.0, model__penalty="l2")
        assert estimator is mock_pipeline

    def test_feature_importances_are_signed_and_sorted_by_magnitude(self):
        adapter = model_types.LogisticRegressionAdapter()
        pipeline = self._mock_pipeline(coefficients=(0.5, -0.3))

        importances = adapter.feature_importances(pipeline, ["a", "b"])

        assert importances == {"a": 0.5, "b": -0.3}
        assert list(importances.keys()) == ["a", "b"]

    def test_serialize_and_deserialize_round_trip_via_joblib(self):
        adapter = model_types.LogisticRegressionAdapter()
        fake_pipeline = {"not": "a real pipeline, just something joblib can round-trip"}

        raw = adapter.serialize(fake_pipeline)
        result = adapter.deserialize(raw)

        assert result == fake_pipeline


class TestElasticNetAdapter:
    def test_pipeline_imputes_and_scales_before_the_model(self):
        pipeline = model_types.ElasticNetAdapter()._build_pipeline()

        assert [name for name, _ in pipeline.steps] == ["impute", "scale", "model"]
        assert pipeline.named_steps["model"].max_iter == 5000

    def _mock_pipeline(self, coefficients=(0.5, -0.3)):
        mock_pipeline = MagicMock()
        mock_pipeline.set_params.return_value = mock_pipeline
        mock_pipeline.predict.return_value = np.array([10.0, 20.0])
        mock_pipeline.named_steps = {"model": MagicMock(coef_=np.array(list(coefficients)))}
        return mock_pipeline

    def test_predict_returns_the_continuous_value_directly(self):
        adapter = model_types.ElasticNetAdapter()
        pipeline = self._mock_pipeline()

        result = adapter.predict(pipeline, _df(2))

        assert list(result) == [10.0, 20.0]

    def test_tune_and_fit_searches_alpha_and_l1_ratio_scored_on_rmse(self):
        adapter = model_types.ElasticNetAdapter()
        mock_search = MagicMock()
        mock_search.best_params_ = {"model__alpha": 0.1, "model__l1_ratio": 0.5}
        mock_pipeline = self._mock_pipeline()

        with patch.object(model_types, "GridSearchCV", return_value=mock_search) as mock_search_cls, \
             patch.object(adapter, "_build_pipeline", return_value=mock_pipeline):
            estimator, params = adapter.tune_and_fit(_df(), pd.Series([10.0, 20.0, 30.0, 40.0]))

        assert params == {"alpha": 0.1, "l1_ratio": 0.5}
        assert mock_search_cls.call_args.kwargs["scoring"] == "neg_root_mean_squared_error"
        assert mock_search_cls.call_args.kwargs["param_grid"] == model_types._ELASTIC_NET_PARAM_GRID
        assert estimator is mock_pipeline

    def test_tune_and_fit_clamps_cv_splits_for_a_small_training_set(self):
        """Same real crash as TestXGBoostClassifierAdapter's own version
        of this test -- covers the GridSearchCV/sklearn-Pipeline adapter
        shape (ElasticNet/LogisticRegression/RandomForest/MLP all build
        their `cv=` kwarg the same way), not just XGBoost's."""
        adapter = model_types.ElasticNetAdapter()
        mock_search = MagicMock()
        mock_search.best_params_ = {"model__alpha": 0.1, "model__l1_ratio": 0.5}
        mock_pipeline = self._mock_pipeline()

        with patch.object(model_types, "GridSearchCV", return_value=mock_search) as mock_search_cls, \
             patch.object(adapter, "_build_pipeline", return_value=mock_pipeline):
            adapter.tune_and_fit(_df(6), pd.Series([10.0, 20.0, 30.0, 40.0, 50.0, 60.0]))

        assert mock_search_cls.call_args.kwargs["cv"].n_splits == 5  # min(8, 6 - 1)

    def test_feature_importances_are_signed_coefficients_sorted_by_magnitude(self):
        adapter = model_types.ElasticNetAdapter()
        pipeline = self._mock_pipeline(coefficients=(0.5, -0.9))

        importances = adapter.feature_importances(pipeline, ["a", "b"])

        assert importances == {"b": -0.9, "a": 0.5}
        assert list(importances.keys()) == ["b", "a"]


class TestRandomForestAdapters:
    def _mock_pipeline(self, importances=(0.7, 0.3)):
        mock_pipeline = MagicMock()
        mock_pipeline.set_params.return_value = mock_pipeline
        mock_pipeline.predict.return_value = np.array([10.0, 20.0])
        mock_pipeline.predict_proba.return_value = np.array([[0.1, 0.9], [0.8, 0.2]])
        mock_pipeline.named_steps = {"model": MagicMock(feature_importances_=np.array(list(importances)))}
        return mock_pipeline

    def test_classifier_predict_returns_positive_class_probability(self):
        adapter = model_types.RandomForestClassifierAdapter()
        pipeline = self._mock_pipeline()

        result = adapter.predict(pipeline, _df(2))

        assert list(result) == [0.9, 0.2]

    def test_regressor_predict_returns_the_continuous_value(self):
        adapter = model_types.RandomForestRegressorAdapter()
        pipeline = self._mock_pipeline()

        result = adapter.predict(pipeline, _df(2))

        assert list(result) == [10.0, 20.0]

    def test_classifier_and_regressor_use_distinct_algorithm_names(self):
        # Unlike XGBoost, a plain sklearn classifier/regressor pair has
        # genuinely different predict methods -- serving needs to know
        # which one it's dealing with, so they can't share one registry
        # entry the way XGBoostAdapter's two subclasses do.
        assert model_types.RandomForestClassifierAdapter.algorithm == "random_forest_classifier"
        assert model_types.RandomForestRegressorAdapter.algorithm == "random_forest_regressor"

    def test_classifier_tunes_with_log_loss_scoring(self):
        adapter = model_types.RandomForestClassifierAdapter()
        mock_search = MagicMock()
        mock_search.best_params_ = {"model__n_estimators": 200}
        mock_search.best_score_ = -0.5
        mock_search.cv_results_ = {"mean_test_score": [-0.5], "params": [{"model__n_estimators": 200}]}
        mock_pipeline = self._mock_pipeline()

        with patch.object(model_types, "RandomizedSearchCV", return_value=mock_search) as mock_search_cls, \
             patch.object(adapter, "_build_pipeline", return_value=mock_pipeline):
            estimator, params = adapter.tune_and_fit(_df(), pd.Series([0, 1, 0, 1]))

        assert mock_search_cls.call_args.kwargs["scoring"] is model_types._binary_log_loss_scorer
        assert params == {"n_estimators": 200}
        assert estimator is mock_pipeline

    def test_regressor_tunes_with_rmse_scoring(self):
        adapter = model_types.RandomForestRegressorAdapter()
        mock_search = MagicMock()
        mock_search.best_params_ = {"model__n_estimators": 300}
        mock_search.best_score_ = -1.5
        mock_search.cv_results_ = {"mean_test_score": [-1.5], "params": [{"model__n_estimators": 300}]}
        mock_pipeline = self._mock_pipeline()

        with patch.object(model_types, "RandomizedSearchCV", return_value=mock_search) as mock_search_cls, \
             patch.object(adapter, "_build_pipeline", return_value=mock_pipeline):
            adapter.tune_and_fit(_df(), pd.Series([10.0, 20.0, 30.0, 40.0]))

        assert mock_search_cls.call_args.kwargs["scoring"] == "neg_root_mean_squared_error"

    def test_feature_importances_are_unsigned_and_sorted_descending(self):
        adapter = model_types.RandomForestRegressorAdapter()
        pipeline = self._mock_pipeline(importances=(0.2, 0.8))

        importances = adapter.feature_importances(pipeline, ["a", "b"])

        assert importances == {"b": 0.8, "a": 0.2}
        assert list(importances.keys()) == ["b", "a"]

    def test_pipeline_has_no_scaler_only_imputer(self):
        # Trees don't need feature scaling -- only the linear/neural
        # adapters do.
        adapter = model_types.RandomForestClassifierAdapter()
        pipeline = adapter._build_pipeline()

        assert [name for name, _ in pipeline.steps] == ["impute", "model"]


class TestRandomForestSearchPlan:
    def _tune(self, n_rows, cpus=16, target=None):
        adapter = model_types.RandomForestRegressorAdapter()
        mock_search = MagicMock()
        mock_search.best_params_ = {"model__n_estimators": 200}
        mock_search.best_score_ = -1.5
        mock_search.cv_results_ = {"mean_test_score": [-1.5], "params": [{"model__n_estimators": 200}]}
        pipeline = MagicMock()
        pipeline.set_params.return_value = pipeline
        y = pd.Series(np.arange(n_rows, dtype=float)) if target is None else target
        with patch.object(model_types, "RandomizedSearchCV", return_value=mock_search) as search_cls, \
             patch.object(model_types, "_available_cpus", return_value=cpus), \
             patch.object(adapter, "_build_pipeline", return_value=pipeline) as build:
            adapter.tune_and_fit(_df(n_rows), y)
        return search_cls.call_args, build, pipeline

    @pytest.mark.parametrize("n_rows, folds, depths, leaves", [
        (2_764, 8, [4, 6, 8, 10, 15, 20, 30], [1, 2, 4, 8]),
        (24_999, 8, [4, 6, 8, 10, 15, 20, 30], [1, 2, 4, 8]),
        (25_000, 6, [6, 8, 10, 15, 20], [4, 8, 16, 32]),
        (99_999, 6, [6, 8, 10, 15, 20], [4, 8, 16, 32]),
        (100_000, 4, [8, 10, 15, 20], [8, 16, 32, 64]),
        (355_282, 4, [8, 10, 15, 20], [8, 16, 32, 64]),
    ])
    def test_folds_depth_and_leaf_size_follow_the_training_set_size(self, n_rows, folds, depths, leaves):
        plan = model_types.random_forest_search_plan(n_rows)

        assert plan.cv_splits == folds
        assert list(plan.max_depths) == depths
        assert list(plan.min_samples_leaves) == leaves

    def test_more_data_never_means_more_folds_or_smaller_leaves(self):
        plans = [model_types.random_forest_search_plan(rows) for rows in (1_000, 50_000, 500_000)]

        assert [p.cv_splits for p in plans] == sorted((p.cv_splits for p in plans), reverse=True)
        assert [p.min_samples_leaves[0] for p in plans] == sorted(p.min_samples_leaves[0] for p in plans)
        assert [p.max_depths[0] for p in plans] == sorted(p.max_depths[0] for p in plans)

    def test_a_large_training_set_searches_four_folds_with_the_narrowed_space(self):
        call, build, _ = self._tune(100_000)

        assert call.kwargs["cv"].n_splits == 4
        assert call.kwargs["n_jobs"] == 4
        space = call.kwargs["param_distributions"]
        assert space["model__max_depth"] == [8, 10, 15, 20]
        assert space["model__min_samples_leaf"] == [8, 16, 32, 64]
        assert space["model__n_estimators"] == [100, 200, 300, 400, 500, 600]
        # Four workers on sixteen vCPUs leave four threads for each forest.
        assert build.call_args_list[0].kwargs == {"n_jobs": 4}

    def test_a_small_training_set_keeps_eight_folds_and_the_full_space(self):
        call, build, _ = self._tune(40)

        assert call.kwargs["cv"].n_splits == 8
        assert call.kwargs["n_jobs"] == 8
        assert call.kwargs["param_distributions"]["model__min_samples_leaf"] == [1, 2, 4, 8]
        assert build.call_args_list[0].kwargs == {"n_jobs": 2}

    def test_threads_never_drop_below_one_on_a_small_machine(self):
        _, build, _ = self._tune(40, cpus=2)

        assert build.call_args_list[0].kwargs == {"n_jobs": 1}

    def test_the_final_fit_uses_every_cpu_and_the_saved_model_goes_back_to_one_thread(self):
        _, build, pipeline = self._tune(40)

        assert build.call_args_list[-1].kwargs == {"n_jobs": 16}
        assert pipeline.set_params.call_args_list[-1].kwargs == {"model__n_jobs": 1}

    def test_fit_passes_sample_weight_to_the_model_step(self):
        adapter = model_types.RandomForestRegressorAdapter()
        pipeline = MagicMock()
        pipeline.set_params.return_value = pipeline
        weights = np.array([1.0, 2.0])
        with patch.object(adapter, "_build_pipeline", return_value=pipeline):
            adapter.fit(_df(2), pd.Series([1.0, 2.0]), {"max_depth": 8}, weights)

        assert pipeline.set_params.call_args_list[0].kwargs == {"model__max_depth": 8}
        assert pipeline.fit.call_args.kwargs["model__sample_weight"] is weights

    def test_built_pipeline_carries_the_thread_count(self):
        pipeline = model_types.RandomForestClassifierAdapter()._build_pipeline(n_jobs=4)

        assert pipeline.named_steps["model"].n_jobs == 4
        assert model_types.RandomForestClassifierAdapter()._build_pipeline().named_steps["model"].n_jobs == 1

    def test_available_cpus_prefers_the_process_affinity(self):
        with patch.object(model_types.os, "sched_getaffinity", return_value={0, 1, 2}, create=True):
            assert model_types._available_cpus() == 3

    def test_available_cpus_falls_back_to_the_cpu_count(self):
        with patch.object(model_types, "os") as fake_os:
            del fake_os.sched_getaffinity
            fake_os.cpu_count.return_value = None
            assert model_types._available_cpus() == 1
            fake_os.cpu_count.return_value = 12
            assert model_types._available_cpus() == 12


class TestMLPAdapters:
    def _mock_pipeline(self):
        mock_pipeline = MagicMock()
        mock_pipeline.set_params.return_value = mock_pipeline
        mock_pipeline.predict.return_value = np.array([10.0, 20.0])
        mock_pipeline.predict_proba.return_value = np.array([[0.1, 0.9], [0.8, 0.2]])
        return mock_pipeline

    def test_classifier_predict_returns_positive_class_probability(self):
        adapter = model_types.MLPClassifierAdapter()
        pipeline = self._mock_pipeline()

        result = adapter.predict(pipeline, _df(2))

        assert list(result) == [0.9, 0.2]

    def test_regressor_predict_returns_the_continuous_value(self):
        adapter = model_types.MLPRegressorAdapter()
        pipeline = self._mock_pipeline()

        result = adapter.predict(pipeline, _df(2))

        assert list(result) == [10.0, 20.0]

    def test_feature_importances_are_honestly_empty(self):
        # MLPs have no native feature-importance concept -- an empty dict
        # is honest about that instead of fabricating a number.
        adapter = model_types.MLPClassifierAdapter()

        assert adapter.feature_importances(MagicMock(), ["a", "b"]) == {}

    def test_classifier_tunes_with_log_loss_scoring(self):
        adapter = model_types.MLPClassifierAdapter()
        mock_search = MagicMock()
        mock_search.best_params_ = {"model__alpha": 0.01}
        mock_search.best_score_ = -0.5
        mock_search.cv_results_ = {"mean_test_score": [-0.5], "params": [{"model__alpha": 0.01}]}
        mock_pipeline = self._mock_pipeline()

        with patch.object(model_types, "RandomizedSearchCV", return_value=mock_search) as mock_search_cls, \
             patch.object(adapter, "_build_pipeline", return_value=mock_pipeline):
            estimator, params = adapter.tune_and_fit(_df(), pd.Series([0, 1, 0, 1]))

        assert mock_search_cls.call_args.kwargs["scoring"] is model_types._binary_log_loss_scorer
        assert params == {"alpha": 0.01}
        assert estimator is mock_pipeline

    def test_pipeline_uses_early_stopping_to_guard_against_overfitting(self):
        adapter = model_types.MLPClassifierAdapter()
        pipeline = adapter._build_pipeline()

        mlp = pipeline.named_steps["model"]
        assert mlp.early_stopping is True
        assert mlp.max_iter == 2000

    def test_pipeline_has_a_scaler_neural_nets_are_scale_sensitive(self):
        adapter = model_types.MLPRegressorAdapter()
        pipeline = adapter._build_pipeline()

        assert [name for name, _ in pipeline.steps] == ["impute", "scale", "model"]


class TestMLPRegressorTargetScaling:
    PARAMS = {"hidden_layer_sizes": (32,), "alpha": 0.01, "learning_rate_init": 0.01}

    def _scores(self):
        rng = np.random.default_rng(0)
        X = pd.DataFrame(rng.normal(size=(400, 3)), columns=["a", "b", "c"])
        return X, pd.Series(115 + 8 * X["a"] + rng.normal(size=400))

    def test_predictions_are_in_the_targets_own_units(self):
        X, y = self._scores()
        adapter = model_types.MLPRegressorAdapter()

        predictions = adapter.predict(adapter.fit(X, y, self.PARAMS), X)

        assert np.sqrt(np.mean((predictions - y) ** 2)) < y.std() / 2

    def test_the_network_itself_sees_a_standardized_target(self):
        X, y = self._scores()
        model = model_types.MLPRegressorAdapter().fit(X, y, self.PARAMS).named_steps["model"]

        assert model.transformer_.mean_[0] == pytest.approx(y.mean())
        assert model.regressor_.hidden_layer_sizes == (32,)

    def test_accepts_recency_weights(self):
        X, y = self._scores()
        adapter = model_types.MLPRegressorAdapter()

        weighted = adapter.fit(X, y, self.PARAMS, sample_weight=np.linspace(0.1, 1.0, len(y)))

        assert adapter.predict(weighted, X).shape == (400,)

    def test_survives_serialization(self):
        X, y = self._scores()
        adapter = model_types.MLPRegressorAdapter()
        fitted = adapter.fit(X, y, self.PARAMS)

        restored = adapter.deserialize(adapter.serialize(fitted))

        assert adapter.predict(restored, X) == pytest.approx(adapter.predict(fitted, X))

    def test_tuned_hyperparameters_keep_their_plain_names(self):
        X, y = self._scores()

        with patch.object(model_types, "_MLP_SEARCH_ITERATIONS", 1), patch.object(model_types, "_MLP_CV_SPLITS", 2),              patch.object(model_types, "_EARLY_STOP_MIN_BATCH_SIZE", 1):
            _, params = model_types.MLPRegressorAdapter().tune_and_fit(X, y)

        assert set(params) == {"hidden_layer_sizes", "alpha", "learning_rate_init"}


class TestLightGBMAdapters:
    """lightgbm isn't installed in every environment that imports this
    module (see model_types.py's own docstring on the lazy-import
    contract) -- these tests never import the real package, instead
    patching model_types._lgbm_estimator_classes directly with fake
    classifier/regressor classes, same "always mock the estimator class
    and the search" boundary every other adapter's tests here draw, just
    at the one extra indirection level the lazy import adds."""

    def test_instantiating_the_registry_entries_needs_no_lightgbm_installed(self):
        # Proves the module docstring's central claim: importing
        # model_types and instantiating ADAPTERS never touches lightgbm --
        # only tune_and_fit does (see the tests below). If this test can
        # run at all (module-level import already succeeded to collect
        # this file), the claim already holds; asserting the instances
        # exist and are the right type makes that explicit rather than
        # implicit in "the file imported".
        assert isinstance(model_types.ADAPTERS["lightgbm_classifier"], model_types.LightGBMClassifierAdapter)
        assert isinstance(model_types.ADAPTERS["lightgbm_regressor"], model_types.LightGBMRegressorAdapter)

    def test_classifier_tune_and_fit_searches_with_binary_objective_and_log_loss_scoring(self):
        adapter = model_types.LightGBMClassifierAdapter()
        mock_search = MagicMock()
        mock_search.best_params_ = {"num_leaves": 31}
        mock_search.best_score_ = -0.5
        mock_search.cv_results_ = {"mean_test_score": [-0.5], "params": [{"num_leaves": 31}]}
        mock_fitted = MagicMock()
        mock_classifier_cls = MagicMock(return_value=mock_fitted)
        mock_regressor_cls = MagicMock()

        with patch.object(model_types, "RandomizedSearchCV", return_value=mock_search) as mock_search_cls, \
             patch.object(model_types, "_lgbm_estimator_classes", return_value=(mock_classifier_cls, mock_regressor_cls)):
            estimator, params = adapter.tune_and_fit(_df(), pd.Series([0, 1, 0, 1]))

        assert mock_search_cls.call_args.kwargs["scoring"] is model_types._binary_log_loss_scorer
        mock_classifier_cls.assert_called_with(
            objective="binary", verbosity=-1, random_state=model_types._LGBM_RANDOM_STATE, num_leaves=31,
        )
        assert estimator is mock_fitted
        assert params == {"num_leaves": 31}

    def test_regressor_tune_and_fit_searches_with_regression_objective_and_rmse_scoring(self):
        adapter = model_types.LightGBMRegressorAdapter()
        mock_search = MagicMock()
        mock_search.best_params_ = {"num_leaves": 63}
        mock_search.best_score_ = -1.5
        mock_search.cv_results_ = {"mean_test_score": [-1.5], "params": [{"num_leaves": 63}]}
        mock_fitted = MagicMock()
        mock_classifier_cls = MagicMock()
        mock_regressor_cls = MagicMock(return_value=mock_fitted)

        with patch.object(model_types, "RandomizedSearchCV", return_value=mock_search) as mock_search_cls, \
             patch.object(model_types, "_lgbm_estimator_classes", return_value=(mock_classifier_cls, mock_regressor_cls)):
            estimator, params = adapter.tune_and_fit(_df(), pd.Series([1.0, 2.0, 3.0, 4.0]))

        assert mock_search_cls.call_args.kwargs["scoring"] == "neg_root_mean_squared_error"
        mock_regressor_cls.assert_called_with(
            objective="regression", verbosity=-1, random_state=model_types._LGBM_RANDOM_STATE, num_leaves=63,
        )
        assert estimator is mock_fitted
        assert params == {"num_leaves": 63}

    def test_classifier_predict_returns_positive_class_probability(self):
        adapter = model_types.LightGBMClassifierAdapter()
        mock_estimator = MagicMock()
        mock_estimator.predict_proba.return_value = np.array([[0.3, 0.7], [0.9, 0.1]])

        result = adapter.predict(mock_estimator, _df(2))

        assert list(result) == [0.7, 0.1]

    def test_regressor_predict_returns_the_continuous_value_directly(self):
        adapter = model_types.LightGBMRegressorAdapter()
        mock_estimator = MagicMock()
        mock_estimator.predict.return_value = np.array([12.5, 8.0])

        result = adapter.predict(mock_estimator, _df(2))

        assert list(result) == [12.5, 8.0]

    def test_feature_importances_are_unsigned_and_sorted_descending(self):
        adapter = model_types.LightGBMRegressorAdapter()
        mock_estimator = MagicMock()
        mock_estimator.feature_importances_ = np.array([1.0, 5.0])

        importances = adapter.feature_importances(mock_estimator, ["a", "b"])

        assert list(importances.items()) == [("b", 5.0), ("a", 1.0)]

    def test_classifier_feature_importances_are_sorted_descending(self):
        mock_estimator = MagicMock()
        mock_estimator.feature_importances_ = np.array([2.0, 7.0, 3.0])

        importances = model_types.LightGBMClassifierAdapter().feature_importances(mock_estimator, ["a", "b", "c"])

        assert list(importances) == ["b", "c", "a"]

    def test_estimator_classes_come_from_the_lightgbm_package_at_call_time(self):
        fake_lightgbm = types.SimpleNamespace(LGBMClassifier="classifier-cls", LGBMRegressor="regressor-cls")

        with patch.dict(sys.modules, {"lightgbm": fake_lightgbm}):
            assert model_types._lgbm_estimator_classes() == ("classifier-cls", "regressor-cls")

    def test_serialize_and_deserialize_round_trip_via_joblib(self):
        # _JoblibSerializedAdapter's shared behavior, same as
        # TestLogisticRegressionAdapter's own round-trip test -- proves
        # LightGBM's adapters get it for free the same way, no lightgbm
        # import needed since joblib just pickles whatever object it's
        # handed.
        adapter = model_types.LightGBMClassifierAdapter()
        fake_model = {"not": "really a model, just picklable"}

        raw = adapter.serialize(fake_model)
        result = adapter.deserialize(raw)

        assert result == fake_model


class TestAdaptersRegistry:
    def test_registry_is_keyed_by_model_card_algorithm_name(self):
        assert set(model_types.ADAPTERS) == {
            "xgboost", "logistic_regression", "elastic_net",
            "random_forest_classifier", "random_forest_regressor",
            "mlp_classifier", "mlp_regressor",
            "lightgbm_classifier", "lightgbm_regressor",
        }

    def test_xgboost_entry_needs_no_task_to_serve(self):
        # Serving only ever calls predict/serialize/deserialize/
        # feature_importances -- never tune_and_fit -- so the registry's
        # shared instance is safe to use for both a classifier-task and a
        # regressor-task promoted model without knowing which.
        assert model_types.ADAPTERS["xgboost"].task is None


class TestCandidateFactories:
    def test_classifier_candidates_cover_every_classifier_algorithm(self):
        assert [type(c) for c in model_types.classifier_candidates()] == [
            model_types.XGBoostClassifierAdapter, model_types.LogisticRegressionAdapter,
            model_types.RandomForestClassifierAdapter, model_types.MLPClassifierAdapter,
            model_types.LightGBMClassifierAdapter,
        ]

    def test_regressor_candidates_cover_every_regressor_algorithm(self):
        assert [type(c) for c in model_types.regressor_candidates()] == [
            model_types.XGBoostRegressorAdapter, model_types.ElasticNetAdapter,
            model_types.RandomForestRegressorAdapter, model_types.MLPRegressorAdapter,
            model_types.LightGBMRegressorAdapter,
        ]

    def test_lightgbm_can_be_left_out(self):
        assert model_types.LightGBMClassifierAdapter not in map(type, model_types.classifier_candidates(include_lightgbm=False))
        assert model_types.LightGBMRegressorAdapter not in map(type, model_types.regressor_candidates(include_lightgbm=False))

    def test_every_call_builds_fresh_instances(self):
        first, second = model_types.classifier_candidates(), model_types.classifier_candidates()
        assert all(a is not b for a, b in zip(first, second))


class TestPipelineAdapter:
    def test_a_subclass_must_build_its_own_pipeline(self):
        adapter = model_types._PipelineAdapter()

        with pytest.raises(NotImplementedError):
            adapter._build_pipeline()
