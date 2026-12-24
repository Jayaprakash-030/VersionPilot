"""Tests for asking the client's model through MCP sampling. Skipped when the mcp extra is missing.

The server runs in-process with a real MCP client, so capability detection
and the sampling round trip are the SDK's own; only the client's model is faked.
"""
from __future__ import annotations

import asyncio
import json

import pytest

pytest.importorskip("mcp")

from mcp import Client  # noqa: E402
from mcp.types import CreateMessageResult, TextContent  # noqa: E402

from versionpilot.mcp_server import sampling, server, tools  # noqa: E402
from versionpilot.prompts import PROMPTS_VERSION  # noqa: E402
from test_mcp_tools import offline, sample_project  # noqa: E402,F401


def _run(coro):
    return asyncio.run(coro)


def _payload(result) -> dict:
    """Read a tool's dict back out of a CallToolResult."""
    if result.structured_content:
        data = result.structured_content
        return data.get("result", data)
    return json.loads(result.content[0].text)


class FakeClientModel:
    """A client's model that records each question and answers with fixed text."""

    def __init__(self, answer: str):
        self.answer = answer
        self.questions: list = []

    async def __call__(self, context, params):
        self.questions.append(params)
        return CreateMessageResult(
            role="assistant",
            content=TextContent(type="text", text=self.answer),
            model="fake-client-model",
        )


async def _call(
    name: str, args: dict, model: FakeClientModel | None = None, mode: str = "legacy"
) -> dict:
    """Call one tool through a real in-process client.

    "legacy" is the initialize-handshake connection that stdio clients such as
    Claude Code and Cursor use, where the server can send requests back.
    """
    srv = server.build_server()
    async with Client(srv, sampling_callback=model, mode=mode) as client:
        return _payload(await client.call_tool(name, args))


BREAKAGE_REPLY = json.dumps(
    [
        {"file": "src/main.py", "line": 4, "old_api": "oldlib.helpers.parse_date",
         "replacement": "oldlib.dates.parse", "reason": "Removed in 2.0", "confidence": "high",
         "release_note_line": "Removed `oldlib.helpers.parse_date`, use `oldlib.dates.parse` instead (#123)."},
        {"file": "src/invented.py", "line": 1, "old_api": "oldlib.x",
         "release_note_line": "Removed `oldlib.helpers.parse_date`, use `oldlib.dates.parse` instead (#123)."},
    ]
)


@pytest.fixture(autouse=True)
def _auto_mode(monkeypatch):
    monkeypatch.delenv("VERSIONPILOT_MCP_JUDGE", raising=False)
    yield
    tools.set_rules_extractor_factory(None)


def test_check_upgrade_uses_client_model_when_sampling_is_supported(sample_project, offline):
    model = FakeClientModel(BREAKAGE_REPLY)
    result = _run(_call("check_upgrade", {"project_path": str(sample_project), "package": "oldlib"}, model))

    assert len(model.questions) == 1
    question = model.questions[0]
    assert "JSON array" in question.system_prompt
    assert "src/main.py:4 uses oldlib.helpers.parse_date" in question.messages[0].content.text

    assert result["judged_by"] == "client_model"
    assert result["breakage_count"] == 1
    assert result["breakages"][0]["replacement"] == "oldlib.dates.parse"
    assert "Removed `oldlib.helpers.parse_date`" in result["breakages"][0]["release_note_line"]
    assert result["client_model_dropped_count"] == 1
    assert result["prompts_version"] == PROMPTS_VERSION
    assert result["evidence"]["usage_sites"]


def test_check_upgrade_leaves_judging_to_agent_when_model_cites_nothing(sample_project, offline):
    reply = json.dumps([{"file": "src/main.py", "line": 4, "old_api": "oldlib.helpers.parse_date",
                         "reason": "probably removed", "confidence": "high"}])
    result = _run(_call("check_upgrade", {"project_path": str(sample_project), "package": "oldlib"},
                        FakeClientModel(reply)))
    assert result["judged_by"] == "calling_agent"
    assert result["breakages"] == []
    assert result["client_model_dropped"][0]["why"] == "no release_note_line"


