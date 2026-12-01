"""
One adapter per trainable algorithm, used by both training
(library.ml.backtest.run_backtest) and serving
(Source/aws-lambdas/nfl/predict/model_loader.py) so neither side hardcodes
which algorithm a given model_name's promoted version happens to be.

LightGBMClassifierAdapter/LightGBMRegressorAdapter import the `lightgbm`
package lazily, inside their own methods, so importing this module never
requires lightgbm to be installed.

predict() always returns positive-class probability for a
classification-task target, or the predicted continuous value for a
regression-task target. Every method operates on a pandas DataFrame,
whether that's a many-row training/holdout frame or a single-row live
prediction.

XGBoostAdapter's `estimator` is always a raw xgb.Booster, never the
sklearn XGBClassifier/XGBRegressor wrapper -- tune_and_fit uses the
sklearn wrapper internally (RandomizedSearchCV needs it) but converts to a
Booster via get_booster() before returning, so predict/serialize/
deserialize/feature_importances only ever handle one representation. A
single XGBoostAdapter() instance (task=None) covers serving's algorithm
registry for both classifier and regressor model cards.
"""
import io
import logging
import os
import types
from typing import Any, NamedTuple, Optional, Protocol

import joblib
import numpy as np
import pandas as pd
import xgboost as xgb
from sklearn.compose import TransformedTargetRegressor
from sklearn.ensemble import RandomForestClassifier, RandomForestRegressor
from sklearn.impute import SimpleImputer
from sklearn.linear_model import ElasticNet, LogisticRegression
from sklearn.metrics import log_loss
from sklearn.model_selection import GridSearchCV, RandomizedSearchCV, TimeSeriesSplit
from sklearn.neural_network import MLPClassifier, MLPRegressor
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

logger = logging.getLogger("model-training")

# Every RandomizedSearchCV-based adapter below batches its search in
# roughly this fraction of its own max_iter -- the same 10% granularity
# _log_search_convergence's own first checkpoint already uses, so
# "converged by the first checkpoint" (the common case, confirmed across
# a full day of real NCAA MBB training runs -- see project-... memory)
# also means "stopped after the first batch" here.
_EARLY_STOP_BATCH_FRACTION = 0.1
_EARLY_STOP_MIN_BATCH_SIZE = 5

# How many consecutive batches may pass with no meaningful improvement
# before the search gives up early. Deliberately generous, not tuned to
# the common case: one real run that day (an xgboost_classifier win-
# probability target) found a further improvement only in its very last
# batch, after well over 100 iterations with no improvement -- see
# _run_randomized_search_with_early_stopping's own docstring for the
# full reasoning. A smaller patience would save more compute but risks
# repeating exactly that miss.
_EARLY_STOP_PATIENCE_BATCHES = 4

# Relative, not absolute -- scoring scale varies wildly by target
# (log-loss scores sit around -0.5, RMSE scores for some score/prop
# targets sit around -10 to -20), so a single fixed absolute threshold
# would be meaningless for one scale or the other. 0.05% mirrors the
# smallest genuine improvement seen in a real run that day (a log-loss
# delta from -0.51512 to -0.51486, a ~0.05% relative change) -- small
# enough to still count that as real, not just floating-point/CV noise.
_EARLY_STOP_MIN_RELATIVE_IMPROVEMENT = 0.0005

# scikit-learn's own "neg_log_loss" scoring string infers its label set
# from each individual CV fold's own y_true -- fine for a normal-sized
# dataset, but a fold from a genuinely tiny one (see _time_series_splits'
# own docstring: PGA's cup-win-probability has only 7 training rows total)
# can easily land on a single class, on its validation side (labels=[0, 1]
# scores it anyway) or its training side (a classifier that saw one class
# gives the other no chance). Every classifier adapter below is binary, so
# this applies everywhere it's used.
def _binary_log_loss_scorer(estimator, X, y) -> float:
    positive = np.zeros(len(X))
    for column, label in enumerate(estimator.classes_):
        if label == 1:
            positive = np.asarray(estimator.predict_proba(X))[:, column]
    return -float(log_loss(y, np.clip(positive, _MIN_CLASS_PROBABILITY, 1 - _MIN_CLASS_PROBABILITY), labels=[0, 1]))


# The same floor log_loss itself clips to.
_MIN_CLASS_PROBABILITY = float(np.finfo(np.float64).eps)


def _time_series_splits(n_splits: int, n_samples: int) -> int:
    """TimeSeriesSplit requires n_samples > n_splits. A shared constant
    (8) sized for every target's typical, much larger training set can
    still exceed a genuinely tiny target's own row count -- e.g. PGA's
    cup-win-probability (one Ryder/Presidents Cup a year, 6 training
    rows after the chronological split). Clamps down to the largest
    split count the data can
    actually support. Floored at 2 -- TimeSeriesSplit's own minimum,
    and the smallest split count that still means anything as
    cross-validation. A caller with fewer than 3 samples can't satisfy
    even that floor; raises rather than silently forcing an invalid
    TimeSeriesSplit, since scikit-learn's own error at that point
    (folds=2 &gt; samples=2) is no clearer than the one this exists to
    avoid."""
    if n_samples < 3:
        raise ValueError(
            f"Not enough rows ({n_samples}) to cross-validate at all (need at least 3) -- "
            "this target's training set is too small for hyperparameter search."
        )
    return max(2, min(n_splits, n_samples - 1))


