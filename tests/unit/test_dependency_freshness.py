import unittest

from versionpilot.core.dependency_freshness import _is_outdated, _version_gap_level
from email.message import Message
from unittest.mock import patch
from urllib.error import HTTPError

from versionpilot.core.dependency_freshness import check_dependency_freshness
from versionpilot.core.models import DependencySpec


class TestDependencyFreshness(unittest.TestCase):
    def test_version_gap_level_classifies_major_minor_patch(self) -> None:
        self.assertEqual(_version_gap_level("1.9.0", "2.0.0"), "major")
        self.assertEqual(_version_gap_level("2.30.0", "2.31.0"), "minor")
        self.assertEqual(_version_gap_level("2.30.1", "2.30.5"), "patch")
        self.assertEqual(_version_gap_level("2.31.0", "2.31.0"), "none")

    def test_is_outdated_counts_only_major_gaps(self) -> None:
        self.assertTrue(_is_outdated("1.9.0", "2.0.0"))
        self.assertFalse(_is_outdated("2.30.0", "2.31.0"))
        self.assertFalse(_is_outdated("2.30.1", "2.30.5"))
        self.assertFalse(_is_outdated("2.31.0", "2.31.0"))
        self.assertFalse(_is_outdated("2.32.0", "2.31.0"))

    def test_is_outdated_respects_custom_policy(self) -> None:
        self.assertTrue(_is_outdated("2.30.0", "2.31.0", include_gap_levels={"major", "minor"}))
        self.assertFalse(_is_outdated("2.30.1", "2.30.5", include_gap_levels={"major", "minor"}))

    def test_version_gap_handles_prerelease_strings(self) -> None:
        # PEP 440: rc is lower than final.
        self.assertEqual(_version_gap_level("1.0rc1", "1.0"), "none")


class TestFreshnessNotFound(unittest.TestCase):
    def test_unknown_package_is_reported_as_not_found(self) -> None:
        error = HTTPError("https://pypi.org/pypi/nope/json", 404, "Not Found", Message(), None)
        with patch("versionpilot.core.dependency_freshness.urlopen", side_effect=error) as mock_open:
            rows = check_dependency_freshness([DependencySpec(name="nope", version="1.0.0")])
        self.assertEqual(rows[0]["status"], "not_found")
        self.assertEqual(mock_open.call_count, 1)

    def test_server_error_is_reported_as_lookup_failed(self) -> None:
        error = HTTPError("https://pypi.org/pypi/x/json", 503, "Busy", Message(), None)
        with patch("versionpilot.core.dependency_freshness.urlopen", side_effect=error), \
             patch("versionpilot.core.retry.time.sleep"):
            rows = check_dependency_freshness([DependencySpec(name="x", version="1.0.0")])
        self.assertEqual(rows[0]["status"], "lookup_failed")

    def test_requests_name_versionpilot_as_user_agent(self) -> None:
        error = HTTPError("https://pypi.org/pypi/nope/json", 404, "Not Found", Message(), None)
        with patch("versionpilot.core.dependency_freshness.urlopen", side_effect=error) as mock_open:
            check_dependency_freshness([DependencySpec(name="nope", version="1.0.0")])
        request = mock_open.call_args[0][0]
        self.assertTrue(request.get_header("User-agent").startswith("VersionPilot/"))


if __name__ == "__main__":
    unittest.main()
