"""Collect the release notes for every version a dependency upgrade crosses.

PyPI is the Python Package Index, where Python packages are published. Given a
package and the version range of an upgrade (for example pydantic 1.10.2 to
2.0), this file lists every version PyPI has published in that range and finds
notes for each one, from these places in order:

1. GitHub releases, read page by page (not just the newest 30).
2. Changelog files in the GitHub repo (CHANGELOG, CHANGES, HISTORY, NEWS),
   split into one section per version.
3. A plain-text changelog linked from the package's PyPI page.
4. Version sections inside the package description on PyPI.

Notes are put in version order, not release-date order, since old branches
often get fixes after a new major version is out. The result says which
versions had no notes anywhere. The text is then read by changelog_analyzer.py
and the rules extractor. Used by the agent pipeline's evidence step (through
the tool registry) and the MCP server.

Main entry point: fetch_release_notes_for_range. The older helpers
fetch_dependency_release_notes, fetch_release_notes_span, fetch_release_notes
and resolve_pin_lower_bound keep their names and arguments.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urljoin, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from versionpilot.core.dependency_parser import version_from_specifiers
from versionpilot.core.github_client import parse_repo_url
from versionpilot.core.http import USER_AGENT
from versionpilot.core.retry import RetryError, run_with_retry

# Work limits, so one huge project cannot make a scan crawl or flood the report.
_RELEASES_PER_PAGE = 100
_DEFAULT_MAX_RELEASE_PAGES = 10
_MAX_CHANGELOG_FILES = 2
_MAX_CHANGELOG_BYTES = 3_000_000
# Limits for any one download: JSON replies (PyPI's for big packages runs to
# tens of megabytes) and a total time, since the timeout only covers a single
# read and a slow server could otherwise trickle data forever.
_MAX_JSON_BYTES = 64_000_000
_MAX_DOWNLOAD_SECONDS = 30.0
_DOWNLOAD_CHUNK_BYTES = 64 * 1024
# Hosts this file builds addresses for itself; anything else (a changelog link
# from a package's PyPI page) must also resolve only to public addresses.
_KNOWN_HOSTS = frozenset({"api.github.com", "raw.githubusercontent.com", "pypi.org", "github.com"})
_LOCAL_NAME_SUFFIXES = (".localhost", ".local", ".internal", ".localdomain", ".home.arpa")
_PER_VERSION_CHAR_LIMIT = 6_000
_DEFAULT_CHAR_LIMIT = 30_000
_SPAN_CHAR_LIMIT = 12_000

_CHANGELOG_NAME = re.compile(
    r"^(?:changelog|changes|history|news|release[-_ ]?notes|releases)"
    r"(?:\.(?:md|markdown|rst|txt))?$",
    re.IGNORECASE,
)
# Tried directly when the GitHub API cannot list the repo's files.
_CHANGELOG_GUESSES = (
    "CHANGELOG.md",
    "CHANGES.md",
    "HISTORY.md",
    "NEWS.md",
    "CHANGELOG.rst",
    "CHANGES.rst",
    "HISTORY.rst",
    "NEWS.rst",
    "docs/changelog.md",
    "docs/changelog.rst",
)
_TEXT_CHANGELOG_SUFFIXES = (".md", ".markdown", ".rst", ".txt")

# A version number as it appears in tags and headings: "2.0", "v1.10.2", "2.0b3".
_VERSION_TEXT = (
    r"\d+(?:\.\d+)+"
    r"(?:[-_.]?(?:a|b|c|rc|alpha|beta|pre|preview)[-_.]?\d*)?"
    r"(?:[-_.]?post[-_.]?\d*)?"
    r"(?:[-_.]?dev[-_.]?\d*)?"
)
_TAG_SUFFIX = re.compile(rf"[vV]?({_VERSION_TEXT})$", re.IGNORECASE)
_GENERIC_TAG_PREFIXES = frozenset({"", "v", "release", "rel", "version"})
_RST_UNDERLINE = re.compile(r"^([=\-~^*+#`'\".])\1{2,}\s*$")
# Linear-time on purpose: trailing "#" and spaces are stripped in Python
# (see _markdown_heading_text), because a lazy group followed by "\s*#*\s*$"
# backtracks for minutes on a heading with thousands of spaces.
_MARKDOWN_HEADING = re.compile(r"^#{1,6}\s+(.*)$")
# Lines longer than this are never treated as headings, and a changelog is
# cut to _MAX_CHANGELOG_BYTES characters before it is split, so a crafted
# file cannot make the heading checks crawl.
_MAX_HEADING_CHARS = 200
# What may follow the version on a plain (unmarked) heading line: nothing, a
# date, or punctuation such as "(2023-06-30)" or "- 2023-06-30".
_PLAIN_HEADING_TAIL = re.compile(r"^\]?\s*(?:$|[-:(\u2013\u2014]|\d{4}[-/.])")

# Labels for where each version's notes came from, and the summary names
# used in the result's "source" field.
_SOURCE_SUMMARY = {
    "github_release": "github_release_span",
    "changelog_file": "changelog_file",
    "pypi_changelog_link": "pypi_changelog_link",
    "pypi_description": "pypi_description_sections",
}


class ReleaseNotesFetcherError(Exception):
    """Raised when release notes from GitHub or package details from PyPI cannot be downloaded."""

    pass


def resolve_pin_lower_bound(version_spec: str | None) -> str | None:
    """Work out the lowest version a version rule allows, to use as the "from" version.

    A pin is an exact version ("2.31.0"); a range is a rule like ">=1.26,<3".
    A clause with no operator is read as ``>=``, so "1.26,<3" works too. An
    exact ``==`` pin wins; otherwise the answer is the largest lower bound
    (``>=``, ``>``, ``~=`` or a wildcard ``==``), as in
    dependency_parser.version_from_specifiers.

    Args:
        version_spec: The version text from a dependency file, or None.

    Returns:
        A version string such as "1.26", or None when the text is empty,
        cannot be read, or has no lower bound (for example only "<3").
    """
    if not version_spec or not str(version_spec).strip():
        return None

    raw = str(version_spec).strip()
    try:
        return str(Version(raw.lstrip("vV")))
    except InvalidVersion:
        pass

    spec_set: SpecifierSet | None
    try:
        spec_set = SpecifierSet(raw)
    except InvalidSpecifier:
        parts: list[str] = []
        for part in raw.split(","):
            clause = part.strip()
            if not clause:
                continue
            if clause[0] in "<>=!~":
                parts.append(clause)
            else:
                parts.append(f">={clause}")
        try:
            spec_set = SpecifierSet(",".join(parts))
        except InvalidSpecifier:
            return None

    return version_from_specifiers(spec_set)


# --- HTTP ------------------------------------------------------------------


def _github_headers() -> dict[str, str]:
    """Build the headers for GitHub API requests, adding the GITHUB_TOKEN environment variable as a login when it is set."""
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
    }
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


class UnsafeDownloadError(ValueError):
    """Raised when a download is refused: not https, not a public host, a redirect off the host, too big or too slow.

    A ValueError, so it is never retried and callers that already handle
    ValueError for bad downloads handle it too.
    """


class DownloadTooLargeError(UnsafeDownloadError):
    """Raised when a reply is bigger than the size limit for that download."""


def _url_shape_problem(url: str) -> str | None:
    """Check the parts of an address that can be judged without a network lookup; return the problem, or None if it looks fine.

    The address must be https, carry no user name or password, use the
    standard port, and not name this machine or a private network directly
    ("localhost", "10.0.0.5", "printer.local").
    """
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        return "address cannot be read"
    if parsed.scheme != "https":
        return "only https addresses are fetched"
    host = (parsed.hostname or "").rstrip(".").lower()
    if not host:
        return "address has no host"
    if parsed.username or parsed.password:
        return "address carries a login"
    if port not in (None, 443):
        return "address uses a non-standard port"
    if host == "localhost" or host.endswith(_LOCAL_NAME_SUFFIXES):
        return "address names a local host"
    try:
        literal = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None
    if not literal.is_global:
        return "address is not a public internet address"
    return None


def _check_download_url(url: str) -> None:
    """Refuse an address this file should not download from.

    Hosts this file builds addresses for itself (GitHub, PyPI) only get the
    shape checks. Any other host, such as a changelog link from a package's
    PyPI page, must also resolve to public internet addresses only, so a
    package author cannot point a scan at a private or local machine.

    Raises:
        UnsafeDownloadError: With the reason the address was refused.
    """
    problem = _url_shape_problem(url)
    if problem:
        raise UnsafeDownloadError(problem)
    host = (urlparse(url).hostname or "").rstrip(".").lower()
    if host in _KNOWN_HOSTS:
        return
    try:
        answers = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError) as exc:
        raise UnsafeDownloadError(f"host {host} could not be looked up") from exc
    for answer in answers:
        try:
            address = ipaddress.ip_address(str(answer[4][0]).split("%", 1)[0])
        except ValueError as exc:
            raise UnsafeDownloadError(f"host {host} gave an unreadable address") from exc
        if not address.is_global or address.is_multicast:
            raise UnsafeDownloadError(f"host {host} is not a public internet address")


class _SameHostRedirectHandler(HTTPRedirectHandler):
    """Follow a redirect only to an https address on the same host as the request.

    A redirect to plain http or to another host is refused, so a public link
    cannot bounce a download to a private address, and the GitHub token
    (sent only to api.github.com) never leaves that host.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401, ANN001
        """Check the redirect target, then let urllib build the follow-up request."""
        target = urljoin(req.full_url, newurl)
        old_host = (urlparse(req.full_url).hostname or "").lower()
        new_host = (urlparse(target).hostname or "").lower()
        if new_host != old_host:
            raise UnsafeDownloadError(f"redirect to another host ({new_host or 'none'}) refused")
        _check_download_url(target)
        new_request = super().redirect_request(req, fp, code, msg, headers, target)
        if new_request is not None and new_host != "api.github.com":
            new_request.remove_header("Authorization")
        return new_request


