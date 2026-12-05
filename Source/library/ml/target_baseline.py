"""
A baseline a regressor learns the correction to: a straight line fitted on
training rows and stored on the model card, which predictions add back.
  - {"kind": "elo_linear", "slope", "intercept"}: on home_elo - away_elo.
  - {"kind": "column_linear", "column", "slope", "intercept", "fill"}: on one
    feature column; a row missing it uses `fill`, the training rows' mean.
  - {"kind": "columns_linear", "columns", "slopes", "intercept", "fills"}: the
    same on several feature columns at once.
"""
import numpy as np
import pandas as pd

HOME_ELO = "home_elo"
AWAY_ELO = "away_elo"
MIN_BASELINE_ROWS = 30


def _elo_gap(X: pd.DataFrame) -> pd.Series:
    return X[HOME_ELO] - X[AWAY_ELO]


def fit_elo_linear(X: pd.DataFrame, y: pd.Series) -> dict | None:
    """None without both Elo columns or with fewer than MIN_BASELINE_ROWS rated rows."""
    if HOME_ELO not in X.columns or AWAY_ELO not in X.columns:
        return None
    gap = _elo_gap(X)
    rated = gap.notna() & y.notna()
    if rated.sum() < MIN_BASELINE_ROWS:
        return None
    slope, intercept = np.polyfit(gap[rated].to_numpy(dtype=float), y[rated].to_numpy(dtype=float), 1)
    return {"kind": "elo_linear", "slope": float(slope), "intercept": float(intercept)}


def fit_columns_linear(X: pd.DataFrame, y: pd.Series, columns: list[str]) -> dict | None:
    """Least squares on the rows that have every column. Columns absent from
    X are skipped; None when none are left or fewer than MIN_BASELINE_ROWS
    rows have them all."""
    present = [column for column in columns if column in X.columns]
    if not present:
        return None
    values = X[present].astype(float)
    known = values.notna().all(axis=1) & y.notna()
    if known.sum() < MIN_BASELINE_ROWS:
        return None
    design = np.column_stack([values[known].to_numpy(), np.ones(int(known.sum()))])
    coefficients, *_ = np.linalg.lstsq(design, y[known].to_numpy(dtype=float), rcond=None)
    return {
        "kind": "columns_linear", "columns": present, "slopes": [float(c) for c in coefficients[:-1]],
        "intercept": float(coefficients[-1]), "fills": [float(values.loc[known, c].mean()) for c in present],
    }


def apply(baseline: dict | None, X: pd.DataFrame) -> np.ndarray:
    """The baseline per row; zeros when `baseline` is None. An unrated elo_linear
    row gets the intercept."""
    if not baseline:
        return np.zeros(len(X))
    if baseline["kind"] == "columns_linear":
        values = X[baseline["columns"]].astype(float).fillna(dict(zip(baseline["columns"], baseline["fills"], strict=True)))
        return values.to_numpy(dtype=float) @ np.array(baseline["slopes"]) + baseline["intercept"]
    if baseline["kind"] == "column_linear":
        values = X[baseline["column"]].astype(float).fillna(baseline["fill"])
        return (baseline["slope"] * values + baseline["intercept"]).to_numpy(dtype=float)
    return (baseline["slope"] * _elo_gap(X).fillna(0.0) + baseline["intercept"]).to_numpy(dtype=float)
