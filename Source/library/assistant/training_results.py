"""
The admin agent's training results: which models promoted a new version in
a date range, and how each promotion beat the version before it. A
promotion writes a new model card (with its promotion_decision: the
challenger's score, the champion it replaced, the metric and the margin it
had to clear) and moves the model's current.json pointer, so the cards
from the current version back through every version trained in the range
are that range's promotions. A model whose current card is older was
trained but kept its champion -- or, while a run is still going, may not
have finished yet.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date

from botocore.exceptions import ClientError

from library.storage.model_artifacts import current_version_key, model_artifact_key

CARD = "model_card.json"
# Versions read back per model: more than one run's promotions of one model.
MAX_VERSIONS_BACK = 6
READERS = 16


def _read(s3, key: str) -> dict | None:
    """The JSON at key, None when it's missing. The role may list only folder
    names, so S3 can answer a missing key with AccessDenied instead of 404."""
    try:
        return s3.get_json_or_none(key)
    except ClientError as error:
        if error.response["Error"]["Code"] in ("AccessDenied", "403"):
            return None
        raise


def _card(s3, sport: str, model: str, version: int) -> dict | None:
    return _read(s3, model_artifact_key(sport, model, version, CARD))


def _promotion_row(sport: str, model: str, card: dict) -> dict:
    decision = card.get("promotion_decision") or {}
    row = {"sport": sport, "model": model, "version": card.get("version"), "algorithm": card.get("algorithm"),
           "promoted_at_utc": (card.get("trained_at") or "")[:16].replace("T", " ")}
    metric = card.get("candidates_ranked_by")
    if metric:
        row["metric"] = metric
    for key, name in (("challenger", "new_score"), ("champion", "previous_score"), ("champion_version", "previous_version"), ("required_margin", "required_margin")):
        if decision.get(key) is not None:
            row[name] = round(decision[key], 4) if isinstance(decision[key], float) else decision[key]
    if decision and decision.get("champion") is None:
        row["first_version"] = True
    return row


def _model_history(s3, sport: str, model: str, start: date, end: date) -> tuple[list[dict], dict | None] | None:
    """(promotions in the range, newest first; the current card's summary
    when none were), or None for a folder with no promoted version."""
    pointer = _read(s3, current_version_key(sport, model))
    if not pointer:
        return None
    version = pointer["version"]
    promotions, current = [], None
    for back in range(MAX_VERSIONS_BACK):
        if version - back < 1:
            break
        card = _card(s3, sport, model, version - back)
        if not card:
            break
        day = (card.get("trained_at") or "")[:10]
        if back == 0:
            current = {"sport": sport, "model": model, "version": card.get("version"), "last_promoted_utc": day}
        if not day or day < start.isoformat():
            break
        if day <= end.isoformat():
            promotions.append(_promotion_row(sport, model, card))
    return promotions, None if promotions else current


def _folders(s3, sport: str) -> list[str]:
    return s3.list_prefixes(f"{sport}/")


def report(s3, sports: list[str], start: date, end: date, running: list[str] | None = None) -> dict:
    """running: start times of training runs in the range that haven't finished."""
    with ThreadPoolExecutor(max_workers=READERS) as pool:
        folders = list(pool.map(lambda s: (s, _folders(s3, s)), sports))
        candidates = [(sport, model) for sport, names in folders for model in names]
        found = list(pool.map(lambda p: _model_history(s3, p[0], p[1], start, end), candidates))
    histories = {pair: history for pair, history in zip(candidates, found) if history is not None}
    pairs = list(histories)
    promotions = [row for found_rows, _ in histories.values() for row in found_rows]
    kept = [current for _, current in histories.values() if current]
    by_sport = {}
    for sport in sports:
        models = {model for s, model in pairs if s == sport}
        promoted = {r["model"] for r in promotions if r["sport"] == sport}
        if models:
            by_sport[sport] = {"models": len(models), "promoted": len(promoted), "kept_champion": len(models) - len(promoted)}
    result = {
        "start_date": start.isoformat(), "end_date": end.isoformat(),
        "summary": {"models": len(pairs), "models_promoted": len({(r["sport"], r["model"]) for r in promotions}),
                    "promotions": len(promotions)},
        "by_sport": by_sport,
        "promotions": sorted(promotions, key=lambda r: (r["sport"], r["model"], -(r["version"] or 0))),
        "kept_champion": sorted(kept, key=lambda r: (r["sport"], r["model"])),
        "note": ("A promotion is a new version that beat the model's previous champion on metric (new_score vs previous_score, "
                 "by at least required_margin). Dates are UTC. Models not listed under promotions kept their champion."),
    }
    if running:
        result["still_running"] = (f"Training started at {', '.join(running)} (UTC) is still running: models not yet trained in it "
                                   "may still promote, so these counts can grow.")
    return result
