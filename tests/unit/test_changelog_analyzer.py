import unittest

from versionpilot.analysis.changelog_analyzer import ChangelogAnalyzer


class TestChangelogAnalyzer(unittest.TestCase):
    def test_analyze_release_notes_extracts_breaking_and_deprecation_findings(self) -> None:
        notes = """
- BREAKING: Removed old authentication hook
- This method is deprecated and will be removed in next major
- Performance improvements
"""
        analyzer = ChangelogAnalyzer()
        result = analyzer.analyze_release_notes(
            package_name="example-lib",
            from_version="1.2.0",
            to_version="2.0.0",
            notes_text=notes,
        )

        self.assertEqual(result["finding_count"], 2)
        self.assertEqual(result["severity_counts"]["high"], 1)
        self.assertEqual(result["severity_counts"]["medium"], 1)
        self.assertEqual(result["analysis_method"], "regex_heuristic")
        categories = [f["category"] for f in result["findings"]]
        self.assertIn("breaking_change", categories)
        self.assertIn("deprecation", categories)

    def test_skips_section_headers_and_keeps_concrete_bullets(self) -> None:
        notes = """
## 2.7.0
### Removed
**Breaking changes vs 6.0.0:**
Incompatible changes
and there may be some incompatible changes in edge cases, especially when
- Removed support for end-of-life Python 3.9. (https://github.com/urllib3/urllib3/issues/3720)
- Removed the `HTTPResponse.getheaders()` method in favor of `HTTPResponse.headers`.
- Fixed false UTF-7 detection of SHA-1 git hashes
"""
        analyzer = ChangelogAnalyzer()
        result = analyzer.analyze_release_notes(
            package_name="urllib3",
            from_version="1.26",
            to_version="2.7.0",
            notes_text=notes,
        )

        texts = [f["text"] for f in result["findings"]]
        self.assertTrue(any("Python 3.9" in t for t in texts))
        self.assertTrue(any("getheaders" in t for t in texts))
        self.assertFalse(any(t.strip() == "### Removed" for t in texts))
        self.assertFalse(any("Incompatible changes" == t for t in texts))
        self.assertFalse(any("Breaking changes vs 6.0.0" in t for t in texts))
        self.assertFalse(any(t.startswith("and there may be") for t in texts))
        # Bugfix without removed/breaking keywords should not appear
        self.assertFalse(any("UTF-7" in t for t in texts))
        self.assertTrue(all(f["confidence"] == "regex_heuristic" for f in result["findings"]))


    def _findings(self, notes: str) -> list[tuple[str, str]]:
        result = ChangelogAnalyzer().analyze_release_notes("lib", "1.0", "2.0", notes)
        return [(f["category"], f["text"]) for f in result["findings"]]

    def test_breaking_prefix_styles_are_detected(self) -> None:
        notes = """
- Breaking: `connect()` now requires a timeout argument
- BREAKING CHANGE: the config file moved to pyproject.toml
- feat(api)!: return a dict instead of a tuple from `load()`
- [breaking] rename the `--out` flag to `--output`
- Dropped support for Python 3.8 and older versions
"""
        categories = [c for c, _ in self._findings(notes)]
        self.assertEqual(categories, ["breaking_change"] * 5)

    def test_future_removal_is_a_deprecation_but_past_removal_is_breaking(self) -> None:
        notes = """
- `old_api()` will be removed in 3.0, use `new_api()` instead
- Support for the `legacy` backend is scheduled for removal next year
- Removed the deprecated `json_encoders` setting from the config
- Deprecate `Model.copy()` in favour of `Model.model_copy()`
"""
        self.assertEqual(
            [c for c, _ in self._findings(notes)],
            ["deprecation", "deprecation", "breaking_change", "deprecation"],
        )

    def test_section_headings_classify_plain_bullets(self) -> None:
        notes = """
### Breaking Changes
- Rename `Config` to `model_config` on all models
- Fixed a typo in the validation error message text
### Deprecations
- `parse_obj` is superseded by `model_validate` everywhere
### Fixes
- Rename an internal helper used by the plugin system
"""
        self.assertEqual(
            self._findings(notes),
            [
                ("breaking_change", "Rename `Config` to `model_config` on all models"),
                ("deprecation", "`parse_obj` is superseded by `model_validate` everywhere"),
            ],
        )


    def test_fixing_a_deprecation_warning_is_not_a_deprecation(self) -> None:
        notes = """
- Fix deprecation warning in V1 `isinstance` check for generic models
- Silence the DeprecationWarning raised when importing `pkg.compat`
- Deprecate `Field.include` in favour of the new serializer options
"""
        self.assertEqual(
            self._findings(notes),
            [("deprecation", "Deprecate `Field.include` in favour of the new serializer options")],
        )


if __name__ == "__main__":
    unittest.main()