def _read_limited(response: Any, *, max_bytes: int, deadline: float) -> bytes:
    """Read a reply in chunks, stopping once it passes max_bytes or the deadline (a time.monotonic value).

    Raises:
        DownloadTooLargeError: When the reply (or its Content-Length) is over max_bytes.
        UnsafeDownloadError: When the reply is still arriving at the deadline.
    """
    declared = response.headers.get("Content-Length") if getattr(response, "headers", None) else None
    if declared and str(declared).isdigit() and int(declared) > max_bytes:
        raise DownloadTooLargeError(f"reply is {declared} bytes, over the {max_bytes} limit")
    chunks: list[bytes] = []
    total = 0
    while True:
        if time.monotonic() > deadline:
            raise UnsafeDownloadError("download took too long")
        chunk = response.read(_DOWNLOAD_CHUNK_BYTES)
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if total > max_bytes:
            raise DownloadTooLargeError(f"reply is over the {max_bytes} byte limit")
        chunks.append(chunk)


def _http_get(
    url: str,
    *,
    timeout_seconds: int,
    accept: str = "application/json",
    max_bytes: int = _MAX_JSON_BYTES,
) -> bytes:
    """Download one URL (with retries for temporary failures) and return the raw bytes.

    GitHub API requests get the GitHub headers, including the token when one
    is set; no other host ever sees the token. Only https addresses on public
    hosts are fetched (see _check_download_url), redirects must stay on the
    same host, and a reply is cut off past max_bytes or _MAX_DOWNLOAD_SECONDS.
    Every network request in this file goes through here, which is also the
    one place tests replace.

    Raises:
        HTTPError, RetryError, URLError or TimeoutError when the download fails;
        RetryError wrapping an UnsafeDownloadError when it is refused.
    """
    if urlparse(url).netloc == "api.github.com":
        headers = _github_headers()
    else:
        headers = {"Accept": accept, "User-Agent": USER_AGENT}
    request = Request(url, headers=headers)
    opener = build_opener(_SameHostRedirectHandler)

    def _operation() -> bytes:
        """Check the address, make one request and return the reply body."""
        _check_download_url(url)
        deadline = time.monotonic() + _MAX_DOWNLOAD_SECONDS
        with opener.open(request, timeout=timeout_seconds) as response:
            return _read_limited(response, max_bytes=max_bytes, deadline=deadline)

    return run_with_retry(_operation)


