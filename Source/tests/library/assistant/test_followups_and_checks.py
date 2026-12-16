import json
from datetime import UTC, datetime

import pytest
from _turn_fakes import ADMIN, ADMIN_USER, PUBLIC, SESSION, FakeMemory, FakeModel, _call, _response, _text, make_clients, run

from library.assistant import agent_core, history, preferences, turn_log


@pytest.fixture(autouse=True)
def _table_class(fake_table):
    global FakeTable
    FakeTable = fake_table


GAMES = json.dumps({"games": [{"matchup": "UTRGV at DAY", "tip_off_et": "7:00 PM", "pick_win_pct": 77},
                              {"matchup": "MILW at LR", "tip_off_et": "8:00 PM", "pick_win_pct": 64}]})


def _earlier_turn(results):
    payload = [{"conversational": {"content": {"text": "Tonight's games?"}, "role": "USER"}},
               {"conversational": {"content": {"text": "Two games tonight."}, "role": "ASSISTANT"}}]
    if results is not None:
        payload.append({"blob": json.dumps({"results": results})})
    return {"actor": "user-1", "session": SESSION, "eventTimestamp": datetime(2026, 11, 6, tzinfo=UTC), "payload": payload}


def test_a_turns_lookups_are_saved_with_it_for_the_next_question():
    memory = FakeMemory()
    model = FakeModel([_response(_call("find_games", {"sport": "ncaambb"}), stop="tool_use"), _response(_text("DAY 77% at 7:00 PM."))])
    clients, _ = make_clients(model, FakeTable(), memory=memory, tools={"find_games": {"ok": True, "result": json.loads(GAMES)}})

    run(PUBLIC, clients, "Tonight's games?")

    blob = json.loads(memory.created[0]["payload"][2]["blob"])
    assert blob["results"][0]["tool"] == "find_games"
    assert json.loads(blob["results"][0]["output"]) == json.loads(GAMES)


def test_a_reformat_reuses_the_previous_answers_data_without_a_lookup():
    memory = FakeMemory(events=[_earlier_turn([{"tool": "find_games", "input": {"sport": "ncaambb"}, "output": GAMES}])])
    table = "| Matchup | Tip-off (ET) | Win % |\n|---|---|---|\n| UTRGV at DAY | 7:00 PM | 77 |\n| MILW at LR | 8:00 PM | 64 |"
    model = FakeModel([_response(_text(table))])
    clients, invoked = make_clients(model, FakeTable(), memory=memory)

    events = run(PUBLIC, clients, "Put that in a table")

    assert events[-1]["text"] == table
    assert invoked == []
    sent = model.requests[0]["messages"][-1]["content"]
    assert "<earlier_results>" in sent
    assert '"tip_off_et": "7:00 PM"' in sent
    assert events[-1]["metrics"]["carried"] == 1
    # The reused data is kept for the next follow-up.
    assert json.loads(memory.created[0]["payload"][2]["blob"])["results"][0]["output"] == GAMES


def test_only_the_latest_turns_results_are_carried():
    old = _earlier_turn([{"tool": "find_games", "input": {}, "output": "{}"}])
    loaded = history.load_session(FakeMemory(events=[old] + [_earlier_turn(None)] * history.CARRY_TURNS), "m", "user-1", SESSION)
    assert loaded.results == []


def test_carried_results_keep_the_newest_that_fit():
    results = [{"tool": "a", "output": "x" * 30_000}, {"tool": "b", "output": "y" * 30_000}]
    assert [r["tool"] for r in history.carried(results)] == ["b"]


def test_a_bare_number_with_no_lookup_is_sent_back_for_one():
    model = FakeModel([_response(_text("0 PGA models promoted today.")), _response(_call("get_training_results", {}), stop="tool_use"),
                       _response(_text("2 PGA models promoted today."))])
    clients, invoked = make_clients(model, FakeTable())

    events = run(ADMIN, clients, "What about PGA?", token=ADMIN_USER)

    assert model.requests[1]["messages"][-1]["content"] == agent_core.LOOK_IT_UP
    assert model.requests[1]["tool_choice"] == {"type": "any"}
    assert invoked[0][0] == "get_training_results"
    assert events[-1]["metrics"]["sent_back"] == "no_lookup"


def test_numbers_the_question_gives_and_declines_need_no_lookup():
    assert agent_core.unbacked_numbers("Solve 3x + 7 = 22? I can't help.", "Solve 3x + 7 = 22") == []
    model = FakeModel([_response(_text("I can't help with that: 3x + 7 = 22 isn't about predictions."))])
    clients, _ = make_clients(model, FakeTable())
    assert run(PUBLIC, clients, "Solve 3x + 7 = 22")[-1]["text"].startswith("I can't help")
    assert len(model.requests) == 1


