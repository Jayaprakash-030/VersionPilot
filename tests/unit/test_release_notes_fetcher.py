"""Tests for release_notes_fetcher, run against recorded and made-up replies (no network)."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.error import HTTPError

import pytest
from packaging.version import Version

from versionpilot.analysis import release_notes_fetcher as rnf
from versionpilot.analysis.release_notes_fetcher import (
    ReleaseNotesFetcherError,
    _extract_github_repo_url,
    _parse_release_tag,
    fetch_dependency_release_notes,
    fetch_release_notes,
    fetch_release_notes_for_range,
    fetch_release_notes_span,
    resolve_pin_lower_bound,
    split_changelog_by_version,
)
from versionpilot.core.retry import RetryError

FIXTURES = Path(__file__).parent / "fixtures" / "release_notes"

PYPI_PYDANTIC = "https://pypi.org/pypi/pydantic/json"
PYDANTIC_RELEASES = "https://api.github.com/repos/pydantic/pydantic/releases?per_page=100&page=1"
PYDANTIC_CONTENTS = "https://api.github.com/repos/pydantic/pydantic/contents/"
PYDANTIC_HISTORY = "https://raw.githubusercontent.com/pydantic/pydantic/HEAD/HISTORY.md"


def _fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _http_error(url: str, code: int) -> HTTPError:
    return HTTPError(url=url, code=code, msg="error", hdrs=None, fp=None)


class FakeWeb:
    """Stands in for _http_get: answers from a dict of URL to bytes, or to an error code."""

    def __init__(self, routes: dict[str, bytes | int], wrap_errors: bool = False) -> None:
        self.routes = routes
        self.wrap_errors = wrap_errors
        self.calls: list[str] = []

    def __call__(
        self, url: str, *, timeout_seconds: int, accept: str = "application/json", max_bytes: int | None = None
    ) -> bytes:
        self.calls.append(url)
        answer = self.routes.get(url, 404)
        if isinstance(answer, int):
            error = _http_error(url, answer)
            if self.wrap_errors:
                raise RetryError("Operation failed after 3 attempts", 3) from error
            raise error
        return answer


@pytest.fixture
def web(monkeypatch):
    def install(routes: dict[str, bytes | int], wrap_errors: bool = False) -> FakeWeb:
        fake = FakeWeb(routes, wrap_errors)
        monkeypatch.setattr(rnf, "_http_get", fake)
        return fake

    return install


def _pypi(version: str, releases: list[str], urls: dict | None = None, description: str = "") -> bytes:
    return json.dumps(
        {
            "info": {
                "version": version,
                "project_urls": urls if urls is not None else {"Source": "https://github.com/acme/demo"},
                "description": description,
                "summary": "",
            },
            "releases": {v: [{"filename": f"demo-{v}.tar.gz", "yanked": False}] for v in releases},
        }
    ).encode()


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        (None, None),
        ("", None),
        ("2.28.0", "2.28.0"),
        ("v2.28.0", "2.28.0"),
        ("1.26,<3", "1.26"),
        (">=1.26,<3", "1.26"),
        ("<=2,>=1", "1"),
        ("==4.2.0,>=3.0", "4.2.0"),
        (">=1.0,>=2.0", "2.0"),
        ("1.5.6, !=1.5.7", "1.5.6"),
        ("~=1.26.0", "1.26.0"),
        ("==2.*", "2"),
        ("<3", None),
        ("!=1.5", None),
        ("not-a-version", None),
    ],
)
def test_resolve_pin_lower_bound(spec, expected):
    assert resolve_pin_lower_bound(spec) == expected


@pytest.mark.parametrize(
    ("tag", "package", "expected"),
    [
        ("v2.1.0", "demo", "2.1.0"),
        ("2.0b3", "demo", "2.0b3"),
        ("release-1.4", "demo", "1.4"),
        ("demo-core-2.1.0", "demo-core", "2.1.0"),
        ("demo_core==2.1.0", "demo-core", "2.1.0"),
        ("other-tool-2.5.0", "demo", None),
        ("other-tool-2.5.0", None, "2.5.0"),
        ("nightly", "demo", None),
    ],
)
def test_parse_release_tag(tag, package, expected):
    version = _parse_release_tag(tag, package)
    assert (str(version) if version else None) == expected


def test_split_changelog_handles_markdown_rst_and_plain_headings():
    text = """# Changelog

