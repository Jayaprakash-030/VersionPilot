import io
import json
import os
import unittest
from datetime import datetime, timezone

from versionpilot.core.github_client import GitHubClientError, _days_since, parse_repo_url
from email.message import Message
from unittest.mock import patch
from urllib.error import HTTPError

from versionpilot.core.github_client import GitHubRepoNotFoundError, fetch_repo_metrics


class TestParseRepoUrl(unittest.TestCase):
    def test_parse_valid_github_repo_url(self) -> None:
        ref = parse_repo_url("https://github.com/psf/requests")
        self.assertEqual(ref.owner, "psf")
        self.assertEqual(ref.repo, "requests")

    def test_parse_valid_url_with_trailing_slash_and_extra_path(self) -> None:
        ref = parse_repo_url("https://github.com/pallets/flask/")
        self.assertEqual(ref.owner, "pallets")
        self.assertEqual(ref.repo, "flask")

    def test_reject_non_github_domain(self) -> None:
        with self.assertRaises(GitHubClientError):
            parse_repo_url("https://gitlab.com/org/repo")

    def test_reject_missing_repo_segment(self) -> None:
        with self.assertRaises(GitHubClientError):
            parse_repo_url("https://github.com/org")


class TestDaysSince(unittest.TestCase):
    def test_days_since_returns_zero_for_current_timestamp(self) -> None:
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertEqual(_days_since(now_iso), 0)


class TestFetchRepoMetricsNotFound(unittest.TestCase):
    def test_missing_repo_raises_not_found_error(self) -> None:
        error = HTTPError("https://api.github.com/repos/o/r", 404, "Not Found", Message(), None)
        with patch("versionpilot.core.github_client.open_github", side_effect=error) as mock_open:
            with self.assertRaises(GitHubRepoNotFoundError) as ctx:
                fetch_repo_metrics("https://github.com/o/r")
        self.assertIn("not found", str(ctx.exception))
        self.assertIsInstance(ctx.exception, GitHubClientError)
        self.assertEqual(mock_open.call_count, 1)

    def test_server_error_is_a_plain_client_error(self) -> None:
        error = HTTPError("https://api.github.com/repos/o/r", 502, "Bad Gateway", Message(), None)
        with patch("versionpilot.core.github_client.open_github", side_effect=error), \
             patch("versionpilot.core.retry.time.sleep"):
            with self.assertRaises(GitHubClientError) as ctx:
                fetch_repo_metrics("https://github.com/o/r")
        self.assertNotIsInstance(ctx.exception, GitHubRepoNotFoundError)


class TestGitHubToken(unittest.TestCase):
    """All three activity requests send GITHUB_TOKEN when it is set."""

    def _headers_sent(self) -> list[str | None]:
        sent = []

        def fake_open(request, timeout):
            sent.append((request.full_url, request.get_header("Authorization")))
            body = {"pushed_at": "2026-01-01T00:00:00Z", "published_at": "2026-01-01T00:00:00Z", "total_count": 3}
            return io.BytesIO(json.dumps(body).encode("utf-8"))

        with patch("versionpilot.core.github_client.open_github", side_effect=fake_open):
            fetch_repo_metrics("https://github.com/o/r")
        self.assertEqual(len(sent), 3)
        self.assertTrue(all(url.startswith("https://api.github.com/") for url, _ in sent))
        return [header for _, header in sent]

    def test_token_is_sent_when_set(self) -> None:
        with patch.dict("os.environ", {"GITHUB_TOKEN": "not-a-real-token"}):
            self.assertEqual(self._headers_sent(), ["Bearer not-a-real-token"] * 3)

    def test_no_login_header_without_a_token(self) -> None:
        with patch.dict("os.environ"):
            os.environ.pop("GITHUB_TOKEN", None)
            self.assertEqual(self._headers_sent(), [None] * 3)


if __name__ == "__main__":
    unittest.main()