def _get_json(url: str, *, timeout_seconds: int) -> Any:
    """Download a URL and decode its JSON reply."""
    return json.loads(_http_get(url, timeout_seconds=timeout_seconds).decode("utf-8"))


def _http_status(exc: BaseException) -> int | None:
    """Return the HTTP status code behind a failed download (404, 403, ...), or None for network errors.

    Works whether the HTTPError arrives directly or wrapped in a RetryError.
    """
    for candidate in (exc, exc.__cause__):
        if isinstance(candidate, HTTPError):
            return candidate.code
    return None


def _describe(exc: BaseException) -> str:
    """Short text for a download failure, naming the HTTP status when there is one."""
    status = _http_status(exc)
    if status is not None:
        return f"HTTP {status}"
    cause = exc.__cause__ or exc
    return f"{type(cause).__name__}: {cause}"


_DOWNLOAD_ERRORS = (HTTPError, RetryError, URLError, TimeoutError, ValueError, UnicodeDecodeError)


# --- Versions and tags -----------------------------------------------------


def _normalize_name(name: str) -> str:
    """Normalize a package name the way PyPI does (lower case, runs of "-", "_", "." become "-")."""
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def _parse_release_tag(tag: str, package_name: str | None = None) -> Version | None:
    """Read a release tag such as "v2.1.0", "2.0b3" or "pydantic-core-2.1.0" as a version.

    A tag with text before the version number (a monorepo tag like
    "langchain-core==0.2.1") only counts when that text is the package's own
    name or a generic word like "release", so another package's notes are
    never mixed in. Without a package name, any prefix is accepted.

    Returns:
        The version, or None if the tag does not name one (or names another package).
    """
    cleaned = tag.strip()
    if not cleaned:
        return None
    try:
        return Version(cleaned)
    except InvalidVersion:
        pass

    match = _TAG_SUFFIX.search(cleaned)
    if not match:
        return None
    prefix = cleaned[: match.start()].strip().rstrip("-_/@=: ").strip()
    if package_name is not None:
        normalized_prefix = _normalize_name(prefix) if prefix else ""
        if normalized_prefix not in _GENERIC_TAG_PREFIXES and not normalized_prefix.endswith(
            _normalize_name(package_name)
        ):
            return None
    try:
        return Version(match.group(1))
    except InvalidVersion:
        return None


def _published_versions(releases: Any) -> list[Version]:
    """Read the versions PyPI lists for a package, skipping unreadable ones and releases whose files were all yanked (withdrawn)."""
    versions: list[Version] = []
    if not isinstance(releases, dict):
        return versions
    for raw_version, files in releases.items():
        try:
            version = Version(str(raw_version))
        except InvalidVersion:
            continue
        if isinstance(files, list) and files and all(
            isinstance(f, dict) and f.get("yanked") for f in files
        ):
            continue
        versions.append(version)
    return sorted(set(versions))


def _range_versions(
    published: list[Version], low: Version | None, high: Version
) -> tuple[list[Version], list[Version]]:
    """Work out which versions an upgrade from low to high crosses.

    Returns two lists: the final releases with low < version <= high (plus
    high itself, even if it is a pre-release or missing from PyPI), and the
    pre-releases (alphas, betas, release candidates) leading up to one of
    those final releases, whose notes are worth reading too. With no low
    version, only high is in range.
    """
    if low is None:
        return [high], []
    finals = [v for v in published if low < v <= high and not v.is_prerelease]
    if high not in finals:
        finals.append(high)
    final_set = {Version(v.base_version) for v in finals}
    previews = [
        v
        for v in published
        if low < v < high and v.is_prerelease and Version(v.base_version) in final_set
    ]
    return sorted(finals), sorted(previews)


