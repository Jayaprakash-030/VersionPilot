"""Read dependency files from a project folder on the local machine.

This is the local-folder counterpart of dependency_parser.fetch_dependencies:
instead of downloading files from GitHub, it walks a folder on disk, finds
requirements.txt and pyproject.toml files and merges their dependencies.
Used by app/local_scan.py and the MCP server. Everything here only reads
files; nothing in a scanned project is created, changed or deleted.
Main entry points: read_local_dependencies, find_dependency_files and
resolve_project_path.
"""

from __future__ import annotations

import os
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
            read or parsed.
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


def find_dependency_files(project_path: str | os.PathLike[str] = ".") -> list[Path]:
    """Find requirements.txt and pyproject.toml files in a project folder and its subfolders.

    Results are ordered by depth (files in the top folder first), then by
    path. Hidden folders, virtual environments, caches and build output are
    skipped, symlinked folders are not followed, and at most
    MAX_MANIFEST_FILES (20) are returned, so the deepest files are dropped
    first when there are too many.

    Args:
        project_path: The folder to search; defaults to the current folder.

    Returns:
        Absolute paths of the dependency files found.

    Raises:
        ProjectPathError: If the folder does not exist.
    """
    root = resolve_project_path(project_path)
    found: list[Path] = []

    for current, dirnames, filenames in os.walk(root, followlinks=False):
        current_path = Path(current)
        dirnames[:] = sorted(
            d for d in dirnames if not _is_skipped_dir(current_path / d)
        )
        for filename in sorted(filenames):
            if filename in MANIFEST_FILENAMES:
                candidate = current_path / filename
                if candidate.is_file():
                    found.append(candidate)

    found.sort(key=lambda p: (len(p.relative_to(root).parts), str(p.relative_to(root))))
    return found[:MAX_MANIFEST_FILES]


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
    files = find_dependency_files(root)
    if not files:
        raise NoDependencyFilesError(
            f"No dependency file found in {root}. VersionPilot looks for "
            "requirements.txt or pyproject.toml in this folder and its subfolders "
            "(skipping hidden folders, virtual environments and build output)."
        )

    groups: list[list[DependencySpec]] = []
    read_files: list[str] = []
    errors: list[str] = []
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
