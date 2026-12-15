"""
ESPN-response-to-project-schema normalizers shared across every sport that
uses the ESPN site API. Each function accepts the raw ESPN dict plus the
caller's sport string so the same logic works for NFL, NBA, NCAA, etc.

Sport-specific behaviour -- such as which stat keys pack two numbers into
one string -- is passed in by the caller via compound_key_splits rather
than hardcoded here.
"""
from library.normalize.odds import PREGAME_ODDS, scoreboard_odds
from library.normalize.pregame import INJURIES_AS_OF, is_completed, now_iso
from library.parsing import (
    parse_clock_to_seconds,
    parse_number,
    snake_case,
    us_eastern_date_from_iso,
)
from library.schema.keys import (
    entity_key,
    entity_team_key,
    event_key,
    player_key,
    team_key,
)


def team_to_entity(team: dict, sport: str) -> dict:
    team_id = str(team["id"])
    return {
        "entity_key": entity_key(sport, team_id, "team"),
        "entity_id": team_id,
        "sport": sport,
        "entity_type": "team",
        "name": team.get("displayName", team_id),
        "metadata": {
            "abbreviation": team.get("abbreviation"),
            "location": team.get("location"),
            "nickname": team.get("nickname") or team.get("name"),
            # Bare 6-digit hex, no "#" (e.g. "c8102e") -- frontend prefixes it.
            "color": team.get("color"),
        },
    }


# ESPN status.type.name values for a game that will never be played (or
# resume) under this event_id -- status.type.completed is False for all
# of these, same as a genuinely upcoming game, so without this a canceled/
# postponed game defaults to "scheduled" and sits there permanently.
# STATUS_UNCONTESTED is ESPN's status name for a game vacated because one
# side couldn't field a team, distinct from a genuine forfeit.
# ESPN box-score stat keys that pack two numbers into one string, per sport
# family -- passed to boxscore_to_player_game_stats/boxscore_to_team_game_stats.
# three_pointers_made/three_point_attempts match the sport registry's own
# player-prop TARGET_STAT names (Terraform/dynamodb-sport-registry.tf).
BASKETBALL_COMPOUND_KEY_SPLITS: dict[str, tuple[str, str]] = {
    "fieldGoalsMade-fieldGoalsAttempted": ("field_goals_made", "field_goal_attempts"),
    "threePointFieldGoalsMade-threePointFieldGoalsAttempted": ("three_pointers_made", "three_point_attempts"),
    "freeThrowsMade-freeThrowsAttempted": ("free_throws_made", "free_throw_attempts"),
}
FOOTBALL_PLAYER_COMPOUND_KEY_SPLITS: dict[str, tuple[str, str]] = {
    "completions/passingAttempts": ("completions", "passing_attempts"),
    "sacks-sackYardsLost": ("sacks_taken", "sack_yards_lost"),
    "fieldGoalsMade/fieldGoalAttempts": ("field_goals_made", "field_goal_attempts"),
    "extraPointsMade/extraPointAttempts": ("extra_points_made", "extra_point_attempts"),
}
FOOTBALL_TEAM_COMPOUND_KEY_SPLITS: dict[str, tuple[str, str]] = {
    "thirdDownEff": ("third_down_conversions", "third_down_attempts"),
    "fourthDownEff": ("fourth_down_conversions", "fourth_down_attempts"),
    "completionAttempts": ("completions", "pass_attempts"),
    "redZoneAttempts": ("red_zone_conversions", "red_zone_attempts"),
    "sacksYardsLost": ("sacks_taken", "sack_yards_lost"),
    "totalPenaltiesYards": ("penalties", "penalty_yards"),
}

_NON_PLAYED_STATUS_NAMES = {
    "STATUS_CANCELED", "STATUS_POSTPONED", "STATUS_SUSPENDED", "STATUS_FORFEIT", "STATUS_UNCONTESTED",
}


def _event_status(status: dict) -> str:
    status_type = status.get("type", {})
    if status_type.get("completed"):
        return "completed"
    if status_type.get("name") in _NON_PLAYED_STATUS_NAMES:
        return "canceled"
    return "scheduled"


MAX_POLL_RANK = 25
# ESPN's season.type for the postseason.
POSTSEASON_TYPE = 3