# --- Splitting changelog text into versions --------------------------------


def _heading_version(heading: str, package_name: str | None, *, plain: bool) -> Version | None:
    """Return the version a changelog heading is about, or None if it is not a version heading.

    Accepted shapes include "v2.0 (2023-06-30)", "[2.0.0] - 2023-01-01",
    "Version 2.0", "Release 1.4.2" and "<package> 2.0". A heading such as
    "Changes since 1.9" is not a version heading. For a plain line with no
    heading markup (plain=True), only a date or punctuation may follow the
    version, so a sentence like "2.0 drops Python 3.7" is not taken for one.
    """
    words = [r"version", r"release", r"v"]
    if package_name:
        parts = [re.escape(p) for p in re.split(r"[-_.]+", package_name) if p]
        if parts:
            words.append(r"[-_. ]?".join(parts))
    pattern = re.compile(
        rf"^\W*(?:(?:{'|'.join(words)})\W+)?[vV]?({_VERSION_TEXT})(?![\w.])",
        re.IGNORECASE,
    )
    text = heading.strip()
    match = pattern.match(text)
    if not match:
        return None
    if plain and not _PLAIN_HEADING_TAIL.match(text[match.end():]):
        return None
    try:
        return Version(match.group(1))
    except InvalidVersion:
        return None


def _markdown_heading_text(line: str) -> str | None:
    """Return the text of a markdown heading line ("## v2.0 ##" gives "v2.0"), or None if the line is not one."""
    match = _MARKDOWN_HEADING.match(line)
    if not match:
        return None
    return match.group(1).rstrip().rstrip("#").rstrip()


def split_changelog_by_version(text: str, package_name: str | None = None) -> dict[Version, str]:
    """Split a changelog or description into one block of text per version.

    A new block starts at each heading that names a version: a markdown
    heading ("## v2.0"), a reStructuredText heading (a line underlined with
    "=", "-", "~" and so on), or a plain line such as "2.0.0 (2023-06-30)" or
    "Version 2.0". Everything up to the next version heading belongs to that
    version, including sub-headings like "### Fixes". Text before the first
    version heading is dropped. If a version appears twice, the first block
    is kept.

    Args:
        text: The changelog text.
        package_name: Lets headings like "pydantic 2.0" be recognized.

    Only lines of up to _MAX_HEADING_CHARS characters can be headings, and
    text past _MAX_CHANGELOG_BYTES characters is ignored, so a crafted
    changelog cannot stall the scan.

    Returns:
        A dict from version to its text (possibly empty).
    """
    lines = text[:_MAX_CHANGELOG_BYTES].splitlines()
    sections: dict[Version, list[str]] = {}
    current: list[str] | None = None
    skip_underline = False

    for index, raw_line in enumerate(lines):
        if skip_underline:
            skip_underline = False
            continue
        line = raw_line.strip()
        next_line = lines[index + 1].strip() if index + 1 < len(lines) else ""

        version: Version | None = None
        if len(line) > _MAX_HEADING_CHARS:
            if current is not None:
                current.append(raw_line.rstrip())
            continue
        markdown = _markdown_heading_text(line)
        if markdown is not None:
            version = _heading_version(markdown, package_name, plain=False)
        elif line and len(next_line) <= _MAX_HEADING_CHARS and _RST_UNDERLINE.match(next_line) and not _RST_UNDERLINE.match(line):
            version = _heading_version(line, package_name, plain=False)
            skip_underline = version is not None
        elif line and len(line) <= 80 and not line.startswith(("-", "*", "+")):
            version = _heading_version(line, package_name, plain=True)

        if version is not None:
            if version in sections:
                current = None  # repeated heading: keep the first block
            else:
                current = []
                sections[version] = current
            continue
        if current is not None:
            current.append(raw_line.rstrip())

    return {version: "\n".join(body).strip() for version, body in sections.items()}


# --- Collecting notes from each source -------------------------------------


@dataclass
class _Collected:
    """Notes found so far for a range, keyed by version, with where each came from."""

    wanted: list[Version]
    notes: dict[Version, tuple[str, str]] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    changelog_files: list[str] = field(default_factory=list)

    def floor(self) -> Version:
        """The oldest version of interest; GitHub release pages older than this stop the search."""
        return min(self.wanted)

    def missing(self) -> list[Version]:
        """Versions in the range that still have no notes."""
        return [v for v in self.wanted if v not in self.notes]

    def add(self, version: Version, source: str, text: str) -> None:
        """Record notes for a version in the range, unless it already has some or the text is empty."""
        if version in self.notes or version not in self.wanted or not text.strip():
            return
        self.notes[version] = (source, text.strip())