def _run_randomized_search_with_early_stopping(
    estimator, param_distributions: dict, X: pd.DataFrame, y: pd.Series,
    scoring, cv, max_iter: int, random_state: int, n_jobs: int, verbose: int, label: str,
) -> types.SimpleNamespace:
    """Runs RandomizedSearchCV in batches of roughly _EARLY_STOP_BATCH_
    FRACTION * max_iter iterations, instead of one n_iter=max_iter call,
    stopping once _EARLY_STOP_PATIENCE_BATCHES consecutive batches fail
    to beat the best score seen so far by more than
    _EARLY_STOP_MIN_RELATIVE_IMPROVEMENT.

    scikit-learn has no native "stop once converged" mode for
    RandomizedSearchCV -- unlike epoch-based training, each candidate
    draw is an independent random sample, not a step along a
    monotonically improving trajectory, so "no improvement in the last N
    draws" is a real but IMPERFECT signal: the next random draw is
    exactly as likely to be the lucky one as the first was, regardless of
    how many unlucky draws came before it. Confirmed both sides of that
    tradeoff directly from a full day of real NCAA MBB training runs (see
    project-... memory): every regressor target plateaued within the
    first 1-2 batches (10-20% of its own budget), but one classifier
    target found a further (small, ~0.05% relative) improvement only in
    its very last batch -- exactly the failure mode too-small a patience
    would hit. The patience/relative-improvement thresholds above are set
    to still catch that case, not just the common one.

    Each batch uses a different random_state (offset by its own batch
    index) so batches don't repeat the same draw sequence. Returns a
    RandomizedSearchCV-shaped object (best_params_/best_score_/
    cv_results_) so every existing call site (the final refit,
    _log_search_convergence) works unchanged."""
    batch_size = max(_EARLY_STOP_MIN_BATCH_SIZE, round(max_iter * _EARLY_STOP_BATCH_FRACTION))
    best_score = None
    best_params: dict | None = None
    all_scores: list[float] = []
    all_params: list[dict] = []
    stale_batches = 0
    iterations_run = 0

    for batch_index, start in enumerate(range(0, max_iter, batch_size)):
        n_iter_this_batch = min(batch_size, max_iter - start)
        search = RandomizedSearchCV(
            estimator, param_distributions=param_distributions, n_iter=n_iter_this_batch,
            scoring=scoring, cv=cv, random_state=random_state + batch_index,
            verbose=verbose, n_jobs=n_jobs,
        )
        search.fit(X, y)
        iterations_run += n_iter_this_batch
        all_scores.extend(search.cv_results_["mean_test_score"])
        all_params.extend(search.cv_results_["params"])

        threshold = best_score + abs(best_score) * _EARLY_STOP_MIN_RELATIVE_IMPROVEMENT if best_score is not None else float("-inf")
        if search.best_score_ > threshold:
            best_score = search.best_score_
            best_params = search.best_params_
            stale_batches = 0
        else:
            stale_batches += 1

        if stale_batches >= _EARLY_STOP_PATIENCE_BATCHES:
            logger.info(
                "%s search stopped early: %d/%d iterations run, no meaningful improvement over the last %d batches",
                label, iterations_run, max_iter, stale_batches,
            )
            break

    if best_params is None:
        raise ValueError(f"{label} search had no finite score in {iterations_run} iterations")
    return types.SimpleNamespace(
        best_params_=best_params, best_score_=best_score,
        cv_results_={"mean_test_score": all_scores, "params": all_params},
    )


def _log_search_convergence(label: str, search) -> None:
    """Logs the best score the search had found so far at several
    checkpoints through its trial order, from search.cv_results_. Works
    on both a real RandomizedSearchCV and
    _run_randomized_search_with_early_stopping's own return shape.
    Assumes a "neg_*" scoring metric (neg_log_loss/
    neg_root_mean_squared_error), so higher (less negative) is always
    better.

    Best-effort, never raises -- this is a diagnostic-only side effect of
    an already-successful search.fit()."""
    try:
        scores = np.maximum.accumulate(search.cv_results_["mean_test_score"])
        n = len(scores)
        checkpoints = sorted({max(1, round(n * frac)) for frac in (0.1, 0.25, 0.5, 0.75, 1.0)})
        summary = ", ".join(f"{c}/{n}={scores[c - 1]:.5f}" for c in checkpoints)
        logger.info("%s search convergence (best score so far, at iteration/total): %s", label, summary)
    except Exception:
        logger.debug("Couldn't summarize search convergence for %s", label, exc_info=True)


