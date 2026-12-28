"""Tests for the MCP server wiring. Skipped when the optional mcp extra is missing."""
from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("mcp")

from versionpilot.mcp_server import server, tools  # noqa: E402

EXPECTED_TOOLS = {"check_upgrade", "scan_project", "get_breaking_changes", "suggest_fix", "health_report"}


def _run(coro):
    return asyncio.run(coro)


def test_server_registers_five_read_only_tools():
    srv = server.build_server()
    listed = _run(srv.list_tools())
    assert {t.name for t in listed} == EXPECTED_TOOLS
    for tool in listed:
        assert tool.description
        assert tool.annotations is not None
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.destructive_hint is False


def test_check_upgrade_schema_requires_project_and_package():
    srv = server.build_server()
    tool = next(t for t in _run(srv.list_tools()) if t.name == "check_upgrade")
    schema = tool.input_schema if hasattr(tool, "input_schema") else tool.inputSchema
    assert set(schema["required"]) == {"project_path", "package"}


def test_call_tool_routes_to_tool_function(monkeypatch, tmp_path):
    def health_report(project_path: str) -> dict:
        return {"status": "ok", "project_path": project_path}

    monkeypatch.setattr(server, "TOOL_SPECS", [(health_report, "Health", "desc")])
    srv = server.build_server()
    result = _run(srv.call_tool("health_report", {"project_path": str(tmp_path)}))
    assert str(tmp_path) in str(result)


def test_upgrade_plan_prompt_is_registered():
    srv = server.build_server()
    prompts = _run(srv.list_prompts())
    assert "upgrade_plan" in {p.name for p in prompts}