class _SpanCollected(_Collected):
    """A _Collected that accepts any version inside (low, high] instead of a fixed list."""

    def __init__(self, low: Version, high: Version) -> None:
        """Set up an open range from low (excluded) to high (included)."""
        super().__init__(wanted=[high])
        self.low = low
        self.high = high

    def floor(self) -> Version:
        """The range's lower end."""
        return self.low

    def missing(self) -> list[Version]:
        """Never finished early: any page may hold more releases in the range."""
        return [self.high]

    def add(self, version: Version, source: str, text: str) -> None:
        """Record notes for any version inside the range."""
        if self.low < version <= self.high and version not in self.notes and text.strip():
            self.notes[version] = (source, text.strip())


def _collect_from_github_releases(
    repo_url: str,
    package_name: str | None,
    collected: _Collected,
    *,
    timeout_seconds: int,
    max_pages: int,
) -> None:
    """Read GitHub releases page by page and record the notes of every release in the range.

    Stops early when every version has notes, when a page is the last one,
    or when a whole page holds only releases older than the range (GitHub
    lists newest first by date, so older pages will not help). Draft releases
    are skipped. A failure is noted in collected.errors, not raised.
    """
    ref = parse_repo_url(repo_url)
    floor = collected.floor()
    for page in range(1, max_pages + 1):
        if not collected.missing():
            return
        url = (
            f"https://api.github.com/repos/{ref.owner}/{ref.repo}/releases"
            f"?per_page={_RELEASES_PER_PAGE}&page={page}"
        )
        try:
            releases = _get_json(url, timeout_seconds=timeout_seconds)
        except _DOWNLOAD_ERRORS as exc:
            collected.errors.append(f"github releases page {page}: {_describe(exc)}")
            return
        if not isinstance(releases, list) or not releases:
            return

        reached_range = False
        for release in releases:
            if not isinstance(release, dict) or release.get("draft"):
                continue
            version = _parse_release_tag(str(release.get("tag_name") or ""), package_name)
            if version is None:
                continue
            if version >= floor:
                reached_range = True
            body = release.get("body")
            if isinstance(body, str):
                collected.add(version, "github_release", body)

        if len(releases) < _RELEASES_PER_PAGE or not reached_range:
            return


def _raw_github_url(owner: str, repo: str, path: str, ref: str = "HEAD") -> str:
    """Build the raw.githubusercontent.com address of a file in a repo (default branch unless ref is given)."""
    return f"https://raw.githubusercontent.com/{owner}/{repo}/{ref}/{quote(path)}"


def _find_changelog_paths(repo_url: str, *, timeout_seconds: int) -> list[str] | None:
    """List the changelog files in a repo's top folder (or its docs folder if the top has none).

    Returns:
        Paths such as ["HISTORY.md"], markdown files first; or None when the
        GitHub API cannot be used (rate limited or blocked), so the caller can
        guess common names instead.
    """
    ref = parse_repo_url(repo_url)
    found: list[str] = []
    for folder in ("", "docs"):
        url = f"https://api.github.com/repos/{ref.owner}/{ref.repo}/contents/{folder}"
        try:
            entries = _get_json(url, timeout_seconds=timeout_seconds)
        except _DOWNLOAD_ERRORS as exc:
            if folder == "":
                return [] if _http_status(exc) == 404 else None
            continue
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, dict) and entry.get("type") == "file":
                name = str(entry.get("name") or "")
                if _CHANGELOG_NAME.match(name):
                    found.append(f"{folder}/{name}" if folder else name)
        if found:
            break
    return sorted(found, key=lambda path: (not path.lower().endswith(".md"), path))


def _download_text(url: str, *, timeout_seconds: int) -> str | None:
    """Download a text file, returning None if it is missing (404) or too big; other failures raise.

    Refused addresses (not https, not public, redirected elsewhere) raise a
    RetryError wrapping an UnsafeDownloadError, which callers list in
    fetch_errors.
    """
    try:
        data = _http_get(
            url,
            timeout_seconds=timeout_seconds,
            accept="text/plain",
            max_bytes=_MAX_CHANGELOG_BYTES,
        )
    except _DOWNLOAD_ERRORS as exc:
        if _http_status(exc) == 404:
            return None
        if isinstance(exc, DownloadTooLargeError) or isinstance(exc.__cause__, DownloadTooLargeError):
            return None
        raise
    if len(data) > _MAX_CHANGELOG_BYTES:
        return None
    return data.decode("utf-8", errors="replace")


def _collect_from_changelog_files(
    repo_url: str,
    package_name: str | None,
    collected: _Collected,
    *,
    timeout_seconds: int,
    extra_urls: list[str],
) -> None:
    """Fill versions that still have no notes from changelog files.

    extra_urls (changelog files linked from PyPI) are tried first, then the
    repo's own changelog files, found with the GitHub API when it is
    available or by trying common names (CHANGELOG.md, HISTORY.md, ...)
    otherwise. At most two files are read.
    """
    if not collected.missing():
        return
    ref = parse_repo_url(repo_url)
    paths = _find_changelog_paths(repo_url, timeout_seconds=timeout_seconds)
    guessing = paths is None
    candidates = list(extra_urls) + [
        _raw_github_url(ref.owner, ref.repo, path) for path in (_CHANGELOG_GUESSES if paths is None else paths)
    ]

    read = 0
    for url in candidates:
        if read >= _MAX_CHANGELOG_FILES or not collected.missing():
            return
        name = url.rsplit("/", 1)[-1]
        try:
            text = _download_text(url, timeout_seconds=timeout_seconds)
        except _DOWNLOAD_ERRORS as exc:
            collected.errors.append(f"changelog {name}: {_describe(exc)}")
            continue
        if text is None:
            continue
        sections = split_changelog_by_version(text, package_name)
        if not sections and guessing:
            continue
        read += 1
        collected.changelog_files.append(name)
        for version, body in sections.items():
            collected.add(version, "changelog_file", body)


