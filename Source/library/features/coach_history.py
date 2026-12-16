"""
Head-coach record features, every one as of kickoff: built from completed
games strictly before the event, so a game's own result never feeds its
own row. Shared by training (coach_columns_by_event, one chronological
pass) and live serving (live_coach_columns), so both compute the same
numbers.

"Career" spans every stored game the coach is credited with. Ties count
as half a win. A side whose coach can't be identified gets None for all
of its columns; a known coach with no qualifying games gets 0 games and
a None win rate.

`resolve(event, side, team_id)` names the coach: a stable key (an ESPN
coach id, a CFBD coach name) or None.
"""
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass

CoachResolver = Callable[[dict, str, str], str | None]

_SIDE_RECORDS = ("career", "season", "team", "vs_opponent", "career_vs_opponent")
_SHARED_RECORDS = ("head_to_head", "career_head_to_head")
SIDE_COLUMNS = tuple(
    f"{side}_coach_{record}_{stat}"
    for side in ("home", "away") for record in _SIDE_RECORDS for stat in ("win_pct", "games")
)
SHARED_COLUMNS = tuple(f"coach_{record}_{stat}" for record in _SHARED_RECORDS for stat in ("win_pct", "games"))
COACH_COLUMNS = SIDE_COLUMNS + SHARED_COLUMNS


@dataclass
class _Record:
    wins: float = 0.0
    games: int = 0

    def add(self, result: float) -> None:
        self.wins += result
        self.games += 1


def _columns(prefix: str, record: _Record | None) -> dict:
    games = record.games if record else 0
    return {f"{prefix}_win_pct": record.wins / games if games else None, f"{prefix}_games": games}


def empty_columns() -> dict:
    return dict.fromkeys(COACH_COLUMNS)


def _participants(event: dict) -> tuple[dict, dict] | None:
    by_role = {p.get("role"): p for p in event.get("participants", [])}
    home, away = by_role.get("home"), by_role.get("away")
    return (home, away) if home is not None and away is not None else None


def _home_result(home: dict, away: dict) -> float | None:
    home_score = (home.get("result") or {}).get("score")
    away_score = (away.get("result") or {}).get("score")
    if home_score is None or away_score is None:
        return None
    return 0.5 if home_score == away_score else float(home_score > away_score)


class CoachLedger:
    """Every coach's running records, keyed so each feature is one lookup."""

    def __init__(self):
        self._records: dict[tuple, _Record] = defaultdict(_Record)

    def _keys(self, coach: str, team: str, opponent: str, season) -> dict[str, tuple]:
        return {
            "career": ("career", coach),
            "season": ("season", coach, season),
            "team": ("team", coach, team),
            "vs_opponent": ("vs_opponent", coach, team, opponent),
            "career_vs_opponent": ("career_vs_opponent", coach, opponent),
        }

    def _shared_keys(self, home_coach: str, away_coach: str, home_id: str, away_id: str) -> dict[str, tuple]:
        return {
            "head_to_head": ("head_to_head", home_coach, home_id, away_coach, away_id),
            "career_head_to_head": ("career_head_to_head", home_coach, away_coach),
        }

    def columns(self, home_coach: str | None, away_coach: str | None, home_id: str, away_id: str, season) -> dict:
        row = empty_columns()
        for side, coach, team, opponent in (("home", home_coach, home_id, away_id), ("away", away_coach, away_id, home_id)):
            if coach is None:
                continue
            for name, key in self._keys(coach, team, opponent, season).items():
                row.update(_columns(f"{side}_coach_{name}", self._records.get(key)))
        if home_coach is not None and away_coach is not None:
            for name, key in self._shared_keys(home_coach, away_coach, home_id, away_id).items():
                row.update(_columns(f"coach_{name}", self._records.get(key)))
        return row

    def record(self, home_coach: str | None, away_coach: str | None, home_id: str, away_id: str, season, home_result: float) -> None:
        for coach, team, opponent, result in (
            (home_coach, home_id, away_id, home_result), (away_coach, away_id, home_id, 1.0 - home_result),
        ):
            if coach is None:
                continue
            for key in self._keys(coach, team, opponent, season).values():
                self._records[key].add(result)
        if home_coach is not None and away_coach is not None:
            self._records[("head_to_head", home_coach, home_id, away_coach, away_id)].add(home_result)
            self._records[("head_to_head", away_coach, away_id, home_coach, home_id)].add(1.0 - home_result)
            self._records[("career_head_to_head", home_coach, away_coach)].add(home_result)
            self._records[("career_head_to_head", away_coach, home_coach)].add(1.0 - home_result)


def _side_coaches(event: dict, home: dict, away: dict, resolve: CoachResolver) -> tuple[str | None, str | None]:
    return resolve(event, "home", home["entity_id"]), resolve(event, "away", away["entity_id"])


def _fold(ledger: CoachLedger, event: dict, resolve: CoachResolver) -> None:
    sides = _participants(event)
    if sides is None:
        return
    result = _home_result(*sides)
    if result is None:
        return
    home, away = sides
    ledger.record(*_side_coaches(event, home, away, resolve), home["entity_id"], away["entity_id"], event.get("season"), result)


def coach_columns_by_event(events: Iterable[dict], resolve: CoachResolver) -> dict[str, dict]:
    """{event_key: coach columns} for every event, in one chronological pass."""
    ledger = CoachLedger()
    rows = {}
    for event in sorted(events, key=lambda e: e.get("event_date", "")):
        sides = _participants(event)
        if sides is None:
            continue
        home, away = sides
        rows[event["event_key"]] = ledger.columns(
            *_side_coaches(event, home, away, resolve), home["entity_id"], away["entity_id"], event.get("season"),
        )
        _fold(ledger, event, resolve)
    return rows


# The last ledger built, reused while a prediction batch shares the same
# events list, date and resolver. Holding the list and resolver keeps
# their ids from being reused by other objects.
_last_ledger: dict = {}


def _ledger_before(events: list[dict], event_date: str, resolve: CoachResolver) -> CoachLedger:
    cached = _last_ledger.get("entry")
    if cached is not None:
        cached_events, cached_resolve, cached_date, cached_len, ledger = cached
        if cached_events is events and cached_resolve is resolve and cached_date == event_date and cached_len == len(events):
            return ledger
    ledger = CoachLedger()
    for past in events:
        if past.get("event_date", "") < event_date:
            _fold(ledger, past, resolve)
    _last_ledger["entry"] = (events, resolve, event_date, len(events), ledger)
    return ledger


def live_coach_columns(events: list[dict], event: dict, resolve: CoachResolver) -> dict:
    """Coach columns for one upcoming event, from every completed game
    dated before it."""
    sides = _participants(event)
    if sides is None:
        return empty_columns()
    ledger = _ledger_before(events, event["event_date"], resolve)
    home, away = sides
    return ledger.columns(*_side_coaches(event, home, away, resolve), home["entity_id"], away["entity_id"], event.get("season"))


def event_coach_id(event: dict, side: str, _team_id: str) -> str | None:
    """The coach ingest stored on the event itself (pre-game, see
    library.normalize.pregame). A resolve(event, side, team_id) for this
    module; the event names its own coach, so the team isn't needed."""
    coach_id = event.get(f"{side}_coach_id")
    return str(coach_id) if coach_id is not None else None


def fill_rows(rows: list[dict], columns_by_event: dict[str, dict]) -> list[dict]:
    """Fills each feature row's coach columns from coach_columns_by_event."""
    for row in rows:
        row.update(columns_by_event.get(row.get("event_key")) or {})
    return rows