class ModelAdapter(Protocol):
    algorithm: str
    artifact_filename: str

    def fit(self, X_train: pd.DataFrame, y_train: pd.Series, params: dict, sample_weight=None) -> Any:
        """Fits this algorithm with fixed hyperparameters (tune_and_fit's own final step)."""

    def tune_and_fit(self, X_train: pd.DataFrame, y_train: pd.Series) -> tuple[Any, dict]:
        """Searches this algorithm's own hyperparameter space and returns
        (fitted estimator, best hyperparameters) -- the search strategy
        (grid vs. randomized, CV splitter, scoring rule) is entirely this
        algorithm's own concern. Training-only; serving never calls this."""

    def predict(self, estimator: Any, X: pd.DataFrame) -> np.ndarray: ...

    def feature_importances(self, estimator: Any, feature_columns: list[str]) -> dict[str, float]: ...

    def serialize(self, estimator: Any) -> bytes: ...

    def deserialize(self, raw: bytes) -> Any: ...


class XGBoostAdapter:
    """Concrete on its own for serving (predict/serialize/deserialize/
    feature_importances need no task information) -- tune_and_fit raises
    if called without a task; training goes through the classification/
    regression subclasses below, which set self.task before delegating
    here."""

    algorithm = "xgboost"
    artifact_filename = "model.xgb"

    def __init__(self, task: str | None = None):
        self.task = task

    def tune_and_fit(self, X_train: pd.DataFrame, y_train: pd.Series) -> tuple[xgb.Booster, dict]:
        raise NotImplementedError("Use XGBoostClassifierAdapter or XGBoostRegressorAdapter to train.")

    def predict(self, estimator: xgb.Booster, X: pd.DataFrame) -> np.ndarray:
        # feature_names must match the booster's training column order.
        matrix = xgb.DMatrix(X.to_numpy(dtype=float), feature_names=list(X.columns))
        return estimator.predict(matrix)

    def feature_importances(self, estimator: xgb.Booster, feature_columns: list[str]) -> dict[str, float]:
        # get_score() only returns features that appear in at least one
        # split; missing ones default to 0.0.
        raw_importances = estimator.get_score(importance_type="gain")
        return dict(sorted(
            ((col, float(raw_importances.get(col, 0.0))) for col in feature_columns),
            key=lambda kv: kv[1], reverse=True,
        ))

    def serialize(self, estimator: xgb.Booster) -> bytes:
        return estimator.save_raw()

    def deserialize(self, raw: bytes) -> xgb.Booster:
        booster = xgb.Booster()
        booster.load_model(bytearray(raw))
        return booster


# Shared search space across classifier and regressor. max_depth floors
# at 2, not 1: a depth-1 stump can't model any feature interaction.
_XGB_PARAM_DISTRIBUTIONS = {
    "max_depth": [2, 3, 4, 5, 6, 7, 8, 9],
    "n_estimators": [50, 100, 200, 300, 400, 450, 500, 550, 600, 750],
    "learning_rate": [0.001, 0.002, 0.003, 0.005, 0.007, 0.01, 0.02, 0.05, 0.1, 0.2],
    "min_child_weight": [1, 3, 5, 7, 10, 15, 20],
    "subsample": [0.4, 0.45, 0.5, 0.55, 0.6, 0.65, 0.7, 0.8, 0.9, 1.0],
    "colsample_bytree": [0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0],
}
_XGB_SEARCH_ITERATIONS = 250
_XGB_CV_SPLITS = 8
_XGB_RANDOM_STATE = 42

class XGBoostClassifierAdapter(XGBoostAdapter):
    def __init__(self):
        super().__init__(task="classification")

    def tune_and_fit(self, X_train: pd.DataFrame, y_train: pd.Series) -> tuple[xgb.Booster, dict]:
        search = _run_randomized_search_with_early_stopping(
            xgb.XGBClassifier(objective="binary:logistic", eval_metric="logloss", n_jobs=1),
            param_distributions=_XGB_PARAM_DISTRIBUTIONS,
            X=X_train, y=y_train,
            scoring=_binary_log_loss_scorer,
            cv=TimeSeriesSplit(n_splits=_time_series_splits(_XGB_CV_SPLITS, len(X_train))),
            max_iter=_XGB_SEARCH_ITERATIONS,
            random_state=_XGB_RANDOM_STATE,
            verbose=10,
            n_jobs=-1,
            label="xgboost_classifier",
        )
        _log_search_convergence("xgboost_classifier", search)
        return self.fit(X_train, y_train, search.best_params_), search.best_params_

    def fit(self, X_train: pd.DataFrame, y_train: pd.Series, params: dict, sample_weight=None) -> xgb.Booster:
        model = xgb.XGBClassifier(objective="binary:logistic", eval_metric="logloss", **params)
        model.fit(X_train, y_train, sample_weight=sample_weight)
        return model.get_booster()