def _periods(competition: dict) -> int | None:
    """Periods played, overtime included; None before any linescores exist."""
    return max((len(c.get("linescores") or []) for c in competition["competitors"]), default=0) or None


def _poll_ranks(event: dict, competition: dict, sport: str) -> dict:
    """{home,away}_current_rank: the scoreboard's AP rank going into the
    game, for ranked sides only (99 means unranked). In a college basketball
    postseason game the same field is the tournament seed, stored as
    {home,away}_seed instead."""
    field = "seed" if sport == "ncaambb" and event["season"]["type"] == POSTSEASON_TYPE else "current_rank"
    ranks = {}
    for competitor in competition["competitors"]:
        rank = (competitor.get("curatedRank") or {}).get("current")
        if competitor.get("homeAway") in ("home", "away") and isinstance(rank, int) and 1 <= rank <= MAX_POLL_RANK:
            ranks[f"{competitor['homeAway']}_{field}"] = rank
    return ranks


def _pregame_odds(event: dict, competition: dict) -> dict | None:
    """Only a game that hasn't started: an in-progress one can carry live
    odds, and PipelineStorage.upsert_event keeps the line already on file."""
    if (event.get("status") or {}).get("type", {}).get("state") != "pre":
        return None
    return scoreboard_odds(competition)


def scoreboard_event_to_event_item(event: dict, sport: str) -> dict:
    competition = event["competitions"][0]
    participants = []
    for competitor in competition["competitors"]:
        participants.append({
            "entity_id": str(competitor["team"]["id"]),
            "role": competitor.get("homeAway", "unknown"),
            "result": {
                "score": parse_number(competitor.get("score", "0")),
                "won": bool(competitor.get("winner", False)),
            },
        })
    event_id = event["id"]
    # venue/weather come back on the same scoreboard response. weather is
    # frequently null, most reliably for indoor games.
    venue = competition.get("venue") or {}
    venue_address = venue.get("address") or {}
    weather = competition.get("weather") or {}
    item = {
        "event_key": event_key(sport, event_id),
        "event_id": event_id,
        "sport": sport,
        "event_type": "head_to_head",
        # US-Eastern calendar date, matching how ESPN's own scoreboard
        # buckets/displays this event -- a raw event["date"][:10] truncation
        # is off by one day for anything starting at/after 8pm Eastern
        # (see library.parsing.us_eastern_date_from_iso).
        "event_date": us_eastern_date_from_iso(event["date"]),
        # Full ISO 8601 timestamp, unlike event_date above -- kickoff time
        # of day is a feature input and lets the frontend sort/group by
        # actual kickoff, not just calendar day.
        "kickoff_time": event["date"],
        "status": _event_status(event.get("status", {})),
        "participants": participants,
        "season": event["season"]["year"],
        "season_type": event["season"]["type"],
        "week": event.get("week", {}).get("number"),
        "venue_indoor": venue.get("indoor"),
        "venue_name": venue.get("fullName"),
        "venue_city": venue_address.get("city"),
        "venue_state": venue_address.get("state"),
        "weather_temperature": weather.get("temperature"),
        # AccuWeather icon id, present only on a scheduled game's forecast.
        "weather_condition_id": parse_number(weather.get("conditionId")),
        "neutral_site": competition.get("neutralSite"),
        "periods": _periods(competition),
        # Sport-agnostic passthrough of ESPN's own per-competition flag --
        # always set (may be None on a sport/competition that doesn't
        # carry it), same "native ESPN field" treatment as venue_indoor
        # above, not the "omit if absent" treatment notes/coach/injuries
        # below get. First real consumer is NCAA MBB's is_conference_game
        # (library/features/ncaambb.py) -- true for both a regular-season
        # conference game AND a conference-tournament game, false for a
        # non-conference or NCAA-tournament game.
        "conference_competition": competition.get("conferenceCompetition"),
    }

    if (odds := _pregame_odds(event, competition)) is not None:
        item[PREGAME_ODDS] = odds

    item.update(_poll_ranks(event, competition, sport))

    # Sport-agnostic passthrough of ESPN's "notes" headline. Scoreboard
    # events carry it on the competition (competitions[0].notes); the
    # event-level key is a fallback. Stored as the raw headline string
    # rather than a parsed boolean; interpretation is left to whichever
    # sport's feature/serving code cares about it. Omitted when absent.
    notes = competition.get("notes") or event.get("notes") or []
    if tournament_headline := next((n.get("headline") for n in notes if n.get("headline")), None):
        item["tournament_note"] = tournament_headline

    # Coach/injuries/depth-chart are absent on any event not enriched by
    # ingest, or where that fetch failed, and are omitted rather than
    # written as None/empty. Coach is flattened into separate top-level
    # attributes; injuries/depth-chart stay as their own list/dict.
    #
    # injuries/depth-chart use `is not None` rather than a truthiness
    # check: an empty injuries list is real signal ("checked, nobody's
    # hurt"), not the same as "never checked".
    if home_coach := event.get("home_coach"):
        item["home_coach_id"] = home_coach.get("coach_id")
        item["home_coach_name"] = home_coach.get("coach_name")
        item["home_coach_experience"] = home_coach.get("experience")
        item["home_coach_season_win_pct"] = home_coach.get("season_win_pct")
        item["home_coach_career_playoff_win_pct"] = home_coach.get("career_playoff_win_pct")
    if away_coach := event.get("away_coach"):
        item["away_coach_id"] = away_coach.get("coach_id")
        item["away_coach_name"] = away_coach.get("coach_name")
        item["away_coach_experience"] = away_coach.get("experience")
        item["away_coach_season_win_pct"] = away_coach.get("season_win_pct")
        item["away_coach_career_playoff_win_pct"] = away_coach.get("career_playoff_win_pct")
    if (home_injuries := event.get("home_injuries")) is not None:
        item["home_injuries"] = home_injuries
    if (away_injuries := event.get("away_injuries")) is not None:
        item["away_injuries"] = away_injuries
    if injuries_as_of := event.get(INJURIES_AS_OF):
        item[INJURIES_AS_OF] = injuries_as_of
    if (home_depth_chart := event.get("home_depth_chart")) is not None:
        item["home_depth_chart"] = home_depth_chart
    if (away_depth_chart := event.get("away_depth_chart")) is not None:
        item["away_depth_chart"] = away_depth_chart

    return item


