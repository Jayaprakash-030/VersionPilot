"""Shared HTTP settings for VersionPilot's requests to GitHub, PyPI and OSV.

USER_AGENT is the name VersionPilot gives itself in every request header, so
the services it calls can tell who is asking. github_headers and
open_github are for requests to the GitHub API: they send the user's
GITHUB_TOKEN, and make sure it goes to GitHub only.
"""

from __future__ import annotations

import os
from importlib.metadata import PackageNotFoundError, version
from typing import Any
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener


def _package_version() -> str:
    """Return the installed VersionPilot version, or "0.1.0" when it is run from a plain checkout."""
    try:
        return version("versionpilot")
    except PackageNotFoundError:
        return "0.1.0"


USER_AGENT = f"VersionPilot/{_package_version()}"

GITHUB_API_HOST = "api.github.com"


def github_headers() -> dict[str, str]:
    """Build the headers for GitHub API requests, adding the GITHUB_TOKEN environment variable as a login when it is set.

    A token raises GitHub's limit from 60 to 5,000 requests an hour and
    allows private repos. Send these headers with open_github, which keeps
    the token away from other hosts.
    """
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
    }
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _is_github_api(url: str) -> bool:
    """True for an https address on api.github.com."""
    parsed = urlparse(url)
    return parsed.scheme == "https" and (parsed.hostname or "").lower() == GITHUB_API_HOST


class _KeepTokenOnGitHub(HTTPRedirectHandler):
    """Drop the login header when a redirect leaves the GitHub API.

    GitHub redirects a renamed repository to its new address on the same
    host, and the token is still needed there. urllib would send it to any
    other host too.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        """Let urllib build the follow-up request, then take the token off if it goes elsewhere."""
        new_request = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_request is not None and not _is_github_api(new_request.full_url):
            new_request.remove_header("Authorization")
        return new_request


def open_github(request: Request, timeout: float) -> Any:
    """Send one GitHub API request and return the open response; the token never goes to a host other than api.github.com."""
    if not _is_github_api(request.full_url):
        request.remove_header("Authorization")
    return build_opener(_KeepTokenOnGitHub).open(request, timeout=timeout)
