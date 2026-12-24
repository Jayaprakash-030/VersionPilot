"""Shared test setup.

The old-vs-new API comparison (versionpilot/analysis/api_diff.py) downloads packages
from PyPI, so it is turned off for every test by default and its cache points
at a temporary folder. Tests of the comparison turn it back on with
monkeypatch.setenv("VERSIONPILOT_API_DIFF", "1") and use fake packages.
"""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _no_api_diff_downloads(monkeypatch, tmp_path_factory):
    monkeypatch.setenv("VERSIONPILOT_API_DIFF", "0")
    monkeypatch.setenv("VERSIONPILOT_CACHE_DIR", str(tmp_path_factory.mktemp("vp-cache")))
