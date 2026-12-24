"""Read-only helpers the MCP tools use to look at a project folder on disk.

They find the project folder and its declared dependencies, list its Python
files, and find where a package is imported. Nothing here writes to the
project, installs packages or runs project code; it only lists and reads files.
Main entry points: resolve_project_path, load_dependencies, find_import_sites,
find_usage_sites.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
from typing import Iterator

from versionpilot.core.dependency_parser import MANIFEST_FILENAMES
from versionpilot.core.local_project import (
    NoDependencyFilesError,
    ProjectPathError,
    _is_skipped_dir,
    read_local_dependencies,
    resolve_project_path as _resolve_local_path,
)
from versionpilot.core.models import DependencySpec

__all__ = [
    "NoDependencyFilesError",
    "ProjectPathError",
    "WalkStats",
    "clip_line",
    "file_inside_project",
    "list_python_files",
    "find_import_sites",
    "find_usage_sites",
    "read_context",
    "import_names_for",
    "iter_python_files",
    "load_dependencies",
    "package_matcher",
    "relative_path",
    "require_dependency_file",
    "resolve_project_path",
]

MAX_PYTHON_FILES = 5000
MAX_WALK_DIRS = 20000
MAX_FILE_BYTES = 1_000_000
MAX_LINE_CHARS = 300
DEFAULT_CONTEXT_LINES = 2

# Distribution names whose import name differs from the PyPI name.
_IMPORT_NAME_OVERRIDES = {
    "attrs": ["attr", "attrs"],
    "beautifulsoup4": ["bs4"],
    "opencv-python": ["cv2"],
    "opencv-python-headless": ["cv2"],
    "pillow": ["PIL"],
    "protobuf": ["google.protobuf"],
    "pyjwt": ["jwt"],
    "pymupdf": ["fitz"],
    "python-dateutil": ["dateutil"],
    "python-dotenv": ["dotenv"],
    "pyyaml": ["yaml"],
    "scikit-learn": ["sklearn"],
    "scikit-image": ["skimage"],
}


def resolve_project_path(project_path: str) -> Path:
    """Return the absolute project folder, or raise ProjectPathError.

    Unlike the CLI, an empty path is an error here: an MCP server's working
    folder is rarely the user's project. Any other path goes to the
    local-scan resolver in versionpilot/core/local_project.py, which expands "~",
    makes the path absolute and checks that the folder exists.

    The calling agent picks project_path, and every file check is relative to
    it, so a folder that holds far more than one project is refused: the
    filesystem root ("/" or a drive), the home folder, and any folder that
    contains the home folder (such as /home or /Users).

    Raises:
        ProjectPathError: If the path is empty, does not exist, is not a
            folder, or is too broad to be one project.
    """
    if not project_path or not str(project_path).strip():
        raise ProjectPathError("project_path is empty; pass the project's root folder")
    root = _resolve_local_path(project_path)
    if root == Path(root.anchor):
        raise ProjectPathError(f"{root} is the filesystem root, not a project folder")
    try:
        home = Path.home().resolve()
    except (RuntimeError, OSError):
        home = None
    if home is not None and (root == home or home.is_relative_to(root)):
        raise ProjectPathError(
            f"{root} is the home folder or contains it, not a project folder"
        )
    return root


def require_dependency_file(root: Path) -> None:
    """Raise NoDependencyFilesError unless ``root`` is a Python project folder.

    A project folder has a requirements.txt or pyproject.toml at its top, or
    in a subfolder found by the local-folder scan. Used by suggest_fix, which
    otherwise never reads the dependency files, so that a broad folder such
    as /tmp is not accepted as a project.
    """
    if any((root / name).is_file() and not (root / name).is_symlink() for name in MANIFEST_FILENAMES):
        return
    from versionpilot.core.local_project import find_dependency_files

    if not find_dependency_files(root):
        raise NoDependencyFilesError(
            f"No requirements.txt or pyproject.toml found in {root}, so it does not look "
            "like a Python project folder"
        )


def load_dependencies(project_path: str) -> list[DependencySpec]:
    """Read a local project's declared dependencies from its requirements.txt and pyproject.toml files.

    Uses the same reader as the local-folder scan (read_local_dependencies),
    which searches the folder and its subfolders and merges what it finds.

    Returns:
        A list of DependencySpec, each a package name plus its version text
        (None when the package is not pinned).

    Raises:
        ProjectPathError: If the folder is missing.
        NoDependencyFilesError: If no dependency file is found.
        DependencyParserError: If a dependency file cannot be read.
    """
    return list(read_local_dependencies(resolve_project_path(project_path)).dependencies)


class WalkStats:
    """What a folder walk had to leave out, so a tool can tell the caller its answer is partial.

    Attributes:
        truncated: True when the walk stopped early.
        reason: Why it stopped (the file or folder limit), or "".
        skipped_large: How many files were skipped for being bigger than
            MAX_FILE_BYTES.
    """

    def __init__(self) -> None:
        self.truncated = False
        self.reason = ""
        self.skipped_large = 0

    def warnings(self) -> list[str]:
        """Describe what was left out, as short sentences for a tool's warnings list."""
        notes = []
        if self.truncated:
            notes.append(f"The project walk stopped early ({self.reason}), so results may be partial.")
        if self.skipped_large:
            notes.append(
                f"Skipped {self.skipped_large} Python file(s) over {MAX_FILE_BYTES // 1_000_000} MB."
            )
        return notes


