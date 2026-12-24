"""Schema checks for the real-upgrade benchmark dataset (eval/benchmark/real_upgrades.jsonl)."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

DATASET = Path(__file__).resolve().parents[2] / "eval" / "benchmark" / "real_upgrades.jsonl"

CASE_FIELDS = {
    "id": str,
    "package": str,
    "from_version": str,
    "to_version": str,
    "change_kind": str,
    "repo_url": str,
    "license": str,
    "project_size": str,
    "migration_commit": dict,
    "base_commit": dict,
    "ground_truth_complete": bool,
    "notes": str,
    "ground_truth": list,
}
SITE_FIELDS = {
    "file": str,
    "before_lines": list,
    "old_api": str,
    "new_api": str,
    "change_type": str,
    "in_scope": bool,
    "excerpt_before": str,
    "is_test": bool,
}
CHANGE_KINDS = {"removal", "deprecation", "behavior_change"}
IN_SCOPE_TYPES = {"removed_api", "renamed_api", "signature_change", "deprecated_api"}
OUT_OF_SCOPE_TYPES = {"behavior_change", "unrelated_cleanup", "other"}
PROJECT_SIZES = {"small", "medium", "large"}
SHA = re.compile(r"^[0-9a-f]{40}$")
REPO_URL = re.compile(r"^https://github\.com/[\w.-]+/[\w.-]+$")


def _load():
    with DATASET.open(encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


CASES = _load()


def test_dataset_size():
    assert 30 <= len(CASES) <= 50


def test_ids_are_unique():
    ids = [c["id"] for c in CASES]
    assert len(ids) == len(set(ids))


def test_covers_several_packages():
    assert len({c["package"] for c in CASES}) >= 8


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_case_schema(case):
    assert set(case) == set(CASE_FIELDS)
    for field, kind in CASE_FIELDS.items():
        assert isinstance(case[field], kind), field
    assert case["change_kind"] in CHANGE_KINDS
    assert case["project_size"] in PROJECT_SIZES
    assert REPO_URL.match(case["repo_url"])
    for commit in ("migration_commit", "base_commit"):
        assert SHA.match(case[commit]["sha"])
        assert case[commit]["url"] == f"{case['repo_url']}/commit/{case[commit]['sha']}"
    assert case["migration_commit"]["sha"] != case["base_commit"]["sha"]
    assert case["migration_commit"]["subject"]
    assert re.match(r"^\d{4}-\d{2}-\d{2}$", case["migration_commit"]["date"])
    assert case["ground_truth"], "every case needs at least one labelled site"


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_ground_truth_sites(case):
    for site in case["ground_truth"]:
        assert set(SITE_FIELDS) | {"scope_reason"} <= set(site)
        assert set(site) <= set(SITE_FIELDS) | {"scope_reason", "after_lines"}
        for field, kind in SITE_FIELDS.items():
            assert isinstance(site[field], kind), field
        assert site["file"].endswith(".py") and not site["file"].startswith("/")
        start, end = site["before_lines"]
        assert 1 <= start <= end
        after = site.get("after_lines")
        if after is not None:
            assert len(after) == 2 and 1 <= after[0] <= after[1]
        assert site["old_api"] and site["new_api"]
        assert 0 < len(site["excerpt_before"]) <= 160
        assert site["change_type"] in IN_SCOPE_TYPES | OUT_OF_SCOPE_TYPES
        assert site["in_scope"] == (site["change_type"] in IN_SCOPE_TYPES)
        if site["in_scope"]:
            assert site["scope_reason"] is None
        else:
            assert isinstance(site["scope_reason"], str) and site["scope_reason"].strip()