def _flatten_roster_athletes(raw_athletes: list) -> list[dict]:
    """Flattens either roster shape ESPN returns: grouped by position group
    (`[{"items": [athlete, ...]}, ...]`) or a flat list of athlete dicts.
    Detected per-entry rather than branched on sport."""
    flat = []
    for entry in raw_athletes:
        if "items" in entry:
            flat.extend(entry["items"])
        else:
            flat.append(entry)
    return flat


def roster_to_player_entities(roster: dict, sport: str) -> list[dict]:
    """Every player entity item for one team's current roster. Same item
    shape boxscore_to_player_game_stats produces, written through the same
    guarded PipelineStorage.upsert_player_entity.

    team_id_as_of comes from the roster payload's own "timestamp" field
    (truncated to a date), not "now" at normalize time, so it stays
    correct even if normalize processes this S3 object after ingest
    fetched it.

    Includes every player ESPN's roster response returns for the team,
    including IR/practice-squad-equivalent statuses where the sport has
    them -- a player on IR is still on this team.

    metadata.position is the athlete's specific position abbreviation
    ("QB"/"WR"/"CB" for NFL, "F"/"G"/"C" for NBA).
    """
    team_id = str(roster["team"]["id"])
    as_of_date = roster["timestamp"][:10]
    entities = []
    for athlete in _flatten_roster_athletes(roster.get("athletes", [])):
        entities.append({
            "entity_key": entity_key(sport, athlete["id"], "player"),
            "entity_id": athlete["id"],
            "sport": sport,
            "entity_type": "player",
            "name": athlete.get("displayName", ""),
            # Top-level (not nested in metadata) -- a GSI hash key
            # must be a top-level attribute. See dynamodb-entities.tf's
            # team-index.
            "team_key": entity_team_key(sport, team_id),
            "metadata": {
                "team_id": team_id,
                "team_id_as_of": as_of_date,
                "jersey": athlete.get("jersey"),
                "position": (athlete.get("position") or {}).get("abbreviation"),
            },
        })
    return entities