def test_times_that_arent_a_games_tip_off_are_sent_back():
    wrong = "UTRGV at DAY tips at 7:00 PM and MILW at LR at 7:00 pm, and one at 9:30 PM."
    right = "UTRGV at DAY tips at 7:00 PM and MILW at LR at 8:00 PM."
    model = FakeModel([_response(_call("find_games", {"sport": "ncaambb"}), stop="tool_use"), _response(_text(wrong)), _response(_text(right))])
    clients, _ = make_clients(model, FakeTable(), tools={"find_games": {"ok": True, "result": json.loads(GAMES)}})

    events = run(PUBLIC, clients, "When are tonight's games?")

    assert events[-1]["text"] == right
    assert "9:30 PM" in model.requests[2]["messages"][-1]["content"]
    assert agent_core.unsourced_times("at 8:00 PM", ["{}"]) == []


def test_a_metric_value_table_is_sent_back_to_be_split():
    pairs = "| Metric | Value |\n|---|---|\n| Total blocks | 279 |\n| Top country | US (120) |"
    split = "279 blocked.\n\n| # | Country | Blocks |\n|---|---|---|\n| 1 | US | 120 |"
    model = FakeModel([_response(_call("get_denied_locations", {}), stop="tool_use"), _response(_text(pairs)), _response(_text(split))])
    clients, _ = make_clients(model, FakeTable(), tools={"get_denied_locations": {"ok": True, "result": {"total": 279, "rows": [{"US": 120}]}}})

    assert run(ADMIN, clients, "Summarise blocked traffic", token=ADMIN_USER)[-1]["text"] == split
    assert model.requests[2]["messages"][-1]["content"] == agent_core.SPLIT_IT


def test_columns_the_user_names_are_never_narrowed():
    wide = "| Matchup | Tip-off (ET) | Pick | Win % | Line |\n|---|---|---|---|---|\n| UTRGV at DAY | 7:00 PM | DAY | 77 | DAY -8.5 |"
    model = FakeModel([_response(_call("find_games", {"sport": "ncaambb"}), stop="tool_use"), _response(_text(wide))])
    clients, _ = make_clients(model, FakeTable(), tools={"find_games": {"ok": True, "result": {**json.loads(GAMES), "line": "DAY -8.5"}}})
    assert run(PUBLIC, clients, "Columns: matchup, tip-off, pick, win %, line")[-1]["text"] == wide
    assert len(model.requests) == 2


def test_preferences_come_from_every_agents_memory_once_each():
    record = {"memoryRecordId": "r1", "content": {"text": "Prefers tables"}, "createdAt": "2026-11-08"}

    class TwoMemories(FakeMemory):
        def list_memory_records(self, memoryId, namespace, maxResults, nextToken=None):
            self.record_reads += 1
            return {"memoryRecordSummaries": [record, {**record, "memoryRecordId": "r2", "content": {"text": "Short answers"}}] if memoryId == "admin" else [record]}

    memory = TwoMemories()
    assert preferences.load_all(memory, ("public", "admin"), "user-1") == ["Prefers tables", "Short answers"]
    assert memory.record_reads == 2


def test_the_turn_log_carries_the_metrics_as_fields():
    line = json.loads(turn_log.record("public", "u", "s", {"message": "q"}, {"type": "answer", "text": "a", "metrics": {"seconds": 2.5, "lookups": 1}}))
    assert line["seconds"] == 2.5
    assert line["lookups"] == 1


def test_a_question_about_a_sport_the_earlier_results_lack_gets_no_carried_data():
    carried = [{"tool": "find_predictions", "input": {}, "output": json.dumps({"predictions": [{"sport": "ncaambb", "confidence_pct": 83}]})}]
    assert agent_core.covering(carried, "Top 5 NBA predictions today?", ["nba", "ncaambb"]) == []
    assert agent_core.covering(carried, "Only the NCAAMBB ones", ["nba", "ncaambb"]) == carried
    assert agent_core.covering(carried, "Exclude Illinois teams", ["nba", "ncaambb"]) == carried


def test_figures_from_earlier_results_that_dont_cover_the_question_force_a_lookup():
    memory = FakeMemory(events=[_earlier_turn([{"tool": "find_games", "input": {"sport": "ncaambb"}, "output": GAMES}])])
    made_up = "| # | Pick | Win % |\n|---|---|---|\n| 1 | BOS | 71% |\n| 2 | NYK | 69% |\n| 3 | DEN | 68% |\n| 4 | OKC | 67% |"
    model = FakeModel([_response(_text(made_up)), _response(_call("find_games", {"sport": "ncaambb"}), stop="tool_use"),
                       _response(_text("DAY 77% at 7:00 PM."))])
    clients, invoked = make_clients(model, FakeTable(), memory=memory, tools={"find_games": {"ok": True, "result": json.loads(GAMES)}})

    events = run(PUBLIC, clients, "Which home teams are favoured by the most?")

    assert model.requests[1]["tool_choice"] == {"type": "any"}
    assert events[-1]["text"] == "DAY 77% at 7:00 PM."
    assert len(invoked) == 1