def iter_python_files(
    root: Path,
    limit: int = MAX_PYTHON_FILES,
    stats: WalkStats | None = None,
    max_dirs: int = MAX_WALK_DIRS,
) -> Iterator[Path]:
    """Yield the project's .py files one at a time, skipping virtualenvs, caches and build folders.

    Folders are walked in sorted order so results are stable, symbolic links
    to folders are not followed, and the skip rules are the local-folder
    scan's own (_is_skipped_dir: hidden folders, virtual environments,
    node_modules, build, dist and similar). Symbolic links to files are
    skipped too, so a link cannot pull in a file from outside the project.
    Used by find_import_sites and the check_upgrade tool.

    Args:
        root: The project folder to search.
        limit: Stop after this many files (5000 by default), so a huge
            folder cannot stall the server.
        stats: Optional WalkStats that records when the walk stops early.
        max_dirs: Stop after visiting this many folders (20000 by default),
            so a tree with few Python files but many folders cannot stall it.
    """
    count = 0
    dirs = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirs += 1
        if dirs > max_dirs:
            if stats is not None:
                stats.truncated, stats.reason = True, f"more than {max_dirs} folders"
            return
        current = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if not _is_skipped_dir(current / d))
        for filename in sorted(filenames):
            if not filename.endswith(".py"):
                continue
            path = current / filename
            if path.is_symlink():
                continue
            yield path
            count += 1
            if count >= limit:
                if stats is not None:
                    stats.truncated, stats.reason = True, f"more than {limit} Python files"
                return


def list_python_files(root: Path, stats: WalkStats | None = None) -> list[Path]:
    """Walk the project once and return its .py files (see iter_python_files), so callers can reuse the list."""
    return list(iter_python_files(root, stats=stats))


def clip_line(text: str, limit: int = MAX_LINE_CHARS) -> str:
    """Cut one line of text to ``limit`` characters, marking the cut with "...[cut]"."""
    text = str(text)
    return text if len(text) <= limit else text[:limit] + "...[cut]"


def _read_source(path: Path, stats: WalkStats | None = None) -> str | None:
    """Read a Python file as UTF-8 text, or None when it is too big or cannot be read."""
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            if stats is not None:
                stats.skipped_large += 1
            return None
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def _parse(source: str) -> ast.AST | None:
    """Parse Python source into an AST, or None when it is not valid or too deeply nested."""
    try:
        return ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None


def import_names_for(package: str) -> list[str]:
    """Guess the module names a PyPI distribution is imported as.

    The name you install (the distribution name, such as "scikit-learn")
    often differs from the name you import ("sklearn"). Known cases come
    from _IMPORT_NAME_OVERRIDES. Otherwise the name is lowercased and "-",
    "_" and "." all become "_". A name that contains "." also keeps its
    original spelling as a second guess.

    Returns:
        One or more module names to look for in import statements.
    """
    key = package.strip().lower().replace("_", "-")
    if key in _IMPORT_NAME_OVERRIDES:
        return list(_IMPORT_NAME_OVERRIDES[key])
    names = [key.replace("-", "_").replace(".", "_")]
    if "." in package:
        names.append(package.strip())
    return names