# ESPN's current-injury-report status vocabulary.
_CURRENT_INJURY_STATUSES = {"Questionable", "Doubtful", "Out"}


def league_team_ids(teams_response: dict) -> list[str]:
    """Every team id in a league's get_teams() response -- not derived from
    any date's scoreboard, so it works the same in the off-season or on a
    night with no games."""
    leagues = teams_response.get("sports", [{}])[0].get("leagues", [{}])
    teams = leagues[0].get("teams", []) if leagues else []
    return [t["team"]["id"] for t in teams if t.get("team", {}).get("id")]


def attach_injuries(events: list[dict], injuries_by_team: dict[str, list[dict]], as_of: str | None = None) -> None:
    """Sets home_injuries/away_injuries on each raw scoreboard event in
    place, from the same ingest run's roster fetch -- the fields
    scoreboard_event_to_event_item reads. A completed game gets none: its
    injuries stay the pre-game snapshot already on file (see
    library.normalize.pregame). A team missing from
    injuries_by_team (its roster fetch failed) leaves that side unset rather
    than an empty list, keeping "never checked" distinct from "checked,
    nobody's hurt". An event given either side's report is stamped
    injuries_as_of (as_of, default now)."""
    for evt in events:
        if is_completed(evt):
            continue
        competitions = evt.get("competitions") or [{}]
        for competitor in competitions[0].get("competitors", []):
            team_id = str(competitor.get("team", {}).get("id", ""))
            role = competitor.get("homeAway")
            if role not in ("home", "away") or team_id not in injuries_by_team:
                continue
            evt[f"{role}_injuries"] = injuries_by_team[team_id]
            evt[INJURIES_AS_OF] = as_of or now_iso()


def roster_to_head_coach(roster: dict) -> dict | None:
    """The team's head coach from a site-API roster response's top-level
    `coach` list, in the shape scoreboard_event_to_event_item reads from
    home_coach/away_coach; None when the roster lists no coach."""
    coach = next((c for c in roster.get("coach") or [] if c.get("id") is not None), None)
    if coach is None:
        return None
    return {
        "coach_id": str(coach["id"]),
        "coach_name": f"{coach.get('firstName', '')} {coach.get('lastName', '')}".strip() or None,
        "experience": coach.get("experience"),
    }


def attach_coaches(events: list[dict], coach_by_team: dict[str, dict]) -> None:
    """Sets home_coach/away_coach on each not-yet-completed raw scoreboard
    event in place; a completed game keeps the pre-game coach already on
    file (library.normalize.pregame)."""
    for evt in events:
        if is_completed(evt):
            continue
        competitions = evt.get("competitions") or [{}]
        for competitor in competitions[0].get("competitors", []):
            coach = coach_by_team.get(str(competitor.get("team", {}).get("id", "")))
            role = competitor.get("homeAway")
            if coach is not None and role in ("home", "away"):
                evt[f"{role}_coach"] = coach


def roster_to_team_injuries(roster: dict, current_statuses: frozenset[str] | set[str] = _CURRENT_INJURY_STATUSES) -> list[dict]:
    """Extracts each currently-injured athlete's status from a roster
    response. Some sports' site-API rosters embed `injuries` directly on
    each athlete, so no extra fetch is needed here. Returns
    [{"entity_id", "status"}, ...] with the raw ESPN status string
    unmapped (severity thresholding is a feature-layer concern).

    current_statuses is the sport's own status vocabulary to keep.

    Assumes a top-level "status" string per injury entry, with a fallback
    to a nested type.description shape.
    """
    result = []
    for athlete in _flatten_roster_athletes(roster.get("athletes", [])):
        athlete_id = athlete.get("id")
        if athlete_id is None:
            continue
        for injury in athlete.get("injuries") or []:
            status = injury.get("status") or (injury.get("type") or {}).get("description")
            if status not in current_statuses:
                continue
            result.append({"entity_id": athlete_id, "status": status})
    return result


