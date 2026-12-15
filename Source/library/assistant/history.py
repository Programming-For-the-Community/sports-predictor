"""
Conversation history in AgentCore Memory: one event per turn holding the
question and the answer, under actorId = the caller's Cognito sub, so a
session id from another user finds nothing. Events expire on the memory's
own event_expiry_duration (Terraform). Replayed as plain text -- earlier
turns' thinking blocks are never sent back.

A turn that ran lookups also keeps their results as a blob payload (the
preference strategy reads only the conversational ones), so a follow-up
that reformats, re-sorts or combines an answer reuses its data instead of
looking it all up again.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timezone

MAX_EVENTS = 100
# Results carried to the next turn: the newest first, until this many characters.
MAX_CARRIED_CHARS = 40_000
# Only results from this many of the latest turns are carried.
CARRY_TURNS = 3


@dataclass
class Session:
    messages: list[dict] = field(default_factory=list)
    # The latest turn's lookups: {"tool", "input", "output"} with output as the JSON text the model saw.
    results: list[dict] = field(default_factory=list)


def _results(item: dict) -> list[dict] | None:
    blob = item.get("blob")
    if isinstance(blob, str):
        try:
            blob = json.loads(blob)
        except ValueError:
            return None
    if isinstance(blob, dict) and isinstance(blob.get("results"), list):
        return [r for r in blob["results"] if isinstance(r, dict) and isinstance(r.get("output"), str)]
    return None


def load_session(memory, memory_id: str, actor: str, session: str) -> Session:
    response = memory.list_events(memoryId=memory_id, actorId=actor, sessionId=session, includePayloads=True, maxResults=MAX_EVENTS)
    events = sorted(response.get("events", []), key=lambda e: e["eventTimestamp"])
    loaded = Session()
    for event in events:
        for item in event.get("payload", []):
            turn = item.get("conversational")
            if turn:
                loaded.messages.append({"role": "user" if turn["role"] == "USER" else "assistant", "content": turn["content"]["text"]})
    for event in reversed(events[-CARRY_TURNS:]):
        found = next((r for item in event.get("payload", []) if (r := _results(item)) is not None), None)
        if found:
            loaded.results = found
            break
    return loaded


def load(memory, memory_id: str, actor: str, session: str) -> list[dict]:
    return load_session(memory, memory_id, actor, session).messages


def carried(results: list[dict]) -> list[dict]:
    """The newest results that fit MAX_CARRIED_CHARS, in call order."""
    kept, used = [], 0
    for result in reversed(results):
        size = len(result["output"])
        if used + size > MAX_CARRIED_CHARS:
            continue
        kept.append(result)
        used += size
    return list(reversed(kept))


def save(memory, memory_id: str, actor: str, session: str, question: str, answer: str, results: list[dict] | None = None) -> None:
    payload = [
        {"conversational": {"content": {"text": question}, "role": "USER"}},
        {"conversational": {"content": {"text": answer}, "role": "ASSISTANT"}},
    ]
    kept = carried(results or [])
    if kept:
        payload.append({"blob": json.dumps({"results": kept})})
    memory.create_event(memoryId=memory_id, actorId=actor, sessionId=session, eventTimestamp=datetime.now(UTC), payload=payload)