def _changelog_links_from_pypi(project_urls: Any) -> list[str]:
    """Pick plain-text changelog files out of the links on a package's PyPI page.

    Only links labeled like a changelog ("Changelog", "Release notes",
    "History", ...) count, and only https links to a public-looking host
    (see _url_shape_problem). A GitHub "blob" link (a file page) is turned
    into its raw file address; other links count only if they end in .md,
    .rst or .txt, since a docs web page cannot be split into versions
    reliably. The host is checked again, with a lookup, when downloading.
    """
    links: list[str] = []
    if not isinstance(project_urls, dict):
        return links
    for label, url in project_urls.items():
        if not isinstance(url, str) or not re.search(r"change|history|news|release", str(label), re.I):
            continue
        parsed = urlparse(url)
        parts = [p for p in parsed.path.split("/") if p]
        if _url_shape_problem(url):
            continue
        if parsed.netloc == "github.com" and len(parts) >= 5 and parts[2] == "blob":
            links.append(_raw_github_url(parts[0], parts[1], "/".join(parts[4:]), ref=parts[3]))
        elif parsed.path.lower().endswith(_TEXT_CHANGELOG_SUFFIXES):
            links.append(url)
    return links


# --- PyPI ------------------------------------------------------------------


# GitHub pages that are not repositories (e.g. a Sponsors link in project_urls).
_NON_REPO_GITHUB_PATHS = frozenset({"sponsors", "orgs", "features", "marketplace", "apps"})


def _extract_github_repo_url(
    project_urls: dict[str, str] | None, home_page: str | None
) -> str | None:
    """Find the project's GitHub repository link among the links PyPI lists for it.

    Checks the project_urls values first, then the home page. Takes the
    first github.com link with an owner and repo name, skipping GitHub pages
    that are not repositories (such as Sponsors), and returns it as
    "https://github.com/<owner>/<repo>". Returns None if there is none.
    """
    candidates: list[str] = []
    if isinstance(project_urls, dict):
        candidates.extend(str(v) for v in project_urls.values() if isinstance(v, str))
    if isinstance(home_page, str) and home_page.strip():
        candidates.append(home_page.strip())

    for url in candidates:
        try:
            parsed = urlparse(url)
        except Exception:  # noqa: BLE001
            continue
        if parsed.netloc != "github.com":
            continue
        parts = [p for p in parsed.path.strip("/").split("/") if p]
        if parts and parts[0].lower() in _NON_REPO_GITHUB_PATHS:
            continue
        if len(parts) >= 2:
            repo = parts[1][:-4] if parts[1].endswith(".git") else parts[1]
            return f"https://github.com/{parts[0]}/{repo}"
    return None


def _fetch_pypi_project(package_name: str, *, timeout_seconds: int) -> dict | None:
    """Ask PyPI for a package's details and full version list; return None if PyPI has no such package.

    Raises:
        ReleaseNotesFetcherError: If PyPI cannot be reached or answers with an error other than 404.
    """
    url = f"https://pypi.org/pypi/{quote(_normalize_name(package_name))}/json"
    try:
        payload = _get_json(url, timeout_seconds=timeout_seconds)
    except _DOWNLOAD_ERRORS as exc:
        if _http_status(exc) == 404:
            return None
        raise ReleaseNotesFetcherError(
            f"Failed to fetch package metadata for {package_name}: {_describe(exc)}"
        ) from exc
    return payload if isinstance(payload, dict) else {}


def _pypi_fallback_notes(info: dict) -> dict:
    """Pick PyPI's own text when no versioned notes were found anywhere.

    Uses the package description (cut to 4,000 characters) if there is one,
    else the one-line summary, else gives status "no_notes_available" with
    empty text.
    """
    description = info.get("description")
    if isinstance(description, str) and description.strip():
        return {"status": "ok", "source": "pypi_description", "notes_text": description.strip()[:4000]}

    summary = info.get("summary")
    if isinstance(summary, str) and summary.strip():
        return {"status": "ok", "source": "pypi_summary", "notes_text": summary.strip()}

    return {"status": "no_notes_available", "source": "none", "notes_text": ""}


# --- Main entry point ------------------------------------------------------


_SIGNAL_WORDS = re.compile(
    r"breaking|removed|deprecat|incompatible|no longer|drop(?:ped|s)? support|migrat",
    re.IGNORECASE,
)


def _section_priority(version: Version, text: str) -> tuple[int, int]:
    """Rank a version's notes for keeping when the joined text would be too long.

    Notes that mention breaking changes, removals or deprecations come first
    (more mentions rank higher), then major and minor releases (x.0, x.y.0)
    before patch releases, whose notes are mostly bug fixes.
    """
    signal = len(_SIGNAL_WORDS.findall(text))
    release = version.release + (0, 0)
    is_feature_release = 1 if release[2] == 0 else 0
    return signal, is_feature_release