def boxscore_to_player_game_stats(
    summary: dict,
    sport: str,
    compound_key_splits: dict[str, tuple[str, str]],
) -> tuple[list[dict], list[dict]]:
    """Returns (player_game_stats items, player entity items) for one game.

    compound_key_splits maps an ESPN stat key whose value packs two numbers
    into one string (e.g. "24/31") onto a pair of output field names. Keys
    absent from the map are snake-cased and stored as-is. A single athlete
    appearing in multiple stat categories is merged into one stat_line.

    Each returned player entity carries metadata.position, same field/shape
    roster_to_player_entities sets from the roster feed -- upsert_player_entity
    writes whichever of the two sources ran most recently as a full item
    replacement, not a merge, so omitting position here would blank out
    whatever a prior roster sync had already set.
    """
    header = summary["header"]
    event_id = header["id"]
    event_date = _event_date_from_header(header)

    stat_lines: dict[str, dict] = {}
    athlete_meta: dict[str, tuple] = {}
    athlete_team: dict[str, str] = {}

    for team_block in summary.get("boxscore", {}).get("players", []):
        team_id = str(team_block["team"]["id"])
        for category in team_block.get("statistics", []):
            # Some sports' categories are always named ("passing"/"rushing",
            # prefixed below); others have no "name" field at all (only a
            # display-label "names" array). Distinguish "genuinely unnamed"
            # (category.get("name") is None -- no prefix at all) from
            # "named" rather than defaulting a name in, since a fabricated
            # prefix would silently rename a stat key.
            raw_category_name = category.get("name")
            category_name = snake_case(raw_category_name) if raw_category_name is not None else None
            keys = category.get("keys", [])
            for athlete_entry in category.get("athletes", []):
                _merge_athlete_category_stats(
                    athlete_entry, team_id, category_name, keys, compound_key_splits,
                    stat_lines, athlete_meta, athlete_team,
                )

    return _build_player_items(sport, event_id, event_date, stat_lines, athlete_meta, athlete_team)


def _event_date_from_header(header: dict) -> str | None:
    for competition in header.get("competitions", []):
        if competition.get("date"):
            return us_eastern_date_from_iso(competition["date"])
    return None


def _stat_field(key: str, value, category_name: str | None, compound_key_splits: dict[str, tuple[str, str]]) -> dict:
    """One raw ESPN stat key/value pair -> {field_name: numeric_value} --
    either a compound "made/attempted"-shaped split, or a single
    snake-cased (optionally category-prefixed) field."""
    if key in compound_key_splits:
        first_name, second_name = compound_key_splits[key]
        sep = "/" if "/" in value else "-"
        parts = value.split(sep, 1)
        if len(parts) == 2:
            return {first_name: parse_number(parts[0]), second_name: parse_number(parts[1])}

    # Most ESPN stat keys already bake their category into the name itself
    # (category "passing", key "passingYards") -- snake-casing that and
    # then also prefixing the category would double it up into
    # "passing_passing_yards". Only prefix when the key doesn't already
    # carry it, so a bare key that would otherwise collide across
    # categories (category "interceptions"'s own "interceptions" key vs
    # "passing"'s "interceptions" key, defensive picks vs thrown picks)
    # still gets disambiguated.
    snake_key = snake_case(key)
    if category_name is None or snake_key == category_name or snake_key.startswith(f"{category_name}_"):
        field_name = snake_key
    else:
        field_name = f"{category_name}_{snake_key}"
    return {field_name: parse_number(value)}


def _merge_athlete_category_stats(
    athlete_entry: dict, team_id: str, category_name: str | None, keys: list, compound_key_splits: dict,
    stat_lines: dict[str, dict], athlete_meta: dict[str, tuple], athlete_team: dict[str, str],
) -> None:
    """Merges one athlete's own stat line for one category into
    stat_lines (keyed by athlete_id, accumulated across every category a
    multi-category athlete appears in) -- no-op for a DNP stub athlete
    with no "id" at all (just links/shortName), since no stat line is
    recoverable without one."""
    athlete = athlete_entry["athlete"]
    athlete_id = athlete.get("id")
    if athlete_id is None:
        return
    line = stat_lines.setdefault(athlete_id, {})
    athlete_team[athlete_id] = team_id
    athlete_meta[athlete_id] = (
        athlete.get("displayName", ""), athlete.get("jersey"),
        (athlete.get("position") or {}).get("abbreviation"),
    )
    for key, value in zip(keys, athlete_entry.get("stats", [])):
        line.update(_stat_field(key, value, category_name, compound_key_splits))