def test_check_upgrade_without_sampling_returns_evidence_pack(sample_project, offline):
    result = _run(_call("check_upgrade", {"project_path": str(sample_project), "package": "oldlib"}))
    assert result["status"] == "ok"
    assert result["judged_by"] == "calling_agent"
    assert result["breakages"] == []
    assert result["evidence"]["flagged_site_count"] == 2


def test_check_upgrade_falls_back_when_connection_has_no_back_channel(sample_project, offline):
    # The client offers sampling, but this connection cannot carry a request back to it.
    model = FakeClientModel(BREAKAGE_REPLY)
    args = {"project_path": str(sample_project), "package": "oldlib"}
    result = _run(_call("check_upgrade", args, model, mode="auto"))
    assert model.questions == []
    assert result["judged_by"] == "calling_agent"


def test_check_upgrade_falls_back_silently_on_unusable_reply(sample_project, offline):
    model = FakeClientModel("I think line 4 might break?")
    result = _run(_call("check_upgrade", {"project_path": str(sample_project), "package": "oldlib"}, model))
    assert len(model.questions) == 1
    assert result["status"] == "ok"
    assert result["judged_by"] == "calling_agent"
    assert "error" not in result


def test_agent_mode_never_samples(sample_project, offline, monkeypatch):
    monkeypatch.setenv("VERSIONPILOT_MCP_JUDGE", "agent")
    model = FakeClientModel(BREAKAGE_REPLY)
    result = _run(_call("check_upgrade", {"project_path": str(sample_project), "package": "oldlib"}, model))
    assert model.questions == []
    assert result["judged_by"] == "calling_agent"


def test_suggest_fix_asks_client_model_when_no_safe_rewrite(sample_project):
    model = FakeClientModel('{"after": "value = oldlib.dates.parse(\'2024-01-01\')", "explanation": "renamed"}')
    args = {"project_path": str(sample_project), "file": "src/main.py", "line": 4,
            "old_api": "oldlib.helpers.parse_date", "note": "Removed in 2.0"}
    result = _run(_call("suggest_fix", args, model))
    assert len(model.questions) == 1
    assert "Release note: Removed in 2.0" in model.questions[0].messages[0].content.text
    assert result["after"] is None
    assert result["judged_by"] == "client_model"
    assert result["client_model_suggestion"]["after"].startswith("value = oldlib.dates.parse")


def test_suggest_fix_skips_sampling_when_rewrite_is_safe(sample_project):
    model = FakeClientModel('{"after": "should not be used"}')
    args = {"project_path": str(sample_project), "file": "src/main.py", "line": 4,
            "old_api": "oldlib.helpers.parse_date", "replacement": "oldlib.dates.parse"}
    result = _run(_call("suggest_fix", args, model))
    assert model.questions == []
    assert result["after"] == "value = oldlib.dates.parse('2024-01-01')"
    assert "client_model_suggestion" not in result


def test_ask_client_model_returns_none_on_errors_and_timeouts(monkeypatch):
    class Session:
        can_send_request = True

        def __init__(self, behaviour):
            self.behaviour = behaviour

        def check_client_capability(self, capability):
            return True

        async def create_message(self, **kwargs):
            if self.behaviour == "raise":
                raise RuntimeError("client refused")
            await asyncio.sleep(5)

    class Ctx:
        def __init__(self, behaviour):
            self.session = Session(behaviour)

    assert _run(sampling.ask_client_model(Ctx("raise"), "s", "u", 10)) is None
    monkeypatch.setenv(sampling.TIMEOUT_ENV, "0.05")
    assert _run(sampling.ask_client_model(Ctx("slow"), "s", "u", 10)) is None
    assert _run(sampling.ask_client_model(None, "s", "u", 10)) is None


def test_client_supports_sampling_handles_missing_capability():
    class Session:
        def check_client_capability(self, capability):
            return False

    class Ctx:
        session = Session()

    assert sampling.client_supports_sampling(Ctx()) is False
    assert sampling.client_supports_sampling(None) is False