class XGBoostRegressorAdapter(XGBoostAdapter):
    def __init__(self):
        super().__init__(task="regression")

    def tune_and_fit(self, X_train: pd.DataFrame, y_train: pd.Series) -> tuple[xgb.Booster, dict]:
        search = _run_randomized_search_with_early_stopping(
            xgb.XGBRegressor(objective="reg:squarederror", n_jobs=1),
            param_distributions=_XGB_PARAM_DISTRIBUTIONS,
            X=X_train, y=y_train,
            scoring="neg_root_mean_squared_error",
            cv=TimeSeriesSplit(n_splits=_time_series_splits(_XGB_CV_SPLITS, len(X_train))),
            max_iter=_XGB_SEARCH_ITERATIONS,
            random_state=_XGB_RANDOM_STATE,
            verbose=10,
            n_jobs=-1,
            label="xgboost_regressor",
        )
        _log_search_convergence("xgboost_regressor", search)
        return self.fit(X_train, y_train, search.best_params_), search.best_params_

    def fit(self, X_train: pd.DataFrame, y_train: pd.Series, params: dict, sample_weight=None) -> xgb.Booster:
        model = xgb.XGBRegressor(objective="reg:squarederror", **params)
        model.fit(X_train, y_train, sample_weight=sample_weight)
        return model.get_booster()


class _JoblibSerializedAdapter:
    """Shared serialize/deserialize for every adapter whose estimator is a
    plain scikit-learn object (a Pipeline, in every case below) --
    picklable via joblib, unlike XGBoostAdapter's raw Booster bytes.
    Doesn't cover tune_and_fit/predict/feature_importances, which differ
    per algorithm and (for a classifier/regressor pair of the same
    algorithm) per task -- predict_proba only exists on a classifier."""

    artifact_filename = "model.joblib"

    def serialize(self, estimator) -> bytes:
        buffer = io.BytesIO()
        joblib.dump(estimator, buffer)
        return buffer.getvalue()

    def deserialize(self, raw: bytes):
        return joblib.load(io.BytesIO(raw))


class _PipelineAdapter(_JoblibSerializedAdapter):
    """An adapter whose estimator is _build_pipeline() with a final "model" step."""

    def _build_pipeline(self) -> Pipeline:
        raise NotImplementedError

    def fit(self, X_train: pd.DataFrame, y_train: pd.Series, params: dict, sample_weight=None) -> Pipeline:
        model = self._build_pipeline().set_params(**{f"model__{k}": v for k, v in params.items()})
        model.fit(X_train, y_train, **({} if sample_weight is None else {"model__sample_weight": sample_weight}))
        return model


# Exhaustive, not randomized -- 32 combinations is cheap enough to search
# in full, unlike XGBoost's much larger space above. liblinear supports
# both penalties without the extra l1_ratio parameter elasticnet would
# need. Denser around 0.01-1 than the decade-spaced tail ends -- that's
# typically where a log-loss-vs-C curve bends, so it's worth resolving
# more finely than the extremes, which mostly just confirm the curve has
# flattened out.
_LOGISTIC_PARAM_GRID = {
    "model__C": [0.001, 0.003, 0.01, 0.03, 0.05, 0.1, 0.2, 0.3, 0.5, 1, 2, 3, 5, 10, 30, 100],
    "model__penalty": ["l1", "l2"],
}
_LOGISTIC_CV_SPLITS = 8
_LOGISTIC_RANDOM_STATE = 42


class LogisticRegressionAdapter(_PipelineAdapter):
    """A classification-only candidate for win-probability-type targets.
    scikit-learn's LogisticRegression can't handle NaN or differently
    scaled features natively, and L1/L2 regularization penalizes
    coefficient magnitude, so an unscaled feature gets penalized unevenly
    just for having a bigger raw scale. Median imputation and
    standardization are both steps in the pipeline, fit only on the
    training slice, so the fitted Pipeline can run directly on raw
    (NaN-containing) X at predict time."""

    algorithm = "logistic_regression"

    def _build_pipeline(self) -> Pipeline:
        return Pipeline([
            ("impute", SimpleImputer(strategy="median")),
            ("scale", StandardScaler()),
            ("model", LogisticRegression(solver="liblinear", max_iter=1000, random_state=_LOGISTIC_RANDOM_STATE)),
        ], memory=None)

    def tune_and_fit(self, X_train: pd.DataFrame, y_train: pd.Series) -> tuple[Pipeline, dict]:
        search = GridSearchCV(
            self._build_pipeline(),
            param_grid=_LOGISTIC_PARAM_GRID,
            scoring=_binary_log_loss_scorer,
            cv=TimeSeriesSplit(n_splits=_time_series_splits(_LOGISTIC_CV_SPLITS, len(X_train))),
            verbose=10,
            n_jobs=-1,
        )
        search.fit(X_train, y_train)
        # Strips the pipeline step prefix ("model__C" -> "C").
        best_params = {key.removeprefix("model__"): value for key, value in search.best_params_.items()}
        return self.fit(X_train, y_train, best_params), best_params

    def predict(self, estimator: Pipeline, X: pd.DataFrame) -> np.ndarray:
        return estimator.predict_proba(X)[:, 1]

    def feature_importances(self, estimator: Pipeline, feature_columns: list[str]) -> dict[str, float]:
        # Standardized coefficients: signed (positive raises the predicted
        # probability, negative lowers it) and comparable across features
        # since every input was standardized to the same scale.
        coefficients = estimator.named_steps["model"].coef_[0]
        return dict(sorted(
            zip(feature_columns, (float(c) for c in coefficients)),
            key=lambda kv: abs(kv[1]), reverse=True,
        ))