def _assemble(
    collected: _Collected, char_limit: int
) -> tuple[str, list[Version], dict[str, str]]:
    """Join the notes in version order, each under a "## <version>" heading, within the size limits.

    Each version's text is cut to 6,000 characters. When all of them do not
    fit in char_limit, versions are chosen by _section_priority (notes that
    mention breaking changes or deprecations first, then x.y.0 releases),
    and the ones left out are returned as truncated so the caller can say so.
    The chosen notes are still put in version order.

    Returns:
        The joined text, the versions left out, and the source of each version included.
    """
    chunks: dict[Version, str] = {}
    for version, (_, text) in collected.notes.items():
        if len(text) > _PER_VERSION_CHAR_LIMIT:
            text = text[:_PER_VERSION_CHAR_LIMIT].rstrip() + "\n[... notes for this version cut short]"
        chunks[version] = f"## {version}\n{text}"

    ranked = sorted(
        chunks,
        key=lambda v: (*_section_priority(v, chunks[v]), v),
        reverse=True,
    )
    chosen: set[Version] = set()
    total = 0
    for version in ranked:
        size = len(chunks[version]) + 2
        if chosen and total + size > char_limit:
            continue
        chosen.add(version)
        total += size

    ordered = sorted(chosen)
    truncated = sorted(set(chunks) - chosen)
    sources = {str(v): collected.notes[v][0] for v in ordered}
    return "\n\n".join(chunks[v] for v in ordered), truncated, sources


def fetch_release_notes_for_range(
    package_name: str,
    from_version: str | None,
    to_version: str | None = None,
    *,
    timeout_seconds: int = 8,
    max_release_pages: int = _DEFAULT_MAX_RELEASE_PAGES,
    char_limit: int = _DEFAULT_CHAR_LIMIT,
) -> dict[str, Any]:
    """Collect release notes for every version between a current and a target version.

    Steps:
    1. Ask PyPI for the package's details and every version it has published.
    2. Work out the range: final releases newer than the current version, up
       to and including the target, plus the pre-releases leading up to them.
    3. Find notes for each version: GitHub releases (all pages, up to
       max_release_pages pages of 100), then changelog files (linked from
       PyPI or in the repo), then a plain-text changelog link on another
       site, then version sections in the PyPI description. Each source only
       fills versions that are still missing.
    4. Join the notes in version order and say which versions had none.

    Args:
        package_name: The PyPI package name.
        from_version: The version in use, or a version rule from a dependency
            file (">=1.10,<2"); its lower bound is used. None (or a rule with
            no lower bound) means unknown, and only the target version's
            notes are collected.
        to_version: The version to upgrade to; None means the latest on PyPI.
        timeout_seconds: How long to wait on each request try.
        max_release_pages: How many pages of 100 GitHub releases to read at most.
        char_limit: Roughly how long the joined notes may get.

    Returns:
        A dict with:
        - package, version_spec (from_version as given), from_version (the
          resolved lower bound), to_version, latest_version, upstream_repo_url
        - status: "ok", "up_to_date", "not_found" or "no_notes_available"
        - source: where the notes came from ("github_release_span",
          "changelog_file", "pypi_changelog_link", "pypi_description_sections",
          "mixed" when more than one, or "pypi_description" / "pypi_summary"
          when no version had notes and PyPI's general text is used instead)
        - notes_text: the joined notes, one "## <version>" section each
        - versions_in_range: the final releases the upgrade crosses
        - versions_with_notes / versions_without_notes: which of those have notes
        - versions_truncated: versions left out to stay under char_limit
        - sources_by_version: where each included version's notes came from
        - changelog_files: names of the changelog files that were read
        - fetch_errors: short descriptions of sources that could not be read

    Raises:
        ReleaseNotesFetcherError: If PyPI cannot be reached. Failures of the
            other sources are listed in fetch_errors instead.
    """
    from_resolved = resolve_pin_lower_bound(from_version)
    result: dict[str, Any] = {
        "package": package_name,
        "version_spec": from_version,
        "from_version": from_resolved,
        "to_version": to_version,
        "latest_version": None,
        "upstream_repo_url": None,
        "notes_text": "",
        "versions_in_range": [],
        "versions_with_notes": [],
        "versions_without_notes": [],
        "versions_truncated": [],
        "sources_by_version": {},
        "changelog_files": [],
        "fetch_errors": [],
    }

    payload = _fetch_pypi_project(package_name, timeout_seconds=timeout_seconds)
    if payload is None:
        return {**result, "status": "not_found", "source": "none"}

    info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
    latest_version = info.get("version") if isinstance(info.get("version"), str) else None
    repo_url = _extract_github_repo_url(info.get("project_urls"), info.get("home_page"))
    target_text = to_version or latest_version
    result.update(latest_version=latest_version, upstream_repo_url=repo_url, to_version=target_text)

    try:
        target = Version(str(target_text).lstrip("vV")) if target_text else None
    except InvalidVersion:
        target = None
    low = Version(from_resolved) if from_resolved else None
    if target is None:
        return {**result, **_pypi_fallback_notes(info)}
    if low is not None and low >= target:
        return {**result, "status": "up_to_date", "source": "none"}

    finals, previews = _range_versions(_published_versions(payload.get("releases")), low, target)
    collected = _Collected(wanted=finals + previews)

    pypi_links = _changelog_links_from_pypi(info.get("project_urls"))
    github_links = [u for u in pypi_links if u.startswith("https://raw.githubusercontent.com/")]
    if repo_url:
        _collect_from_github_releases(
            repo_url,
            package_name,
            collected,
            timeout_seconds=timeout_seconds,
            max_pages=max_release_pages,
        )
        _collect_from_changelog_files(
            repo_url,
            package_name,
            collected,
            timeout_seconds=timeout_seconds,
            extra_urls=github_links,
        )
    for url in pypi_links:
        if not collected.missing() or (repo_url and url in github_links):
            continue
        try:
            text = _download_text(url, timeout_seconds=timeout_seconds)
        except _DOWNLOAD_ERRORS as exc:
            collected.errors.append(f"pypi changelog link: {_describe(exc)}")
            continue
        for version, body in split_changelog_by_version(text or "", package_name).items():
            collected.add(version, "pypi_changelog_link", body)
    description = info.get("description")
    if collected.missing() and isinstance(description, str):
        for version, body in split_changelog_by_version(description, package_name).items():
            collected.add(version, "pypi_description", body)

    notes_text, truncated, sources = _assemble(collected, char_limit)
    result.update(
        versions_in_range=[str(v) for v in finals],
        versions_with_notes=[str(v) for v in finals if v in collected.notes],
        versions_without_notes=[str(v) for v in finals if v not in collected.notes],
        versions_truncated=[str(v) for v in truncated],
        sources_by_version=sources,
        changelog_files=collected.changelog_files,
        fetch_errors=collected.errors,
    )
    if notes_text.strip():
        summaries = {_SOURCE_SUMMARY[s] for s in sources.values()}
        return {
            **result,
            "status": "ok",
            "source": summaries.pop() if len(summaries) == 1 else "mixed",
            "notes_text": notes_text,
        }
    return {**result, **_pypi_fallback_notes(info)}


