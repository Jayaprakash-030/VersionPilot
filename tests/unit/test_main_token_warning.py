"""The CLI warns when a GitHub repo check runs without GITHUB_TOKEN."""
import pytest

pytest.importorskip("langgraph")

from versionpilot.main import GITHUB_TOKEN_WARNING, warn_if_no_github_token  # noqa: E402


def test_warns_when_token_missing(monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert warn_if_no_github_token() is True
    assert GITHUB_TOKEN_WARNING in capsys.readouterr().err


def test_silent_when_token_set(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "dummy-value-for-test")
    assert warn_if_no_github_token() is False
    assert capsys.readouterr().err == ""