_ELASTIC_NET_PARAM_GRID = {
    "model__alpha": [0.001, 0.003, 0.01, 0.03, 0.1, 0.3, 1.0, 3.0, 10.0],
    "model__l1_ratio": [0.1, 0.3, 0.5, 0.7, 0.9, 0.95, 0.99],
}
_ELASTIC_NET_CV_SPLITS = 8
_ELASTIC_NET_RANDOM_STATE = 42


class ElasticNetAdapter(_PipelineAdapter):
    algorithm = "elastic_net"

    def _build_pipeline(self) -> Pipeline:
        return Pipeline([
            ("impute", SimpleImputer(strategy="median")),
            ("scale", StandardScaler()),
            ("model", ElasticNet(alpha=1.0, l1_ratio=0.5, max_iter=5000, random_state=_ELASTIC_NET_RANDOM_STATE)),
        ], memory=None)

    def tune_and_fit(self, X_train: pd.DataFrame, y_train: pd.Series) -> tuple[Pipeline, dict]:
        search = GridSearchCV(
            self._build_pipeline(),
            param_grid=_ELASTIC_NET_PARAM_GRID,
            scoring="neg_root_mean_squared_error",
            cv=TimeSeriesSplit(n_splits=_time_series_splits(_ELASTIC_NET_CV_SPLITS, len(X_train))),
            verbose=10,
            n_jobs=-1,
        )
        search.fit(X_train, y_train)
        best_params = {key.removeprefix("model__"): value for key, value in search.best_params_.items()}
        return self.fit(X_train, y_train, best_params), best_params

    def predict(self, estimator: Pipeline, X: pd.DataFrame) -> np.ndarray:
        return estimator.predict(X)

    def feature_importances(self, estimator: Pipeline, feature_columns: list[str]) -> dict[str, float]:
        coefficients = estimator.named_steps["model"].coef_
        return dict(sorted(
            zip(feature_columns, (float(c) for c in coefficients)),
            key=lambda kv: abs(kv[1]), reverse=True,
        ))


# Bagged trees: each tree is fit independently on a bootstrap resample,
# then averaged/voted, rather than each tree correcting the last one's
# residuals. max_samples caps how much of the training slice each tree's
# bootstrap draw sees, bounding per-tree fit cost. max_features has no
# None option: an uncapped draw (every split considering every feature)
# is pure cost with no variance-reduction benefit.
_RF_N_ESTIMATORS = (100, 200, 300, 400, 500, 600)
_RF_MAX_FEATURES = ("sqrt", "log2")
_RF_MAX_SAMPLES = (0.4, 0.5, 0.6, 0.7, 0.85)


class _RandomForestSearchPlan(NamedTuple):
    """How the search runs for a training set of at least `min_rows` rows.
    There is no unlimited depth: with a high n_estimators it can OOM-kill
    the task on its largest fold."""
    min_rows: int
    cv_splits: int
    max_depths: tuple[int, ...]
    min_samples_leaves: tuple[int, ...]


# Largest first. A forest's cost grows with its rows, and so does how
# little a single fold or a single leaf's worth of rows tells it: a big
# training set gets fewer folds (each is still large enough to rank
# candidates), no shallow trees (they underfit it) and no tiny leaves or
# 30-deep trees (the slowest forests there are, and the least likely to
# generalize). A small one keeps the widest search; it is cheap at any
# setting.
_RF_SEARCH_PLANS = (
    _RandomForestSearchPlan(min_rows=100_000, cv_splits=4, max_depths=(8, 10, 15, 20), min_samples_leaves=(8, 16, 32, 64)),
    _RandomForestSearchPlan(min_rows=25_000, cv_splits=6, max_depths=(6, 8, 10, 15, 20), min_samples_leaves=(4, 8, 16, 32)),
    _RandomForestSearchPlan(min_rows=0, cv_splits=8, max_depths=(4, 6, 8, 10, 15, 20, 30), min_samples_leaves=(1, 2, 4, 8)),
)


def random_forest_search_plan(n_rows: int) -> _RandomForestSearchPlan:
    """The plan for a training set of `n_rows` rows."""
    return next(plan for plan in _RF_SEARCH_PLANS if n_rows >= plan.min_rows)


def _rf_param_distributions(plan: _RandomForestSearchPlan) -> dict:
    return {
        "model__n_estimators": list(_RF_N_ESTIMATORS),
        "model__max_depth": list(plan.max_depths),
        "model__min_samples_leaf": list(plan.min_samples_leaves),
        "model__max_features": list(_RF_MAX_FEATURES),
        "model__max_samples": list(_RF_MAX_SAMPLES),
    }


def _available_cpus() -> int:
    """The vCPUs this process may run on (the training task's own, not the host's)."""
    affinity = getattr(os, "sched_getaffinity", None)
    return len(affinity(0)) if affinity else (os.cpu_count() or 1)


