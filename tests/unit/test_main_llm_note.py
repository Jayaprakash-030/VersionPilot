"""The CLI says which LLM agent mode will use, or that it will use its built-in rules."""
import pytest

pytest.importorskip("langgraph")

from versionpilot.main import note_llm_for_agent_mode  # noqa: E402

_LLM_VARS = (
    "OPENAI_API_KEY",
    "OPENAI_MODEL",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "VERSIONPILOT_LLM_PROVIDER",
    "VERSIONPILOT_LLM_API_KEY",
    "VERSIONPILOT_LLM_MODEL",
)


@pytest.fixture(autouse=True)
def clean_llm_env(monkeypatch):
    for name in _LLM_VARS:
        monkeypatch.delenv(name, raising=False)


def test_no_key_says_built_in_rules(capsys):
    line = note_llm_for_agent_mode()
    assert "built-in rules" in line
    assert line in capsys.readouterr().err


def test_anthropic_key_names_provider_and_model(monkeypatch, capsys):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a-key")
    monkeypatch.setenv("VERSIONPILOT_LLM_MODEL", "some-model")
    line = note_llm_for_agent_mode()
    assert "anthropic" in line
    assert "some-model" in line


def test_unknown_provider_is_reported_not_raised(monkeypatch):
    monkeypatch.setenv("VERSIONPILOT_LLM_PROVIDER", "mystery")
    monkeypatch.setenv("VERSIONPILOT_LLM_API_KEY", "k")
    line = note_llm_for_agent_mode()
    assert "mystery" in line
    assert "built-in rules" in line
