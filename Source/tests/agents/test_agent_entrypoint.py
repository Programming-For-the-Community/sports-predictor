"""
Source/agents/assistant/agent.py wiring: the runtime entrypoint builds the
profile, streams agent_core's events, and writes one bare-JSON turn line per
finished turn. The Anthropic and AgentCore SDKs and the client builder are
stubbed -- the turn is covered by tests/library/assistant/test_agent_core.py,
the clients by test_runtime.py, and the real SDKs by the image build.
"""
import hashlib
import importlib.util
import json
import logging
import os
import sys
import types
from unittest.mock import MagicMock, patch

import pytest

AGENT_PATH = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "agents", "assistant", "agent.py"))


CLIENTS = types.SimpleNamespace()


class _App:
    def __init__(self):
        self.entry = None

    def entrypoint(self, func):
        self.entry = func
        return func

    def run(self):
        """Not called in tests."""


ORIGIN_SECRET = "from-cloudfront"
ORIGIN_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Custom-Origin-Verify"
TOKEN = "Bearer h.eyJzdWIiOiJ1LTEifQ.s"


def _load_agent(monkeypatch, require_origin=None):
    monkeypatch.setenv("ASSISTANT_PROFILE", "public")
    monkeypatch.setenv("ASSISTANT_ORIGIN_SECRET_SHA256", hashlib.sha256(ORIGIN_SECRET.encode()).hexdigest())
    if require_origin is None:
        monkeypatch.delenv("ASSISTANT_REQUIRE_ORIGIN", raising=False)
    else:
        monkeypatch.setenv("ASSISTANT_REQUIRE_ORIGIN", require_origin)
    monkeypatch.setenv("AWS_REGION", "us-east-2")
    monkeypatch.setenv("ASSISTANT_MODEL_ID", "us.anthropic.claude-haiku-4-5-20251001-v1:0")
    monkeypatch.setitem(sys.modules, "anthropic", types.SimpleNamespace(AnthropicBedrock=MagicMock()))
    monkeypatch.setitem(sys.modules, "bedrock_agentcore", types.SimpleNamespace(BedrockAgentCoreApp=_App))
    from library.assistant import runtime
    monkeypatch.setattr(runtime, "build_clients", MagicMock(return_value=CLIENTS))
    spec = importlib.util.spec_from_file_location("assistant_agent_under_test", AGENT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def agent(monkeypatch):
    return _load_agent(monkeypatch)


@pytest.fixture
def strict_agent(monkeypatch):
    return _load_agent(monkeypatch, "true")


class _TurnLines(logging.Handler):
    def __init__(self):
        super().__init__(logging.INFO)
        self.lines = []

    def emit(self, record):
        self.lines.append(json.loads(record.getMessage()))


@pytest.fixture
def turn_lines():
    """The JSON turn lines the agent writes, read from a handler on its own logger."""
    handler = _TurnLines()
    logger = logging.getLogger("assistant-turns")
    logger.addHandler(handler)
    yield handler.lines
    logger.removeHandler(handler)


def test_the_entrypoint_streams_events_and_logs_one_json_line_per_turn(agent, turn_lines):
    events = [{"type": "progress", "tool": "list_events"}, {"type": "answer", "text": "DET -6.5", "sources": ["list_events"], "questions_left": 49}]
    context = types.SimpleNamespace(request_headers={"Authorization": "Bearer h.eyJzdWIiOiJ1LTEifQ.s"}, session_id="s" * 36)

    with patch.object(agent.runtime, "profile_for", return_value="profile"), \
            patch.object(agent.agent_core, "handle", return_value=iter(events)) as handle:
        streamed = list(agent.app.entry({"message": "Why DET?"}, context))

    assert streamed == events
    assert handle.call_args.args[:2] == ("profile", CLIENTS)
    lines = turn_lines
    assert len(lines) == 1
    assert lines[0]["user_sub"] == "u-1"
    assert lines[0]["outcome"] == "answered"
    assert lines[0]["question"] == "Why DET?"


def test_the_clients_get_a_tracer(agent):
    # OpenTelemetry is installed only in the agent image; without it the
    # turn records nothing.
    assert hasattr(agent.clients.tracer, "start")


def test_a_request_without_the_origin_header_is_rejected_before_the_turn(strict_agent, turn_lines):
    context = types.SimpleNamespace(request_headers={"Authorization": TOKEN}, session_id="s" * 36)

    with patch.object(strict_agent.runtime, "profile_for") as profile_for, \
            patch.object(strict_agent.agent_core, "handle") as handle:
        streamed = list(strict_agent.app.entry({"message": "Why DET?"}, context))

    assert streamed == [{"type": "error", "code": "origin_rejected", "message": "This request was not accepted."}]
    handle.assert_not_called()
    profile_for.assert_not_called()
    lines = turn_lines
    assert len(lines) == 1
    assert lines[0]["outcome"] == "origin_rejected"
    assert lines[0]["origin_verified"] is False
    assert lines[0]["user_sub"] == "u-1"


def test_a_request_with_the_origin_header_runs_when_it_is_required(strict_agent, turn_lines):
    events = [{"type": "answer", "text": "DET -6.5", "sources": [], "questions_left": 49}]
    context = types.SimpleNamespace(
        request_headers={"Authorization": TOKEN, ORIGIN_HEADER.lower(): ORIGIN_SECRET}, session_id="s" * 36)

    with patch.object(strict_agent.runtime, "profile_for", return_value="profile"), \
            patch.object(strict_agent.agent_core, "handle", return_value=iter(events)):
        streamed = list(strict_agent.app.entry({"message": "Why DET?"}, context))

    assert streamed == events
    assert turn_lines[0]["origin_verified"] is True


def test_without_enforcement_the_turn_runs_and_logs_the_missing_header(agent, turn_lines):
    events = [{"type": "answer", "text": "DET -6.5", "sources": [], "questions_left": 49}]
    context = types.SimpleNamespace(request_headers={"Authorization": TOKEN}, session_id="s" * 36)

    with patch.object(agent.runtime, "profile_for", return_value="profile"), \
            patch.object(agent.agent_core, "handle", return_value=iter(events)):
        streamed = list(agent.app.entry({"message": "Why DET?"}, context))

    assert streamed == events
    assert turn_lines[0]["origin_verified"] is False
