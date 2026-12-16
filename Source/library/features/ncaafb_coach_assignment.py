"""
Which head coach led an NCAAFB team in a given game, from CFBD's
season-coach lists (library.storage.ncaafb_coach_cache). CFBD has no
per-game coach, only each coach's games at a school per season, so:

- A finished season (its entries carry game counts) hands games out in
  hire-date order: the earlier-hired coach takes the team's first N
  games of the season, the next coach the following ones.
- A season still in progress (CFBD lists every coach at 0 games until it
  ends) credits the latest coach hired on or before the game date.
- A team-season CFBD doesn't list falls back to the name ingest stored on
  the event.
"""
from bisect import bisect_left
from collections import defaultdict

from library.features.coach_history import CoachResolver


def _coach_name(coach: dict) -> str | None:
    return f"{coach.get('firstName', '')} {coach.get('lastName', '')}".strip() or None


def _entries_by_team_season(season_coaches: dict[int, list[dict]]) -> dict[tuple[int, str], list[tuple[str, str, int]]]:
    """{(season, team_id): [(hire_date, name, games), ...]} in hire-date order."""
    entries = defaultdict(list)
    for season, coaches in season_coaches.items():
        for coach in coaches:
            for team_id, entry in _coach_season_entries(coach, season):
                entries[(season, team_id)].append(entry)
    return {key: sorted(value) for key, value in entries.items()}


def _coach_season_entries(coach: dict, season: int):
    """(team_id, (hire_date, name, games)) for each team the coach led in `season`."""
    name = _coach_name(coach)
    if name is None:
        return
    for entry in coach.get("seasons", []):
        if entry.get("year") == season and entry.get("teamId") is not None:
            yield str(entry["teamId"]), (coach.get("hireDate") or "", name, entry.get("games") or 0)


def _game_dates_by_team_season(events: list[dict]) -> dict[tuple[int, str], list[str]]:
    dates = defaultdict(list)
    for event in events:
        for participant in event.get("participants", []):
            if participant.get("entity_id") is not None:
                dates[(event.get("season"), str(participant["entity_id"]))].append(event.get("event_date", ""))
    return {key: sorted(value) for key, value in dates.items()}


def _by_game_count(entries: list[tuple[str, str, int]], game_index: int) -> str:
    covered = 0
    for _, name, games in entries:
        covered += games
        if game_index < covered:
            return name
    return entries[-1][1]


def _by_hire_date(entries: list[tuple[str, str, int]], event_date: str) -> str:
    hired = [name for hire_date, name, _ in entries if hire_date[:10] <= event_date[:10]]
    return hired[-1] if hired else entries[0][1]


def coach_resolver(season_coaches: dict[int, list[dict]], events: list[dict]) -> CoachResolver:
    """resolve(event, side, team_id) for coach_history, over `events` (the
    completed games that set each team's game order within a season)."""
    entries_by_team_season = _entries_by_team_season(season_coaches)
    game_dates = _game_dates_by_team_season(events)

    def resolve(event: dict, side: str, team_id: str) -> str | None:
        key = (event.get("season"), str(team_id))
        entries = entries_by_team_season.get(key)
        if not entries:
            return event.get(f"{side}_coach_name")
        if len(entries) == 1:
            return entries[0][1]
        if any(games for _, _, games in entries):
            return _by_game_count(entries, bisect_left(game_dates.get(key, []), event.get("event_date", "")))
        return _by_hire_date(entries, event.get("event_date", ""))

    return resolve
