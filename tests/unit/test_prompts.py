"""Tests that every prompt loads from versionpilot/prompts.py and that its version moves when the text does."""
from __future__ import annotations

import re

import pytest

from versionpilot import prompts
from versionpilot.agents import critic_node, migration_filter, report_node
from versionpilot.breakage_schema import BREAKAGE_FIELDS
from versionpilot.mcp_server import judging, server, tools
from versionpilot.tools import rules_extractor

# PROMPTS_VERSION -> prompts_fingerprint() for that version. When you change any
# prompt text, bump PROMPTS_VERSION and add its new fingerprint here.
KNOWN_FINGERPRINTS = {
    "1.0": "eb60b21cc2483039",
    "1.1": "d3d61dd71be6a7b5",
    "1.2": "c514dcbb47e1cb35",
    "1.3": "98dd4ed4d3f6ef7e",
    "1.4": "6af2220014b6cefb",
}


def test_every_prompt_loads_as_text():
    texts = prompts.all_prompts()
    assert len(texts) >= 14
    for name, text in texts.items():
        assert isinstance(text, str) and text.strip(), name


def test_version_matches_the_prompt_text():
    assert re.fullmatch(r"\d+\.\d+", prompts.PROMPTS_VERSION)
    assert KNOWN_FINGERPRINTS.get(prompts.PROMPTS_VERSION) == prompts.prompts_fingerprint(), (
        "Prompt text changed: bump PROMPTS_VERSION and record the new fingerprint"
    )


def test_answer_format_names_every_schema_field():
    for field in BREAKAGE_FIELDS:
        assert f'"{field}"' in prompts.BREAKAGE_ANSWER_FORMAT
    assert prompts.BREAKAGE_ANSWER_FORMAT in prompts.CHECK_UPGRADE_INSTRUCTIONS
    assert prompts.BREAKAGE_ANSWER_FORMAT in prompts.CHECK_UPGRADE_SAMPLING_SYSTEM
    for field in BREAKAGE_FIELDS:
        assert field in prompts.UPGRADE_PLAN_PROMPT


def test_code_uses_the_prompts_module():
    assert rules_extractor._SYSTEM_PROMPT is prompts.RULES_EXTRACTOR_SYSTEM
    assert critic_node._SYSTEM_PROMPT is prompts.CRITIC_SYSTEM
    assert report_node._SYSTEM_PROMPT is prompts.REPORT_SYSTEM
    assert migration_filter._SYSTEM_PROMPT is prompts.MIGRATION_FILTER_SYSTEM
    assert server.INSTRUCTIONS is prompts.MCP_SERVER_INSTRUCTIONS
    system, _ = judging.suggest_fix_sampling_request(
        {"status": "ok", "old_api": "pkg.old", "after": None}
    )
    assert system is prompts.SUGGEST_FIX_SAMPLING_SYSTEM


def test_every_server_tool_has_a_title_and_description():
    names = {function.__name__ for function, _, _ in server.TOOL_SPECS}
    assert names == set(prompts.MCP_TOOL_DESCRIPTIONS)
    for _, title, description in server.TOOL_SPECS:
        assert title and description


def test_upgrade_plan_prompt_fills_in():
    text = tools.upgrade_plan_prompt("/repo", "pydantic", "2.5.0")
    assert text.startswith("Upgrade pydantic to 2.5.0 in the project at /repo")
    assert "{" not in text
    assert "to its latest version" in tools.upgrade_plan_prompt("/repo", "pydantic")


@pytest.mark.parametrize("key", sorted(prompts.NEXT_STEPS))
def test_next_steps_are_sentences(key):
    assert prompts.NEXT_STEPS[key].rstrip().endswith(".")
