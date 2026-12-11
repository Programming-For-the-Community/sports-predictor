from library.features.ncaafb_coach_assignment import coach_resolver


def _coach(first, last, hire_date, season, team_id, games):
    return {
        "firstName": first, "lastName": last, "hireDate": hire_date,
        "seasons": [{"year": season, "teamId": team_id, "school": "X", "games": games}],
    }


def _game(key, date, season, home="213", away="99"):
    return {
        "event_key": key, "event_date": date, "season": season,
        "participants": [{"entity_id": home, "role": "home"}, {"entity_id": away, "role": "away"}],
    }


# Penn State 2025 as CFBD reports it: Franklin 6 games, then Smith 7.
SPLIT_2025 = {2025: [
    _coach("Terry", "Smith", "2025-10-12T00:00:00.000Z", 2025, 213, 7),
    _coach("James", "Franklin", "2014-01-11T00:00:00.000Z", 2025, 213, 6),
]}
GAMES_2025 = [_game(f"g{i}", f"2025-09-{i + 1:02d}", 2025) for i in range(13)]


def test_finished_season_hands_out_games_in_hire_date_order():
    resolve = coach_resolver(SPLIT_2025, GAMES_2025)
    assert [resolve(g, "home", "213") for g in GAMES_2025[:6]] == ["James Franklin"] * 6
    assert [resolve(g, "home", "213") for g in GAMES_2025[6:]] == ["Terry Smith"] * 7


def test_games_past_the_listed_counts_go_to_the_last_coach():
    resolve = coach_resolver(SPLIT_2025, GAMES_2025)
    assert resolve(_game("bowl", "2025-12-30", 2025), "home", "213") == "Terry Smith"


def test_season_in_progress_uses_latest_hire_on_or_before_the_game():
    in_progress = {2025: [
        _coach("Terry", "Smith", "2025-10-12T00:00:00.000Z", 2025, 213, 0),
        _coach("James", "Franklin", "2014-01-11T00:00:00.000Z", 2025, 213, 0),
    ]}
    resolve = coach_resolver(in_progress, [])
    assert resolve(_game("a", "2025-10-04", 2025), "home", "213") == "James Franklin"
    assert resolve(_game("b", "2025-10-18", 2025), "home", "213") == "Terry Smith"


def test_single_coach_season():
    resolve = coach_resolver({2025: [_coach("Brian", "Kelly", "2021-11-30", 2025, 99, 0)]}, [])
    assert resolve(_game("a", "2025-09-01", 2025), "away", "99") == "Brian Kelly"


def test_unlisted_team_season_falls_back_to_the_event_name():
    resolve = coach_resolver({}, [])
    event = {**_game("a", "2025-09-01", 2025), "home_coach_name": "Stored Name"}
    assert resolve(event, "home", "213") == "Stored Name"
    assert resolve(event, "away", "99") is None