Intro text that belongs to no version.

## [2.0.0] - 2024-01-01
### Breaking
- Removed `old()`.

2.0 drops nothing on this line, it is just a sentence.

1.5.0 (2023-06-01)
------------------
* Deprecated `legacy()`.

Version 1.4.2
=============
- Fixed a bug.

## 1.4.2
- A repeated heading is ignored.
"""
    sections = split_changelog_by_version(text, "demo")
    assert list(sections) == [Version("2.0.0"), Version("1.5.0"), Version("1.4.2")]
    assert "Removed `old()`" in sections[Version("2.0.0")]
    assert "just a sentence" in sections[Version("2.0.0")]
    assert sections[Version("1.5.0")] == "* Deprecated `legacy()`."
    assert "repeated" not in sections[Version("1.4.2")]


def test_split_changelog_ignores_headings_that_only_mention_a_version():
    sections = split_changelog_by_version("## Changes since 1.9\n- x\n## demo 2.0\n- y\n", "demo")
    assert list(sections) == [Version("2.0")]


def test_pydantic_range_uses_changelog_when_github_releases_are_unavailable(web):
    fake = web(
        {
            PYPI_PYDANTIC: _fixture("pypi_pydantic.json"),
            PYDANTIC_RELEASES: 403,
            PYDANTIC_CONTENTS: 403,
            PYDANTIC_HISTORY: _fixture("pydantic_HISTORY.md"),
        }
    )

    result = fetch_release_notes_for_range("pydantic", "1.10.2", "2.0")

    assert result["status"] == "ok"
    assert result["source"] == "changelog_file"
    assert result["changelog_files"] == ["HISTORY.md"]
    # 1.10.3 was yanked on PyPI, so it is not part of the range.
    assert "1.10.3" not in result["versions_in_range"]
    assert result["versions_in_range"][0] == "1.10.4"
    assert result["versions_in_range"][-1] == "2.0"
    # Fixes on the 1.10 line came out after 2.0 by date but are inside the range by version.
    assert "1.10.24" in result["versions_with_notes"]
    # The recorded HISTORY.md stops at 1.10.24; newer 1.10 releases have no notes anywhere.
    assert result["versions_without_notes"] == ["1.10.25", "1.10.26", "1.10.27"]
    # Pre-releases leading up to 2.0 are read too, in version order.
    text = result["notes_text"]
    assert text.index("## 1.10.24") < text.index("## 2.0a1") < text.index("## 2.0b3") < text.index("## 2.0\n")
    assert "## 2.0.1" not in text and "## 1.10.2\n" not in text
    assert any("HTTP 403" in error for error in result["fetch_errors"])
    # The API listing failed, so common changelog names were tried on raw.githubusercontent.com.
    assert fake.calls.index(PYDANTIC_HISTORY) > fake.calls.index(PYDANTIC_CONTENTS)


def test_range_reads_github_releases_across_pages_in_version_order(web):
    page1 = "https://api.github.com/repos/acme/demo/releases?per_page=100&page=1"
    page2 = "https://api.github.com/repos/acme/demo/releases?per_page=100&page=2"
    releases = ["1.9.0", "1.9.9", "2.0.0", "2.5.0"] + [f"3.0.{i}" for i in range(0, 98)] + ["3.1.0"]
    fake = web(
        {
            "https://pypi.org/pypi/demo/json": _pypi("3.1.0", releases),
            page1: _fixture("github_releases_demo_page1.json"),
            page2: _fixture("github_releases_demo_page2.json"),
        }
    )

    result = fetch_release_notes_for_range("demo", "1.9.0", "3.0.2", char_limit=100_000)

    assert result["source"] == "github_release_span"
    assert result["versions_in_range"] == ["1.9.9", "2.0.0", "2.5.0", "3.0.0", "3.0.1", "3.0.2"]
    # 2.5.0 is only tagged for another package in the repo, so it has no notes of its own.
    assert result["versions_without_notes"] == ["2.5.0"]
    text = result["notes_text"]
    assert text.index("## 1.9.9") < text.index("## 2.0.0") < text.index("## 3.0.0") < text.index("## 3.0.2")
    assert "Removed `demo.old_api()`" in text
    assert "another package" not in text and "unfinished" not in text
    assert "Latest feature release" not in text
    assert page2 in fake.calls


def test_range_stops_paging_once_every_version_has_notes(web):
    page1 = "https://api.github.com/repos/acme/demo/releases?per_page=100&page=1"
    fake = web(
        {
            "https://pypi.org/pypi/demo/json": _pypi("3.1.0", ["3.0.96", "3.0.97", "3.1.0"]),
            page1: _fixture("github_releases_demo_page1.json"),
        }
    )

    result = fetch_release_notes_for_range("demo", "3.0.96", None)

    assert result["to_version"] == "3.1.0"
    assert result["versions_without_notes"] == []
    assert fake.calls == ["https://pypi.org/pypi/demo/json", page1]


def test_range_falls_back_to_pypi_description_sections(web):
    description = "# demo\n\n## Changelog\n\n### 2.0.0\n- Removed `demo.legacy`.\n\n### 1.0.0\n- First.\n"
    web({"https://pypi.org/pypi/demo/json": _pypi("2.0.0", ["1.0.0", "2.0.0"], urls={}, description=description)})

    result = fetch_release_notes_for_range("demo", "1.0.0")

    assert result["source"] == "pypi_description_sections"
    assert result["notes_text"] == "## 2.0.0\n- Removed `demo.legacy`."


def test_range_reads_text_changelog_linked_from_pypi(web):
    urls = {"Changelog": "https://docs.example.org/CHANGES.md", "Docs": "https://docs.example.org/"}
    web(
        {
            "https://pypi.org/pypi/demo/json": _pypi("2.0.0", ["1.0.0", "2.0.0"], urls=urls),
            "https://docs.example.org/CHANGES.md": b"2.0.0 (2024-01-01)\n- Breaking: renamed `run`.\n",
        }
    )

    result = fetch_release_notes_for_range("demo", ">=1.0,<2")

    assert result["from_version"] == "1.0"
    assert result["source"] == "pypi_changelog_link"
    assert "renamed `run`" in result["notes_text"]


def test_range_uses_changelog_file_listed_by_github_api(web):
    contents = json.dumps(
        [{"type": "file", "name": "README.md"}, {"type": "file", "name": "CHANGES.rst"}]
    ).encode()
    web(
        {
            "https://pypi.org/pypi/demo/json": _pypi("2.0.0", ["1.0.0", "1.5.0", "2.0.0"]),
            "https://api.github.com/repos/acme/demo/releases?per_page=100&page=1": b"[]",
            "https://api.github.com/repos/acme/demo/contents/": contents,
            "https://raw.githubusercontent.com/acme/demo/HEAD/CHANGES.rst": (
                b"2.0.0\n=====\n- Removed X.\n\n1.5.0\n=====\n- Deprecated Y.\n"
            ),
        }
    )

    result = fetch_release_notes_for_range("demo", "1.0.0")

    assert result["changelog_files"] == ["CHANGES.rst"]
    assert result["versions_with_notes"] == ["1.5.0", "2.0.0"]


def test_range_keeps_high_signal_notes_when_cutting_for_length(web):
    bodies = {
        "v1.1": "Fixed a bug. " * 40,
        "v1.2": "Removed `old_api()`; breaking change for plugins. " + "x" * 400,
        "v1.3": "Fixed another bug. " * 30,
        "v2.0": "New major release with a fresh layout. " + "y" * 400,
        "v2.0.1": "Patch release. " * 35,
    }
    releases = json.dumps([{"tag_name": tag, "body": body} for tag, body in bodies.items()]).encode()
    web(
        {
            "https://pypi.org/pypi/demo/json": _pypi("2.0.1", ["1.0", "1.1", "1.2", "1.3", "2.0", "2.0.1"]),
            "https://api.github.com/repos/acme/demo/releases?per_page=100&page=1": releases,
        }
    )

    result = fetch_release_notes_for_range("demo", "1.0", char_limit=1200)

    assert result["versions_with_notes"] == ["1.1", "1.2", "1.3", "2.0", "2.0.1"]
    # The breaking-change notes rank first, then the x.y.0 release; patch notes are cut.
    assert result["versions_truncated"] == ["1.1", "1.3", "2.0.1"]
    text = result["notes_text"]
    assert text.index("## 1.2") < text.index("## 2.0")


def test_range_up_to_date_and_not_found(web):
    web({"https://pypi.org/pypi/demo/json": _pypi("2.0.0", ["2.0.0"])}, wrap_errors=True)
    assert fetch_release_notes_for_range("demo", "2.0.0")["status"] == "up_to_date"
    # A 404 is recognized whether it arrives bare or wrapped by the retry helper.
    missing = fetch_release_notes_for_range("no-such-pkg", "1.0")
    assert missing["status"] == "not_found"
    assert missing["notes_text"] == ""


def test_range_raises_when_pypi_is_unreachable(web):
    web({"https://pypi.org/pypi/demo/json": 503}, wrap_errors=True)
    with pytest.raises(ReleaseNotesFetcherError):
        fetch_release_notes_for_range("demo", "1.0")


def test_unpinned_dependency_gets_latest_version_notes(web):
    releases = json.dumps([{"tag_name": "v2.0.0", "body": "Latest notes"}, {"tag_name": "v1.0.0", "body": "Old"}])
    web(
        {
            "https://pypi.org/pypi/demo/json": _pypi("2.0.0", ["1.0.0", "2.0.0"]),
            "https://api.github.com/repos/acme/demo/releases?per_page=100&page=1": releases.encode(),
        }
    )

    result = fetch_dependency_release_notes("demo", version=None)

    assert result["status"] == "ok"
    assert result["from_version"] is None
    assert result["notes_text"] == "## 2.0.0\nLatest notes"


def test_no_versioned_notes_falls_back_to_pypi_description(web):
    web(
        {
            "https://pypi.org/pypi/demo/json": _pypi(
                "2.0.0", ["1.0.0", "2.0.0"], urls={}, description="Package description with deprecations."
            )
        }
    )

    result = fetch_dependency_release_notes("demo", version="1.0.0")

    assert result["status"] == "ok"
    assert result["source"] == "pypi_description"
    assert result["versions_without_notes"] == ["2.0.0"]
    assert "deprecations" in result["notes_text"]


def test_dependency_release_notes_keeps_older_result_keys(web):
    web({"https://pypi.org/pypi/demo/json": _pypi("2.0.0", ["1.0.0", "2.0.0"], urls={})})

    result = fetch_dependency_release_notes("demo", "1.0,<3")

    for key in ("package", "status", "source", "from_version", "to_version", "latest_version",
                "upstream_repo_url", "notes_text", "version_spec"):
        assert key in result
    assert result["version_spec"] == "1.0,<3"
    assert result["from_version"] == "1.0"
    assert result["status"] == "no_notes_available"


def test_fetch_release_notes_span_pages_and_orders_by_version(web):
    web(
        {
            "https://api.github.com/repos/acme/demo/releases?per_page=100&page=1": _fixture(
                "github_releases_demo_page1.json"
            ),
            "https://api.github.com/repos/acme/demo/releases?per_page=100&page=2": _fixture(
                "github_releases_demo_page2.json"
            ),
        }
    )

    notes = fetch_release_notes_span("https://github.com/acme/demo", "1.9.0", "3.0.1")

    assert notes.index("## 1.9.9") < notes.index("## 2.0.0") < notes.index("## 2.5.0") < notes.index("## 3.0.1")
    assert "## 3.0.2" not in notes and "## 1.9.0" not in notes


def test_fetch_release_notes_span_empty_on_404_and_raises_on_other_errors(web):
    web({}, wrap_errors=True)
    assert fetch_release_notes_span("https://github.com/acme/demo", "1.0", "2.0") == ""

    web({"https://api.github.com/repos/acme/demo/releases?per_page=100&page=1": 500})
    with pytest.raises(ReleaseNotesFetcherError):
        fetch_release_notes_span("https://github.com/acme/demo", "1.0", "2.0")


def test_fetch_release_notes_latest(web):
    url = "https://api.github.com/repos/acme/demo/releases/latest"
    web({url: json.dumps({"body": "latest body"}).encode()})
    assert fetch_release_notes("https://github.com/acme/demo") == "latest body"

    web({})
    assert fetch_release_notes("https://github.com/acme/demo") is None


def test_extract_github_repo_url_skips_sponsors_link():
    urls = {
        "Funding": "https://github.com/sponsors/someone",
        "Source": "https://github.com/pydantic/pydantic.git",
    }
    assert _extract_github_repo_url(urls, None) == "https://github.com/pydantic/pydantic"


def test_markdown_heading_with_long_space_run_is_fast():
    import time

    # Review repro: 4000 spaces took about two minutes with the old pattern.
    text = "#" + " " * 4000 + "x\n## 2.0\n- y\n" + ("#" + " " * 100_000 + "x\n")
    start = time.perf_counter()
    sections = split_changelog_by_version(text, "demo")
    assert time.perf_counter() - start < 1.0
    assert sections == {Version("2.0"): "- y\n#" + " " * 100_000 + "x"}


def test_markdown_heading_trailing_hashes_are_stripped():
    sections = split_changelog_by_version("## v2.0 ##\n- new\n# 1.0.0 #   \n- old\n", "demo")
    assert sections == {Version("2.0"): "- new", Version("1.0.0"): "- old"}


def test_very_long_lines_are_never_headings():
    long_heading = "## 3.0 " + "x" * 300
    sections = split_changelog_by_version(f"## 2.0\n- a\n{long_heading}\n- b\n", "demo")
    assert list(sections) == [Version("2.0")]
    assert long_heading in sections[Version("2.0")]


def test_changelog_past_size_limit_is_ignored(monkeypatch):
    monkeypatch.setattr(rnf, "_MAX_CHANGELOG_BYTES", 30)
    sections = split_changelog_by_version("## 2.0\n- a\n" + "\n" * 40 + "## 1.0\n- b\n", "demo")
    assert list(sections) == [Version("2.0")]


# --- Download safety (changelog links come from package authors) ----------


class _NoNetworkOpener:
    def __init__(self) -> None:
        self.opened: list[str] = []

    def open(self, request, timeout=None):  # noqa: ANN001
        self.opened.append(request.full_url)
        raise AssertionError("no request should be made")


def _fake_dns(monkeypatch, address: str) -> None:
    def fake_getaddrinfo(host, port, *args, **kwargs):  # noqa: ANN001
        return [(2, 1, 6, "", (address, port))]

    monkeypatch.setattr(rnf.socket, "getaddrinfo", fake_getaddrinfo)


@pytest.mark.parametrize(
    "url",
    [
        "http://docs.example.org/CHANGES.md",
        "https://localhost/CHANGES.md",
        "https://127.0.0.1/CHANGES.md",
        "https://169.254.169.254/latest/meta-data",
        "https://10.0.0.5/CHANGES.md",
        "https://[::1]/CHANGES.md",
        "https://printer.local/CHANGES.md",
        "https://user:pw@docs.example.org/CHANGES.md",
        "https://docs.example.org:8443/CHANGES.md",
        "file:///etc/passwd",
    ],
)
def test_unsafe_changelog_addresses_are_refused_without_a_request(monkeypatch, url):
    _fake_dns(monkeypatch, "93.184.216.34")
    opener = _NoNetworkOpener()
    monkeypatch.setattr(rnf, "build_opener", lambda *handlers: opener)
    with pytest.raises(RetryError) as caught:
        rnf._download_text(url, timeout_seconds=1)
    assert isinstance(caught.value.__cause__, rnf.UnsafeDownloadError)
    assert opener.opened == []


def test_public_name_resolving_to_private_address_is_refused(monkeypatch):
    _fake_dns(monkeypatch, "192.168.1.10")
    opener = _NoNetworkOpener()
    monkeypatch.setattr(rnf, "build_opener", lambda *handlers: opener)
    with pytest.raises(RetryError) as caught:
        rnf._download_text("https://docs.example.org/CHANGES.md", timeout_seconds=1)
    assert "not a public" in str(caught.value.__cause__)
    assert opener.opened == []


def test_host_that_cannot_be_looked_up_is_refused(monkeypatch):
    def failing_getaddrinfo(*args, **kwargs):  # noqa: ANN001
        raise OSError("no such host")

    monkeypatch.setattr(rnf.socket, "getaddrinfo", failing_getaddrinfo)
    with pytest.raises(rnf.UnsafeDownloadError):
        rnf._check_download_url("https://docs.example.org/CHANGES.md")


def test_known_hosts_and_public_hosts_pass(monkeypatch):
    def no_dns(*args, **kwargs):  # noqa: ANN001
        raise AssertionError("known hosts need no lookup")

    monkeypatch.setattr(rnf.socket, "getaddrinfo", no_dns)
    rnf._check_download_url("https://api.github.com/repos/a/b/releases")
    rnf._check_download_url("https://raw.githubusercontent.com/a/b/HEAD/CHANGES.md")
    rnf._check_download_url("https://pypi.org/pypi/demo/json")
    _fake_dns(monkeypatch, "93.184.216.34")
    rnf._check_download_url("https://docs.example.org/CHANGES.md")


def test_pypi_changelog_links_skip_unsafe_addresses():
    links = rnf._changelog_links_from_pypi(
        {
            "Changelog": "http://docs.example.org/CHANGES.md",
            "Release notes": "https://127.0.0.1/CHANGES.md",
            "History": "https://intranet.local/HISTORY.md",
            "Changes": "https://docs.example.org/CHANGES.md",
            "News": "https://github.com/acme/demo/blob/main/NEWS.md",
        }
    )
    assert links == [
        "https://docs.example.org/CHANGES.md",
        "https://raw.githubusercontent.com/acme/demo/main/NEWS.md",
    ]


def _redirect(handler, from_url: str, to_url: str, headers: dict | None = None):
    from urllib.request import Request

    request = Request(from_url, headers=headers or {})
    return handler.redirect_request(request, None, 302, "Found", {}, to_url)


def test_redirect_to_another_host_or_plain_http_is_refused(monkeypatch):
    _fake_dns(monkeypatch, "93.184.216.34")
    handler = rnf._SameHostRedirectHandler()
    with pytest.raises(rnf.UnsafeDownloadError):
        _redirect(handler, "https://docs.example.org/CHANGES.md", "https://169.254.169.254/")
    with pytest.raises(rnf.UnsafeDownloadError):
        _redirect(handler, "https://docs.example.org/CHANGES.md", "https://evil.example.com/x.md")
    with pytest.raises(rnf.UnsafeDownloadError):
        _redirect(handler, "https://docs.example.org/CHANGES.md", "http://docs.example.org/CHANGES.md")


def test_redirect_on_same_host_is_followed_and_token_stays_on_github():
    handler = rnf._SameHostRedirectHandler()
    follow = _redirect(
        handler,
        "https://api.github.com/repos/old/name/releases",
        "/repositories/1/releases",
        headers={"Authorization": "Bearer secret"},
    )
    assert follow.full_url == "https://api.github.com/repositories/1/releases"
    assert follow.get_header("Authorization") == "Bearer secret"
    follow = _redirect(
        handler,
        "https://raw.githubusercontent.com/a/b/HEAD/CHANGES.md",
        "https://raw.githubusercontent.com/a/c/HEAD/CHANGES.md",
        headers={"Authorization": "Bearer secret"},
    )
    assert follow.get_header("Authorization") is None


class _FakeResponse:
    def __init__(self, chunks: list[bytes], content_length: str | None = None, delay: float = 0.0) -> None:
        self.chunks = list(chunks)
        self.headers = {"Content-Length": content_length} if content_length else {}
        self.delay = delay

    def read(self, size: int = -1) -> bytes:
        import time

        time.sleep(self.delay)
        return self.chunks.pop(0) if self.chunks else b""


def test_download_stops_at_size_limit_while_reading():
    response = _FakeResponse([b"x" * 600, b"x" * 600])
    with pytest.raises(rnf.DownloadTooLargeError):
        rnf._read_limited(response, max_bytes=1000, deadline=float("inf"))


def test_download_refused_early_when_declared_size_is_too_big():
    response = _FakeResponse([b"small"], content_length="5000000")
    with pytest.raises(rnf.DownloadTooLargeError):
        rnf._read_limited(response, max_bytes=1000, deadline=float("inf"))


def test_slow_download_stops_at_the_deadline():
    import time

    response = _FakeResponse([b"a"] * 100, delay=0.02)
    start = time.monotonic()
    with pytest.raises(rnf.UnsafeDownloadError):
        rnf._read_limited(response, max_bytes=10_000, deadline=time.monotonic() + 0.1)
    assert time.monotonic() - start < 1.0


def test_oversized_changelog_is_skipped_not_raised(monkeypatch):
    class Opener:
        def open(self, request, timeout=None):  # noqa: ANN001
            return _Context(_FakeResponse([b"x" * 50, b"x" * 50]))

    class _Context:
        def __init__(self, response):  # noqa: ANN001
            self.response = response

        def __enter__(self):
            return self.response

        def __exit__(self, *exc):  # noqa: ANN002
            return False

    monkeypatch.setattr(rnf, "build_opener", lambda *handlers: Opener())
    monkeypatch.setattr(rnf, "_MAX_CHANGELOG_BYTES", 60)
    assert rnf._download_text("https://raw.githubusercontent.com/a/b/HEAD/CHANGES.md", timeout_seconds=1) is None


def test_refused_pypi_link_is_listed_in_fetch_errors(web, monkeypatch):
    real_download = rnf._download_text
    fake = web(
        {
            "https://pypi.org/pypi/demo/json": _pypi(
                "2.0.0", ["1.0.0", "2.0.0"], urls={"Changelog": "https://docs.example.org/CHANGES.md"}
            ),
        }
    )

    def guarded_download(url, *, timeout_seconds):  # noqa: ANN001
        if "docs.example.org" in url:
            _fake_dns(monkeypatch, "10.1.2.3")
            try:
                rnf._check_download_url(url)
            except rnf.UnsafeDownloadError as exc:
                raise RetryError("Operation failed after 1 attempt", 1) from exc
        return real_download(url, timeout_seconds=timeout_seconds)

    monkeypatch.setattr(rnf, "_download_text", guarded_download)
    result = fetch_release_notes_for_range("demo", "1.0.0", "2.0.0")
    assert "https://docs.example.org/CHANGES.md" not in fake.calls
    assert any("pypi changelog link" in error for error in result["fetch_errors"])
