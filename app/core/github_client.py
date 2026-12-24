"""Read activity numbers about a GitHub repository from the GitHub REST API.

Used by the V1 health pipeline (pipeline.run_pipeline) to build the activity
score: stars, forks, days since the last push and last release, and issue
counts. Requests here are unauthenticated (no GITHUB_TOKEN), so they share
GitHub's low anonymous rate limit. Main entry points: fetch_repo_metrics and
parse_repo_url (also used by dependency_parser).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from .models import RepoMetrics
from .http import USER_AGENT
from .retry import RetryError, run_with_retry


class GitHubClientError(Exception):
    """Raised when the repo URL is not a valid GitHub URL or the main GitHub request fails."""
    pass


REPO_NOT_FOUND_MESSAGE = "Repository not found on GitHub"


class GitHubInvalidURLError(GitHubClientError):
    """Raised when the repo URL is not a github.com link with an owner and a repo name.

    It is a GitHubClientError, so code that catches that still works. Trying
    again never helps, so the pipeline records it as a permanent failure.
    """
    pass


class GitHubRepoNotFoundError(GitHubClientError):
    """Raised when GitHub answers 404 for the repository: it does not exist or is private.

    It is a GitHubClientError, so code that catches that still works; code
    that wants to show "not found" separately can catch this one first.
    """
    pass


@dataclass(frozen=True)
class RepoRef:
    """The owner and repository name taken from a GitHub URL.

    Attributes:
        owner: The user or organization, for example "psf".
        repo: The repository name, for example "requests".
    """
    owner: str
    repo: str


def parse_repo_url(repo_url: str) -> RepoRef:
    """Split a GitHub URL such as https://github.com/owner/repo into owner and repo.

    Only http or https URLs on exactly "github.com" are accepted. Extra path
    parts after the repo name (like /tree/main) are ignored. A trailing ".git"
    is not removed.

    Raises:
        GitHubInvalidURLError: If the URL is not a github.com URL or lacks an owner and repo.
    """
    parsed = urlparse(repo_url.strip())
    if parsed.scheme not in {"http", "https"} or parsed.netloc != "github.com":
        raise GitHubInvalidURLError("Repo URL must be a GitHub URL like https://github.com/owner/repo")

    parts = [p for p in parsed.path.strip("/").split("/") if p]
    if len(parts) < 2:
        raise GitHubInvalidURLError("Repo URL must include owner and repo")

    return RepoRef(owner=parts[0], repo=parts[1])


def _days_since(iso_timestamp: str) -> int:
    # GitHub returns UTC timestamp like 2026-03-10T12:34:56Z.
    """Return how many whole days have passed since a GitHub UTC timestamp (never negative)."""
    pushed_at = datetime.strptime(iso_timestamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    delta = now - pushed_at
    return max(0, delta.days)


def _fetch_last_release_days(ref: RepoRef, timeout_seconds: int) -> int | None:
    """Return days since the repo's latest GitHub release, or None if there is none.

    Any failure (no releases, which GitHub reports as 404, a network error or
    a rate limit) also gives None, so a missing release never stops the run.
    """
    release_url = f"https://api.github.com/repos/{ref.owner}/{ref.repo}/releases/latest"
    release_request = Request(
        release_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": USER_AGENT,
        },
    )

    def _operation() -> dict:
        """Send the latest-release request once and return the decoded JSON reply."""
        with urlopen(release_request, timeout=timeout_seconds) as response:
            return json.loads(response.read().decode("utf-8"))

    try:
        payload = run_with_retry(_operation)
    except (HTTPError, RetryError, URLError, TimeoutError):
        return None

    published_at = payload.get("published_at")
    if not published_at:
        return None
    return _days_since(published_at)


def _fetch_closed_issues_count(ref: RepoRef, timeout_seconds: int) -> int | None:
    """Return how many closed issues the repo has, using GitHub issue search, or None on any failure."""
    search_url = (
        "https://api.github.com/search/issues"
        f"?q=repo:{ref.owner}/{ref.repo}+is:issue+is:closed&per_page=1"
    )
    search_request = Request(
        search_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": USER_AGENT,
        },
    )

    def _operation() -> dict:
        """Send the issue-search request once and return the decoded JSON reply."""
        with urlopen(search_request, timeout=timeout_seconds) as response:
            return json.loads(response.read().decode("utf-8"))

    try:
        payload = run_with_retry(_operation)
    except (HTTPError, RetryError, URLError, TimeoutError):
        return None

    total_count = payload.get("total_count")
    if isinstance(total_count, int) and total_count >= 0:
        return total_count
    return None


def fetch_repo_metrics(repo_url: str, timeout_seconds: int = 8) -> RepoMetrics:
    """Collect a repository's activity numbers from GitHub.

    Makes three requests: the repo itself (required), its latest release and a
    closed-issue search (both optional; failures become None or 0).

    Args:
        repo_url: A GitHub URL like https://github.com/owner/repo.
        timeout_seconds: How long to wait on each request try.

    Returns:
        A filled-in RepoMetrics record.

    Raises:
        GitHubRepoNotFoundError: If GitHub answers 404 for the repository.
        GitHubClientError: If the URL is invalid, the main repo request fails,
            or GitHub's reply has no last-push time.
    """
    ref = parse_repo_url(repo_url)
    api_url = f"https://api.github.com/repos/{ref.owner}/{ref.repo}"

    request = Request(
        api_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": USER_AGENT,
        },
    )

    def _operation() -> dict:
        """Send the repo-details request once and return the decoded JSON reply."""
        with urlopen(request, timeout=timeout_seconds) as response:
            return json.loads(response.read().decode("utf-8"))

    try:
        payload = run_with_retry(_operation)
    except HTTPError as exc:
        if exc.code == 404:
            raise GitHubRepoNotFoundError(
                f"{REPO_NOT_FOUND_MESSAGE}: {ref.owner}/{ref.repo}"
            ) from exc
        raise GitHubClientError(f"Failed to fetch repo metadata: {exc}") from exc
    except (RetryError, URLError, TimeoutError) as exc:
        raise GitHubClientError(f"Failed to fetch repo metadata: {exc}") from exc

    pushed_at = payload.get("pushed_at")
    if not pushed_at:
        raise GitHubClientError("GitHub response missing 'pushed_at'")

    last_release_days = _fetch_last_release_days(ref, timeout_seconds=timeout_seconds)
    closed_issues = _fetch_closed_issues_count(ref, timeout_seconds=timeout_seconds)

    return RepoMetrics(
        stars=int(payload.get("stargazers_count", 0)),
        forks=int(payload.get("forks_count", 0)),
        last_commit_days=_days_since(pushed_at),
        last_release_days=last_release_days,
        open_issues=int(payload.get("open_issues_count", 0)),
        closed_issues=closed_issues if closed_issues is not None else 0,
    )
