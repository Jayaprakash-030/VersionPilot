"""Shared HTTP settings for VersionPilot's requests to GitHub, PyPI and OSV.

USER_AGENT is the name VersionPilot gives itself in every request header, so
the services it calls can tell who is asking.
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version


def _package_version() -> str:
    """Return the installed VersionPilot version, or "0.1.0" when it is run from a plain checkout."""
    try:
        return version("versionpilot")
    except PackageNotFoundError:
        return "0.1.0"


USER_AGENT = f"VersionPilot/{_package_version()}"
