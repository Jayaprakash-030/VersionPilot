"""Read dependency files from a project folder on the local machine.

Everything here only reads files. Nothing in a scanned project is created,
changed or deleted.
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
    parse_pyproject_specs,
    parse_requirements_specs,
)
from .models import DependencySpec


class ProjectPathError(DependencyParserError):
    """Raised when the project path does not exist or is not a folder."""


class NoDependencyFilesError(DependencyParserError):
    """Raised when a project folder has no supported dependency file."""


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
    """Dependencies read from one local project folder."""

    project_path: str
    dependency_files: list[str]
    dependencies: list[DependencySpec]
    errors: list[str] = field(default_factory=list)


def _is_skipped_dir(path: Path) -> bool:
    """Return True for hidden, cache, build and virtual-environment folders."""
    name = path.name
    if name.startswith("."):
        return True
    if name in SKIPPED_DIR_NAMES or name.endswith(".egg-info"):
        return True
    # A virtual environment with any folder name carries a pyvenv.cfg file.
    return (path / "pyvenv.cfg").is_file()


def resolve_project_path(project_path: str | os.PathLike[str] = ".") -> Path:
    """Resolve a project path to an absolute folder, or raise ProjectPathError."""
    raw = str(project_path) if str(project_path).strip() else "."
    path = Path(raw).expanduser().resolve()
    if not path.exists():
        raise ProjectPathError(f"Project path does not exist: {path}")
    if not path.is_dir():
        raise ProjectPathError(f"Project path is not a folder: {path}")
    return path


def find_dependency_files(project_path: str | os.PathLike[str] = ".") -> list[Path]:
    """Find requirements.txt and pyproject.toml files under a project folder.

    Files in the top folder come first, then subfolders in sorted order.
    Hidden folders, virtual environments, caches and build output are skipped,
    symlinked folders are not followed, and at most MAX_MANIFEST_FILES are returned.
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
    """Parse one dependency file by its file name."""
    text = path.read_text(encoding="utf-8")
    if path.name == "requirements.txt":
        return parse_requirements_specs(text)
    if path.name == "pyproject.toml":
        return parse_pyproject_specs(text) if text.strip() else []
    return []


def read_local_dependencies(project_path: str | os.PathLike[str] = ".") -> LocalDependencies:
    """Read and merge dependencies from every dependency file in a project folder.

    Raises ProjectPathError for a missing path, NoDependencyFilesError when no
    requirements.txt or pyproject.toml is found, and DependencyParserError when
    files were found but none of them could be read.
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

    if not read_files:
        raise DependencyParserError("; ".join(errors))

    return LocalDependencies(
        project_path=str(root),
        dependency_files=read_files,
        dependencies=_merge_dependency_specs(groups),
        errors=errors,
    )
