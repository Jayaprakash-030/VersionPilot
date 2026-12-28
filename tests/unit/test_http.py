"""The GitHub token goes to the GitHub API and nowhere else, redirects included."""
from __future__ import annotations

from email.message import Message
from urllib.request import Request

import pytest

from versionpilot.core import http


@pytest.fixture(autouse=True)
def token(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "not-a-real-token")


def test_headers_carry_the_token_only_when_it_is_set(monkeypatch):
    assert http.github_headers()["Authorization"] == "Bearer not-a-real-token"
    for value in ("", "  "):
        monkeypatch.setenv("GITHUB_TOKEN", value)
        assert "Authorization" not in http.github_headers()


@pytest.mark.parametrize(
    "target, keeps_token",
    [
        ("https://api.github.com/repositories/42", True),  # a renamed repository
        ("https://example.com/repos/o/r", False),
        ("https://api.github.com.example.com/x", False),
        ("https://codeload.github.com/o/r", False),
        ("http://api.github.com/repos/o/r", False),
    ],
)
def test_redirects_keep_the_token_on_the_github_api_only(target, keeps_token):
    request = Request("https://api.github.com/repos/o/r", headers=http.github_headers())
    followed = http._KeepTokenOnGitHub().redirect_request(request, None, 301, "Moved", Message(), target)
    assert followed.full_url == target
    assert followed.has_header("Authorization") is keeps_token


@pytest.mark.parametrize(
    "url, keeps_token", [("https://api.github.com/repos/o/r", True), ("https://example.com/repos/o/r", False)]
)
def test_open_github_drops_the_token_for_other_hosts(monkeypatch, url, keeps_token):
    sent = []

    class Opener:
        def open(self, request, timeout):
            sent.append(request.has_header("Authorization"))

    monkeypatch.setattr(http, "build_opener", lambda *handlers: Opener())
    http.open_github(Request(url, headers=http.github_headers()), timeout=1)
    assert sent == [keeps_token]