# _run_randomized_search_with_early_stopping's batch size scales with
# this ceiling (max_iter * _EARLY_STOP_BATCH_FRACTION) -- raising it also
# raises RF's early-stop patience window in absolute iterations, not just
# the ceiling itself.
_RF_SEARCH_ITERATIONS = 70
_RF_RANDOM_STATE = 42


class _RandomForestAdapterBase(_PipelineAdapter):
    _estimator_cls: Optional[type] = None
    _scoring = None

    def _build_pipeline(self, n_jobs: int = 1) -> Pipeline:
        # No StandardScaler -- trees split on raw thresholds. SimpleImputer
        # is still needed since scikit-learn's tree ensembles don't handle
        # NaN natively.
        return Pipeline([
            ("impute", SimpleImputer(strategy="median")),
            ("model", self._estimator_cls(random_state=_RF_RANDOM_STATE, n_jobs=n_jobs)),
        ], memory=None)

    def fit(self, X_train: pd.DataFrame, y_train: pd.Series, params: dict, sample_weight=None) -> Pipeline:
        """A fit outside the search has the task to itself, so it grows its
        trees on every vCPU. The saved model goes back to one thread, which
        is all a serving Lambda should use."""
        model = self._build_pipeline(n_jobs=_available_cpus()).set_params(**{f"model__{k}": v for k, v in params.items()})
        model.fit(X_train, y_train, **({} if sample_weight is None else {"model__sample_weight": sample_weight}))
        return model.set_params(model__n_jobs=1)

    def tune_and_fit(self, X_train: pd.DataFrame, y_train: pd.Series) -> tuple[Pipeline, dict]:
        plan = random_forest_search_plan(len(X_train))
        folds = _time_series_splits(plan.cv_splits, len(X_train))
        # One worker per CV fold bounds how many forests peak in memory at
        # once (this is the most memory-hungry candidate); each forest then
        # grows its trees on the vCPUs the workers leave free.
        threads_per_fit = max(1, _available_cpus() // folds)
        logger.info(
            "%s search on %d rows: %d folds, %d threads per fit, max_depth %d-%d, min_samples_leaf %d-%d",
            self.algorithm, len(X_train), folds, threads_per_fit,
            plan.max_depths[0], plan.max_depths[-1], plan.min_samples_leaves[0], plan.min_samples_leaves[-1],
        )
        search = _run_randomized_search_with_early_stopping(
            self._build_pipeline(n_jobs=threads_per_fit),
            param_distributions=_rf_param_distributions(plan),
            X=X_train, y=y_train,
            scoring=self._scoring,
            cv=TimeSeriesSplit(n_splits=folds),
            max_iter=_RF_SEARCH_ITERATIONS,
            random_state=_RF_RANDOM_STATE,
            verbose=10,
            n_jobs=folds,
            label=self.algorithm,
        )
        _log_search_convergence(self.algorithm, search)
        best_params = {key.removeprefix("model__"): value for key, value in search.best_params_.items()}
        return self.fit(X_train, y_train, best_params), best_params

    def feature_importances(self, estimator: Pipeline, feature_columns: list[str]) -> dict[str, float]:
        importances = estimator.named_steps["model"].feature_importances_
        return dict(sorted(
            zip(feature_columns, (float(v) for v in importances)),
            key=lambda kv: kv[1], reverse=True,
        ))


class RandomForestClassifierAdapter(_RandomForestAdapterBase):
    algorithm = "random_forest_classifier"
    _estimator_cls = RandomForestClassifier
    _scoring = staticmethod(_binary_log_loss_scorer)

    def predict(self, estimator: Pipeline, X: pd.DataFrame) -> np.ndarray:
        return estimator.predict_proba(X)[:, 1]


class RandomForestRegressorAdapter(_RandomForestAdapterBase):
    algorithm = "random_forest_regressor"
    _estimator_cls = RandomForestRegressor
    _scoring = "neg_root_mean_squared_error"

    def predict(self, estimator: Pipeline, X: pd.DataFrame) -> np.ndarray:
        return estimator.predict(X)


# A small neural net, kept small (max 64 units) and regularized
# (early_stopping, an alpha search) since the current dataset size would
# let a bigger network overfit.
_MLP_PARAM_DISTRIBUTIONS = {
    "hidden_layer_sizes": [(32,), (64,), (32, 16), (64, 32)],
    "alpha": [0.0001, 0.001, 0.01, 0.1],
    "learning_rate_init": [0.001, 0.003, 0.01],
}
_MLP_SEARCH_ITERATIONS = 40
_MLP_CV_SPLITS = 8
_MLP_RANDOM_STATE = 42


class _MLPAdapterBase(_PipelineAdapter):
    _estimator_cls: Optional[type] = None
    _scoring = None
    # Where the network's own hyperparameters sit in the pipeline.
    _param_prefix = "model__"

    def _network(self):
        return self._estimator_cls(max_iter=2000, early_stopping=True, random_state=_MLP_RANDOM_STATE)

    def _build_pipeline(self) -> Pipeline:
        return Pipeline([
            ("impute", SimpleImputer(strategy="median")),
            ("scale", StandardScaler()),
            ("model", self._network()),
        ], memory=None)

    def fit(self, X_train: pd.DataFrame, y_train: pd.Series, params: dict, sample_weight=None) -> Pipeline:
        prefix = self._param_prefix.removeprefix("model__")
        return super().fit(X_train, y_train, {f"{prefix}{k}": v for k, v in params.items()}, sample_weight)

    def tune_and_fit(self, X_train: pd.DataFrame, y_train: pd.Series) -> tuple[Pipeline, dict]:
        search = _run_randomized_search_with_early_stopping(
            self._build_pipeline(),
            param_distributions={f"{self._param_prefix}{k}": v for k, v in _MLP_PARAM_DISTRIBUTIONS.items()},
            X=X_train, y=y_train,
            scoring=self._scoring,
            cv=TimeSeriesSplit(n_splits=_time_series_splits(_MLP_CV_SPLITS, len(X_train))),
            max_iter=_MLP_SEARCH_ITERATIONS,
            random_state=_MLP_RANDOM_STATE,
            verbose=10,
            n_jobs=-1,
            label=self.algorithm,
        )
        _log_search_convergence(self.algorithm, search)
        best_params = {key.removeprefix(self._param_prefix): value for key, value in search.best_params_.items()}
        return self.fit(X_train, y_train, best_params), best_params

    def feature_importances(self, _estimator: Pipeline, _feature_columns: list[str]) -> dict[str, float]:
        # MLPs have no native feature-importance concept the way trees or
        # linear coefficients do; an empty dict is honest about that.
        return {}


class MLPClassifierAdapter(_MLPAdapterBase):
    algorithm = "mlp_classifier"
    _estimator_cls = MLPClassifier
    _scoring = staticmethod(_binary_log_loss_scorer)

    def predict(self, estimator: Pipeline, X: pd.DataFrame) -> np.ndarray:
        return estimator.predict_proba(X)[:, 1]


class MLPRegressorAdapter(_MLPAdapterBase):
    """Trains on a standardized target (a network can't reach an output like
    115 points from weights near 0 before early stopping ends it);
    predictions come back in the target's own units."""

    algorithm = "mlp_regressor"
    _estimator_cls = MLPRegressor
    _scoring = "neg_root_mean_squared_error"
    _param_prefix = "model__regressor__"

    def _network(self):
        return TransformedTargetRegressor(regressor=super()._network(), transformer=StandardScaler())

    def predict(self, estimator: Pipeline, X: pd.DataFrame) -> np.ndarray:
        return estimator.predict(X)


# Histogram-based gradient boosting: native missing-value handling, no
# imputer needed, joblib-serializable sklearn wrapper unlike XGBoost's raw
# Booster. `lightgbm` is imported lazily here so this module doesn't
# require it installed.
def _lgbm_estimator_classes():
    import lightgbm as lgb
    return lgb.LGBMClassifier, lgb.LGBMRegressor


_LGBM_PARAM_DISTRIBUTIONS = {
    "max_depth": [-1, 3, 4, 5, 6, 7, 8, 9],
    "num_leaves": [15, 31, 63, 127],
    "n_estimators": [50, 100, 200, 300, 400, 500],
    "learning_rate": [0.005, 0.01, 0.02, 0.05, 0.1, 0.2],
    "min_child_samples": [5, 10, 20, 30, 50],
    "subsample": [0.5, 0.6, 0.7, 0.8, 0.9, 1.0],
    "colsample_bytree": [0.5, 0.6, 0.7, 0.8, 0.9, 1.0],
}
# Doubled from 200, 2026-08-22 -- same reasoning as _RF_SEARCH_
# ITERATIONS just above: early stopping makes a higher ceiling nearly
# free for the many targets that already converge early. This space is
# especially large (207,360 combinations -- even the new 400-iteration
# ceiling covers under 0.2% of it), and a live run that day (NCAA MBB
# score-model) only found its best score at the very last checkpoint of
# the old 200-iteration budget, with another run still improving at the
# 100/200 (50%) checkpoint.
_LGBM_SEARCH_ITERATIONS = 400
_LGBM_CV_SPLITS = 8
_LGBM_RANDOM_STATE = 42


class LightGBMClassifierAdapter(_JoblibSerializedAdapter):
    algorithm = "lightgbm_classifier"

    def tune_and_fit(self, X_train: pd.DataFrame, y_train: pd.Series) -> tuple[Any, dict]:
        lgbm_classifier_cls, _ = _lgbm_estimator_classes()
        search = _run_randomized_search_with_early_stopping(
            lgbm_classifier_cls(objective="binary", n_jobs=1, verbosity=-1, random_state=_LGBM_RANDOM_STATE),
            param_distributions=_LGBM_PARAM_DISTRIBUTIONS,
            X=X_train, y=y_train,
            scoring=_binary_log_loss_scorer,
            cv=TimeSeriesSplit(n_splits=_time_series_splits(_LGBM_CV_SPLITS, len(X_train))),
            max_iter=_LGBM_SEARCH_ITERATIONS,
            random_state=_LGBM_RANDOM_STATE,
            verbose=10,
            n_jobs=-1,
            label="lightgbm_classifier",
        )
        _log_search_convergence("lightgbm_classifier", search)
        return self.fit(X_train, y_train, search.best_params_), search.best_params_

    def fit(self, X_train: pd.DataFrame, y_train: pd.Series, params: dict, sample_weight=None) -> Any:
        lgbm_classifier_cls, _ = _lgbm_estimator_classes()
        model = lgbm_classifier_cls(objective="binary", verbosity=-1, random_state=_LGBM_RANDOM_STATE, **params)
        model.fit(X_train, y_train, sample_weight=sample_weight)
        return model

    def predict(self, estimator, X: pd.DataFrame) -> np.ndarray:
        return estimator.predict_proba(X)[:, 1]

    def feature_importances(self, estimator, feature_columns: list[str]) -> dict[str, float]:
        importances = estimator.feature_importances_
        return dict(sorted(
            zip(feature_columns, (float(v) for v in importances)),
            key=lambda kv: kv[1], reverse=True,
        ))


class LightGBMRegressorAdapter(_JoblibSerializedAdapter):
    algorithm = "lightgbm_regressor"

    def tune_and_fit(self, X_train: pd.DataFrame, y_train: pd.Series) -> tuple[Any, dict]:
        _, lgbm_regressor_cls = _lgbm_estimator_classes()
        search = _run_randomized_search_with_early_stopping(
            lgbm_regressor_cls(objective="regression", n_jobs=1, verbosity=-1, random_state=_LGBM_RANDOM_STATE),
            param_distributions=_LGBM_PARAM_DISTRIBUTIONS,
            X=X_train, y=y_train,
            scoring="neg_root_mean_squared_error",
            cv=TimeSeriesSplit(n_splits=_time_series_splits(_LGBM_CV_SPLITS, len(X_train))),
            max_iter=_LGBM_SEARCH_ITERATIONS,
            random_state=_LGBM_RANDOM_STATE,
            verbose=10,
            n_jobs=-1,
            label="lightgbm_regressor",
        )
        _log_search_convergence("lightgbm_regressor", search)
        return self.fit(X_train, y_train, search.best_params_), search.best_params_

    def fit(self, X_train: pd.DataFrame, y_train: pd.Series, params: dict, sample_weight=None) -> Any:
        _, lgbm_regressor_cls = _lgbm_estimator_classes()
        model = lgbm_regressor_cls(objective="regression", verbosity=-1, random_state=_LGBM_RANDOM_STATE, **params)
        model.fit(X_train, y_train, sample_weight=sample_weight)
        return model

    def predict(self, estimator, X: pd.DataFrame) -> np.ndarray:
        return estimator.predict(X)

    def feature_importances(self, estimator, feature_columns: list[str]) -> dict[str, float]:
        importances = estimator.feature_importances_
        return dict(sorted(
            zip(feature_columns, (float(v) for v in importances)),
            key=lambda kv: kv[1], reverse=True,
        ))


# Keyed by model_card["algorithm"]. Serving dispatches a promoted model
# card's "algorithm" field through this registry to deserialize/predict
# it. Only covers predict/serialize/deserialize/feature_importances;
# training scripts build their candidate lists from classifier_candidates/
# regressor_candidates below instead. XGBoostAdapter's
# predict/serialize/deserialize are identical regardless of task, so one
# shared instance covers both here; every other algorithm needs a
# distinct registry entry per task.
ADAPTERS: dict[str, ModelAdapter] = {
    "xgboost": XGBoostAdapter(),
    "logistic_regression": LogisticRegressionAdapter(),
    "elastic_net": ElasticNetAdapter(),
    "random_forest_classifier": RandomForestClassifierAdapter(),
    "random_forest_regressor": RandomForestRegressorAdapter(),
    "mlp_classifier": MLPClassifierAdapter(),
    "mlp_regressor": MLPRegressorAdapter(),
    "lightgbm_classifier": LightGBMClassifierAdapter(),
    "lightgbm_regressor": LightGBMRegressorAdapter(),
}


def classifier_candidates(*, include_lightgbm: bool = True) -> list[ModelAdapter]:
    """A fresh classification-task candidate tournament for run_backtest."""
    candidates = [
        XGBoostClassifierAdapter(),
        LogisticRegressionAdapter(),
        RandomForestClassifierAdapter(),
        MLPClassifierAdapter(),
    ]
    if include_lightgbm:
        candidates.append(LightGBMClassifierAdapter())
    return candidates


def regressor_candidates(*, include_lightgbm: bool = True) -> list[ModelAdapter]:
    """A fresh regression-task candidate tournament for run_backtest."""
    candidates = [
        XGBoostRegressorAdapter(),
        ElasticNetAdapter(),
        RandomForestRegressorAdapter(),
        MLPRegressorAdapter(),
    ]
    if include_lightgbm:
        candidates.append(LightGBMRegressorAdapter())
    return candidates