# --- Older entry points ----------------------------------------------------


def fetch_dependency_release_notes(
    package_name: str,
    version: str | None = None,
    timeout_seconds: int = 8,
) -> dict:
    """Get the release notes for upgrading one package from its current version to the latest.

    A thin wrapper over fetch_release_notes_for_range with no target version,
    kept for the tool registry and MCP server.

    Args:
        package_name: The PyPI package name.
        version: The version text from the dependency file, or None if unpinned.
        timeout_seconds: How long to wait on each request try.

    Returns:
        The same dict as fetch_release_notes_for_range.

    Raises:
        ReleaseNotesFetcherError: If PyPI cannot be reached.
    """
    return fetch_release_notes_for_range(package_name, version, None, timeout_seconds=timeout_seconds)


def fetch_release_notes(repo_url: str, timeout_seconds: int = 8) -> str | None:
    """Download the notes text of a GitHub repository's latest release.

    Args:
        repo_url: The GitHub repository link.
        timeout_seconds: How long to wait for GitHub on each try.

    Returns:
        The release notes text, or None if the repo has no releases (GitHub
        answers 404) or the latest one has no text.

    Raises:
        ReleaseNotesFetcherError: If GitHub cannot be reached or answers with
            an error other than 404.
    """
    ref = parse_repo_url(repo_url)
    url = f"https://api.github.com/repos/{ref.owner}/{ref.repo}/releases/latest"
    try:
        payload = _get_json(url, timeout_seconds=timeout_seconds)
    except _DOWNLOAD_ERRORS as exc:
        if _http_status(exc) == 404:
            return None
        raise ReleaseNotesFetcherError(f"Failed to fetch release notes: {_describe(exc)}") from exc

    body = payload.get("body") if isinstance(payload, dict) else None
    if isinstance(body, str) and body.strip():
        return body
    return None


def fetch_release_notes_span(
    repo_url: str,
    from_version: str,
    to_version: str,
    timeout_seconds: int = 8,
) -> str:
    """Join the GitHub release notes of every release newer than from_version, up to and including to_version.

    Reads every page of releases (up to 1,000 releases), orders the notes by
    version, and puts each under a "## <version>" heading, cut to 12,000
    characters in total. Used when only the repo is known; prefer
    fetch_release_notes_for_range, which also reads changelog files and
    reports which versions had no notes.

    Returns:
        The joined notes, or "" when no release in range has notes, the
        repo has no releases (404), or either version cannot be read.

    Raises:
        ReleaseNotesFetcherError: If GitHub cannot be reached or answers with
            an error other than 404 before any notes were read.
    """
    try:
        low = Version(from_version)
        high = Version(to_version)
    except InvalidVersion:
        return ""

    collected = _SpanCollected(low=low, high=high)
    _collect_from_github_releases(
        repo_url,
        None,
        collected,
        timeout_seconds=timeout_seconds,
        max_pages=_DEFAULT_MAX_RELEASE_PAGES,
    )
    if collected.errors and not collected.notes:
        if any(error.endswith("HTTP 404") for error in collected.errors):
            return ""
        raise ReleaseNotesFetcherError(f"Failed to fetch release list: {collected.errors[0]}")
    text, _, _ = _assemble(collected, _SPAN_CHAR_LIMIT)
    return text[:_SPAN_CHAR_LIMIT]