def _build_player_items(
    sport: str, event_id: str, event_date: str | None,
    stat_lines: dict[str, dict], athlete_meta: dict[str, tuple], athlete_team: dict[str, str],
) -> tuple[list[dict], list[dict]]:
    player_game_stats_items = []
    player_entities = []
    for athlete_id, line in stat_lines.items():
        display_name, jersey, position = athlete_meta[athlete_id]
        team_id = athlete_team[athlete_id]
        player_game_stats_items.append({
            "event_key": event_key(sport, event_id),
            "player_key": player_key(sport, athlete_id),
            "entity_id": athlete_id,
            "team_id": team_id,
            "event_date": event_date,
            "sport": sport,
            "stat_line": line,
        })
        player_entities.append({
            "entity_key": entity_key(sport, athlete_id, "player"),
            "entity_id": athlete_id,
            "sport": sport,
            "entity_type": "player",
            "name": display_name,
            # Top-level (not nested in metadata) -- a GSI hash key must be
            # a top-level attribute. See dynamodb-entities.tf's team-index.
            "team_key": entity_team_key(sport, team_id),
            "metadata": {
                "team_id": team_id,
                # This game's own event_date -- lets upsert_player_entity
                # guard against an out-of-order write clobbering a player's
                # team_id with a stale one.
                "team_id_as_of": event_date,
                "jersey": jersey,
                "position": position,
            },
        })
    return player_game_stats_items, player_entities


def boxscore_to_team_game_stats(
    summary: dict,
    sport: str,
    compound_key_splits: dict[str, tuple[str, str]],
) -> list[dict]:
    """Returns one team_game_stats item per team from a single game's box
    score -- ESPN's boxscore.teams section (turnovers, total yards, time
    of possession, third/fourth-down and red-zone efficiency, etc.).

    ESPN's team statistics are a flat list with no category grouping, so
    every stat name snake-cases to a unique field directly. compound_key_splits
    follows the same "one string packs two numbers" contract as the
    player-stats version, with team-level field names (e.g.
    "thirdDownEff": "3-9" -> conversions, attempts).

    ESPN's team statistics list contains "interceptions" twice with an
    identical value both times; the second occurrence just overwrites the
    first with the same number.
    """
    header = summary["header"]
    event_id = header["id"]
    event_date = _event_date_from_header(header)

    items = []
    for team_block in summary.get("boxscore", {}).get("teams", []):
        team_id = str(team_block["team"]["id"])
        line = _team_game_stats_line(team_block, compound_key_splits)
        items.append({
            "event_key": event_key(sport, event_id),
            "team_key": team_key(team_id),
            "team_id": team_id,
            "event_date": event_date,
            "sport": sport,
            "stat_line": line,
        })
    return items


def _team_stat_field(stat: dict, compound_key_splits: dict[str, tuple[str, str]]) -> dict:
    """One raw ESPN team stat entry -> {field_name: numeric_value} --
    either a compound "X-Y"-shaped split, the special-cased clock field, or
    a single snake-cased field."""
    name = stat.get("name", "")
    display_value = stat.get("displayValue")
    if name in compound_key_splits:
        first_name, second_name = compound_key_splits[name]
        sep = "/" if "/" in display_value else "-"
        parts = display_value.split(sep, 1)
        if len(parts) == 2:
            return {first_name: parse_number(parts[0]), second_name: parse_number(parts[1])}
    if name == "possessionTime":
        return {"possession_time_seconds": parse_clock_to_seconds(display_value)}
    return {snake_case(name): parse_number(display_value)}


def _team_game_stats_line(team_block: dict, compound_key_splits: dict[str, tuple[str, str]]) -> dict:
    """ESPN's team statistics list contains "interceptions" twice with an
    identical value both times; the second occurrence just overwrites the
    first with the same number."""
    line: dict = {}
    for stat in team_block.get("statistics", []):
        line.update(_team_stat_field(stat, compound_key_splits))
    return line