def find_import_sites(
    root: Path, package: str, files: list[Path] | None = None, stats: WalkStats | None = None
) -> list[dict]:
    """Return every import of ``package`` in the project as {file, line, module}.

    Parses each Python file from iter_python_files into an AST (abstract
    syntax tree, Python's own structured view of the code) and checks every
    ``import x`` and ``from x import y`` statement. A module counts when it is
    one of the package's import names (from import_names_for) or a submodule
    of one, ignoring case. Relative imports (``from . import x``) and files
    that cannot be read or parsed, or are over MAX_FILE_BYTES, are skipped.
    Used by the scan_project and check_upgrade tools; pass ``files`` (from
    list_python_files) to reuse one walk across calls.

    Returns:
        A list of dicts with "file" (path relative to the project), "line"
        and "module" (the imported module name as written in the code).
    """
    modules = import_names_for(package)
    lowered = {m.lower() for m in modules}

    def _matches(name: str) -> bool:
        """Return True when an imported module is one of the package's import names or a submodule of one."""
        candidate = name.lower()
        return any(candidate == m or candidate.startswith(m + ".") for m in lowered)

    sites: list[dict] = []
    for file_path in files if files is not None else iter_python_files(root, stats=stats):
        source = _read_source(file_path, stats)
        tree = _parse(source) if source is not None else None
        if tree is None:
            continue
        rel = relative_path(root, file_path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if _matches(alias.name):
                        sites.append({"file": rel, "line": node.lineno, "module": alias.name})
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                if _matches(node.module):
                    sites.append({"file": rel, "line": node.lineno, "module": node.module})
    return sites


def package_matcher(package: str):
    """Return a function that says whether a dotted module name belongs to ``package``.

    A name belongs when it is one of the package's import names (from
    import_names_for) or a submodule of one, ignoring case.
    """
    lowered = {m.lower() for m in import_names_for(package)}

    def _matches(name: str) -> bool:
        """Return True for one of the package's import names or a submodule of one."""
        candidate = name.lower()
        return any(candidate == m or candidate.startswith(m + ".") for m in lowered)

    return _matches


def _local_bindings(tree: ast.AST, matches) -> dict[str, str]:
    """Map each local name that an import of the package creates to the full dotted name it stands for.

    ``import pkg.sub`` binds "pkg" to "pkg", ``import pkg.sub as s`` binds "s"
    to "pkg.sub", and ``from pkg.sub import f as g`` binds "g" to
    "pkg.sub.f". Star imports and relative imports bind nothing.
    """
    bindings: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if not matches(alias.name):
                    continue
                if alias.asname:
                    bindings[alias.asname] = alias.name
                else:
                    root = alias.name.split(".", 1)[0]
                    bindings[root] = root
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            if not matches(node.module):
                continue
            for alias in node.names:
                if alias.name == "*":
                    continue
                bindings[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return bindings


def _dotted_chain(node: ast.AST) -> tuple[str, list[str]] | None:
    """Split an attribute chain like ``a.b.c`` into its first name and the attributes after it.

    Returns None when the chain does not start with a plain name (for example
    ``f().x``).
    """
    parts: list[str] = []
    current = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if not isinstance(current, ast.Name):
        return None
    return current.id, list(reversed(parts))


def _symbols_by_line(tree: ast.AST, matches) -> dict[int, set[str]]:
    """Collect, per line, the package's full dotted names that the code imports or uses there.

    Import statements report what they import. Other code reports the
    longest attribute chain that starts with a bound name, written with the
    real module name, so ``np.linalg.norm(x)`` after ``import numpy as np``
    gives "numpy.linalg.norm". A bare bound name, such as ``parse_date`` after
    ``from pkg.helpers import parse_date``, gives "pkg.helpers.parse_date".
    """
    bindings = _local_bindings(tree, matches)
    found: dict[int, set[str]] = {}

    def _add(line: int, symbol: str) -> None:
        """Record one symbol on one line."""
        found.setdefault(line, set()).add(symbol)

    inner_values: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            inner_values.add(id(node.value))

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if matches(alias.name):
                    _add(node.lineno, alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            if matches(node.module):
                for alias in node.names:
                    name = node.module if alias.name == "*" else f"{node.module}.{alias.name}"
                    _add(node.lineno, name)
        elif isinstance(node, ast.Attribute) and id(node) not in inner_values:
            chain = _dotted_chain(node)
            if chain and chain[0] in bindings:
                _add(node.lineno, ".".join([bindings[chain[0]], *chain[1]]))
        elif isinstance(node, ast.Name) and id(node) not in inner_values:
            if isinstance(node.ctx, ast.Load) and node.id in bindings:
                _add(node.lineno, bindings[node.id])
    return found


def _numbered_context(lines: list[str], line: int, context_lines: int) -> str:
    """Return the lines around ``line`` (1-based), each prefixed with its number, as one text block.

    Each line is cut to MAX_LINE_CHARS (clip_line), so one huge line cannot
    blow up a tool result.
    """
    start = max(1, line - context_lines)
    end = min(len(lines), line + context_lines)
    width = len(str(end))
    return "\n".join(f"{n:>{width}} | {clip_line(lines[n - 1])}" for n in range(start, end + 1))


def find_usage_sites(
    root: Path,
    package: str,
    context_lines: int = DEFAULT_CONTEXT_LINES,
    files: list[Path] | None = None,
    stats: WalkStats | None = None,
) -> list[dict]:
    """Return every line where the project imports or uses ``package``, with the code around it.

    Works like find_import_sites but goes past the import lines: it also finds
    the lines that call or reach into the package through the names those
    imports create (see _symbols_by_line). This is the evidence a calling AI
    needs to judge which lines an upgrade would break. Files that cannot be
    read or parsed, or are over MAX_FILE_BYTES, are skipped, and each code
    and context line is cut to MAX_LINE_CHARS.

    Args:
        root: The project folder.
        package: The PyPI distribution name.
        context_lines: How many lines to show above and below each site.
        files: The project's .py files from list_python_files, to reuse one
            walk; walked here when None.
        stats: Optional WalkStats that records what the walk left out.

    Returns:
        A list of dicts, in file and line order, with "file" (relative to the
        project), "line", "code" (the line itself), "symbols" (the package's
        dotted names used on that line, sorted) and "context" (the
        surrounding lines, numbered).
    """
    matches = package_matcher(package)
    sites: list[dict] = []
    for file_path in files if files is not None else iter_python_files(root, stats=stats):
        source = _read_source(file_path, stats)
        tree = _parse(source) if source is not None else None
        if tree is None:
            continue
        try:
            by_line = _symbols_by_line(tree, matches)
        except RecursionError:
            continue
        if not by_line:
            continue
        lines = source.splitlines()
        rel = relative_path(root, file_path)
        for line in sorted(by_line):
            if line < 1 or line > len(lines):
                continue
            sites.append(
                {
                    "file": rel,
                    "line": line,
                    "code": clip_line(lines[line - 1].strip()),
                    "symbols": sorted(by_line[line]),
                    "context": _numbered_context(lines, line, context_lines),
                }
            )
    return sites


def read_context(path: Path, line: int, context_lines: int = DEFAULT_CONTEXT_LINES) -> str:
    """Return the numbered lines around ``line`` in a file, or "" when the file cannot be read.

    Used by suggest_fix to show the calling AI the code around one breakage.
    Files over MAX_FILE_BYTES give "".
    """
    source = _read_source(path)
    if source is None:
        return ""
    lines = source.splitlines()
    if line < 1 or line > len(lines):
        return ""
    return _numbered_context(lines, line, context_lines)


def relative_path(root: Path, file_path: Path | str) -> str:
    """Show ``file_path`` relative to the project root when it is inside it.

    Returns a forward-slash path such as "src/app.py". A file outside the
    root comes back as given, also with forward slashes.
    """
    path = Path(file_path)
    try:
        return path.resolve().relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def file_inside_project(
    root: Path, file_path: str, suffixes: tuple[str, ...] | None = (".py",)
) -> Path:
    """Resolve ``file_path`` (relative or absolute) and require it inside ``root``.

    A safety check for the suggest_fix tool: an agent can pass any path, so
    this stops it reading files outside the project folder, for example
    through "../" or a symbolic link that points elsewhere. A relative path is
    taken from the project root, and "~" is expanded. Only Python source
    files are accepted by default, so the tool cannot be used to read keys,
    .env files or other secrets that sit inside a project.

    Args:
        root: The project folder (from resolve_project_path).
        file_path: The path the agent passed.
        suffixes: File endings to accept, checked on the resolved file;
            None accepts any file.

    Returns:
        The absolute path of an existing file inside the project.

    Raises:
        ProjectPathError: If the path leads outside the project folder, is
            not an accepted file type, or the file does not exist.
    """
    candidate = Path(os.path.expanduser(file_path))
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ProjectPathError(f"{file_path} is outside the project folder") from exc
    if not resolved.is_file():
        raise ProjectPathError(f"File not found: {file_path}")
    if suffixes is not None and resolved.suffix not in suffixes:
        raise ProjectPathError(
            f"{file_path} is not a Python source file; suggest_fix only reads .py files"
        )
    return resolved
