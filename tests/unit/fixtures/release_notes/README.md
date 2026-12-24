Fixtures for tests/unit/test_release_notes_fetcher.py.

- pypi_pydantic.json: PyPI's JSON reply for pydantic, recorded Dec 2026 and trimmed to
  the info fields used and the 1.9.2 to 2.1.0 releases (one file entry each).
- pydantic_HISTORY.md: pydantic's HISTORY.md, recorded Dec 2026, cut to the
  sections from v2.1.0 down to v1.10.2.
- github_releases_demo_page1.json / page2.json: a made-up "demo" project in the
  shape of GitHub's list-releases reply, used to test paging.
