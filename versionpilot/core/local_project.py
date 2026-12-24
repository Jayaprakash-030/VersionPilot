"""Read dependency files from a project folder on the local machine.

This is the local-folder counterpart of dependency_parser.fetch_dependencies:
instead of downloading files from GitHub, it walks a folder on disk, finds
requirements.txt and pyproject.toml files and merges their dependencies.
Used by versionpilot/local_scan.py and the MCP server. Everything here only reads
files; nothing in a scanned project is created, changed or deleted.
Main entry points: read_local_dependencies, find_dependency_files and
resolve_project_path.
"""

from __future__ import annotations

import os
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from .dependency_parser import (
    MANIFEST_FILENAMES,
    MAX_MANIFEST_FILES,
    DependencyParserError,
    _merge_dependency_specs,
    decode_manifest_bytes,
    parse_pyproject_specs,
    parse_requirements_specs,
)
from .models import DependencySpec


class ProjectPathError(DependencyParserError):
    """Raised when the project path does not exist or is not a folder.

    A kind of DependencyParserError, so code that catches parser errors also
    catches this.
    """


class NoDependencyFilesError(DependencyParserError):
    """Raised when a project folder has no requirements.txt or pyproject.toml anywhere inside it.

    A kind of DependencyParserError.
    """


# Folders that hold installed packages, build output or tool caches, not the
# project's own dependency declarations.
SKIPPED_DIR_NAMES = frozenset(
    {
        "node_modules",
        "site-packages",
        "__pycache__",
        "build",
        "dist",
        "venv",
        "env",
    }
)

# Budgets for the folder search, so a huge tree (a home folder, a monorepo
# with vendored code) cannot stall a scan or an MCP call. The search stops at
# whichever comes first and says so in the result.
MAX_WALK_DIRS = 10_000
MAX_WALK_SECONDS = 5.0
# A dependency file bigger than this is skipped with a note.
MAX_DEPENDENCY_FILE_BYTES = 5_000_000


@dataclass(frozen=True)
class _SearchResult:
    """Dependency files found by _search_dependency_files, plus notes about files skipped or a search cut short."""

    files: list[Path]
    notes: list[str]


@dataclass(frozen=True)
class LocalDependencies:
    """Everything read from one local project folder.

    Attributes:
        project_path: The absolute path of the folder that was scanned.
        dependency_files: Paths (relative to the folder, with "/") of the
            files that were read successfully.
        dependencies: The merged, de-duplicated dependency list; when two
            files name the same package, the first file read wins.
        errors: One message for each file that was found but could not be
            read or parsed, or was skipped (a link to a file outside the
            folder, or too large), plus a note when the folder search
            stopped early at its size or time budget.
    """

    project_path: str
    dependency_files: list[str]
    dependencies: list[DependencySpec]
    errors: list[str] = field(default_factory=list)


def _is_skipped_dir(path: Path) -> bool:
    """Return True for folders the search should not enter.

    These are hidden folders (name starts with "."), names in
    SKIPPED_DIR_NAMES, "*.egg-info" packaging folders, and any folder that
    holds a pyvenv.cfg file (a Python virtual environment, an isolated
    install of packages, whatever its name).
    """
    name = path.name
    if name.startswith("."):
        return True
    if name in SKIPPED_DIR_NAMES or name.endswith(".egg-info"):
        return True
    # A virtual environment with any folder name carries a pyvenv.cfg file.
    return (path / "pyvenv.cfg").is_file()


def resolve_project_path(project_path: str | os.PathLike[str] = ".") -> Path:
    """Turn a user-given project path into an absolute folder path and check it exists.

    An empty or blank path means the current folder, and "~" is expanded to
    the home folder.

    Raises:
        ProjectPathError: If the path does not exist or is not a folder.
    """
    raw = str(project_path) if str(project_path).strip() else "."
    path = Path(raw).expanduser().resolve()
    if not path.exists():
        raise ProjectPathError(f"Project path does not exist: {path}")
    if not path.is_dir():
        raise ProjectPathError(f"Project path is not a folder: {path}")
    return path


def _inside(path: Path, root: Path) -> bool:
    """Return True when path is root or inside it."""
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _search_dependency_files(root: Path) -> _SearchResult:
    """Search a folder level by level for dependency files, within the walk budgets.

    Folders are visited breadth-first (the top folder, then its subfolders,
    and so on), so when MAX_WALK_DIRS or MAX_WALK_SECONDS cuts the search
    short, the shallow files that matter most are already found. Once a whole
    level is done and MAX_MANIFEST_FILES files are in hand, deeper levels
    could never make the list, so the search stops there without a note.
    A dependency file that is a symbolic link (a shortcut to another file)
    pointing outside the root is skipped with a note, so a cloned project
    cannot make the scan read, say, a secrets file elsewhere on the machine.
    """
    found: list[Path] = []
    notes: list[str] = []
    deadline = time.monotonic() + MAX_WALK_SECONDS
    visited = 0
    level: list[Path] = [root]
    while level:
        next_level: list[Path] = []
        for folder in level:
            if visited >= MAX_WALK_DIRS or time.monotonic() > deadline:
                limit = (
                    f"{MAX_WALK_DIRS} folders"
                    if visited >= MAX_WALK_DIRS
                    else f"{MAX_WALK_SECONDS:g} seconds"
                )
                notes.append(
                    f"Folder search stopped after {limit}; dependency files deeper "
                    "in the project may have been missed."
                )
                return _SearchResult(found, notes)
            visited += 1
            try:
                with os.scandir(folder) as entries:
                    children = sorted(entries, key=lambda entry: entry.name)
            except OSError:
                continue
            for entry in children:
                path = Path(entry.path)
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if not _is_skipped_dir(path):
                            next_level.append(path)
                        continue
                    if entry.name not in MANIFEST_FILENAMES:
                        continue
                    if entry.is_symlink():
                        target = path.resolve()
                        if not _inside(target, root):
                            relative = path.relative_to(root).as_posix()
                            notes.append(
                                f"{relative} skipped: it links to a file outside the project folder"
                            )
                            continue
                    if path.is_file():
                        found.append(path)
                except OSError:
                    continue
        if len(found) >= MAX_MANIFEST_FILES:
            break
        level = next_level
    return _SearchResult(found, notes)


def find_dependency_files(project_path: str | os.PathLike[str] = ".") -> list[Path]:
    """Find requirements.txt and pyproject.toml files in a project folder and its subfolders.

    Results are ordered by depth (files in the top folder first), then by
    path. Hidden folders, virtual environments, caches and build output are
    skipped, symlinked folders are not followed, dependency files that link
    outside the folder are skipped, and at most MAX_MANIFEST_FILES (20) are
    returned, so the deepest files are dropped first when there are too many.
    The search stops at MAX_WALK_DIRS folders or MAX_WALK_SECONDS; use
    read_local_dependencies to see notes about skipped files or a cut-short
    search.

    Args:
        project_path: The folder to search; defaults to the current folder.

    Returns:
        Absolute paths of the dependency files found.

    Raises:
        ProjectPathError: If the folder does not exist.
    """
    root = resolve_project_path(project_path)
    return _sorted_files(root, _search_dependency_files(root).files)


def _sorted_files(root: Path, files: list[Path]) -> list[Path]:
    """Order files by depth, then path, and keep the first MAX_MANIFEST_FILES."""
    ordered = sorted(files, key=lambda p: (len(p.relative_to(root).parts), str(p.relative_to(root))))
    return ordered[:MAX_MANIFEST_FILES]


def _parse_dependency_file(path: Path) -> list[DependencySpec]:
    """Read one dependency file and parse it with the parser that matches its name.

    An empty pyproject.toml gives an empty list; any other file name also
    gives an empty list.

    The file may be UTF-8 (with or without a byte-order mark) or UTF-16; see
    dependency_parser.decode_manifest_bytes.

    Raises:
        DependencyParserError: If a pyproject.toml is not valid TOML or the
            file is not readable text.
        OSError: If the file cannot be opened.
    """
    if path.stat().st_size > MAX_DEPENDENCY_FILE_BYTES:
        raise DependencyParserError(
            f"file is over the {MAX_DEPENDENCY_FILE_BYTES:,} byte limit, skipped"
        )
    text = decode_manifest_bytes(path.read_bytes(), path.name)
    if path.name == "requirements.txt":
        return parse_requirements_specs(text)
    if path.name == "pyproject.toml":
        return parse_pyproject_specs(text) if text.strip() else []
    return []


def read_local_dependencies(project_path: str | os.PathLike[str] = ".") -> LocalDependencies:
    """Read and merge dependencies from every dependency file in a project folder.

    This is the main entry point of this file. It finds the files with
    find_dependency_files, parses each one, and merges the results with
    dependency_parser._merge_dependency_specs. A file that fails is recorded
    in ``errors`` and the rest still count.

    Args:
        project_path: The folder to scan; defaults to the current folder.

    Returns:
        A LocalDependencies record.

    Raises:
        ProjectPathError: If the path is missing or not a folder.
        NoDependencyFilesError: If no requirements.txt or pyproject.toml is found.
        DependencyParserError: If files were found but none of them could be read.
    """
    root = resolve_project_path(project_path)
    search = _search_dependency_files(root)
    files = _sorted_files(root, search.files)
    if not files:
        extra = (" " + " ".join(search.notes)) if search.notes else ""
        raise NoDependencyFilesError(
            f"No dependency file found in {root}. VersionPilot looks for "
            "requirements.txt or pyproject.toml in this folder and its subfolders "
            "(skipping hidden folders, virtual environments and build output)." + extra
        )

    groups: list[list[DependencySpec]] = []
    read_files: list[str] = []
    errors: list[str] = list(search.notes)
    for path in files:
        relative = path.relative_to(root).as_posix()
        try:
            groups.append(_parse_dependency_file(path))
            read_files.append(relative)
        except DependencyParserError as exc:
            errors.append(f"{relative} parse failed: {exc}")
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"{relative} read failed: {exc}")
        except (ValueError, TypeError, AttributeError, RecursionError) as exc:
            errors.append(f"{relative} parse failed: {type(exc).__name__}: {exc}")

    if not read_files:
        raise DependencyParserError("; ".join(errors))

    return LocalDependencies(
        project_path=str(root),
        dependency_files=read_files,
        dependencies=_merge_dependency_specs(groups),
        errors=errors,
    )
