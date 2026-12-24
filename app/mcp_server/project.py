"""Read-only helpers for working with a project folder on disk.

Nothing in this module writes to the project, installs packages, or runs
project code. It only lists and reads files.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
from typing import Iterator

from app.core.local_project import (
    NoDependencyFilesError,
    ProjectPathError,
    _is_skipped_dir,
    read_local_dependencies,
    resolve_project_path as _resolve_local_path,
)
from app.core.models import DependencySpec

__all__ = [
    "NoDependencyFilesError",
    "ProjectPathError",
    "file_inside_project",
    "find_import_sites",
    "import_names_for",
    "iter_python_files",
    "load_dependencies",
    "relative_path",
    "resolve_project_path",
]

MAX_PYTHON_FILES = 5000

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
    folder is rarely the user's project.
    """
    if not project_path or not str(project_path).strip():
        raise ProjectPathError("project_path is empty; pass the project's root folder")
    return _resolve_local_path(project_path)


def load_dependencies(project_path: str) -> list[DependencySpec]:
    """Read a local project's declared dependencies (via the local-scan reader)."""
    return list(read_local_dependencies(resolve_project_path(project_path)).dependencies)


def iter_python_files(root: Path, limit: int = MAX_PYTHON_FILES) -> Iterator[Path]:
    """Yield project .py files, skipping virtualenvs, caches and build folders."""
    count = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if not _is_skipped_dir(current / d))
        for filename in sorted(filenames):
            if not filename.endswith(".py"):
                continue
            yield Path(dirpath) / filename
            count += 1
            if count >= limit:
                return


def import_names_for(package: str) -> list[str]:
    """Guess the module names a PyPI distribution is imported as."""
    key = package.strip().lower().replace("_", "-")
    if key in _IMPORT_NAME_OVERRIDES:
        return list(_IMPORT_NAME_OVERRIDES[key])
    names = [key.replace("-", "_").replace(".", "_")]
    if "." in package:
        names.append(package.strip())
    return names


def find_import_sites(root: Path, package: str) -> list[dict]:
    """Return every import of ``package`` in the project as {file, line, module}."""
    modules = import_names_for(package)
    lowered = {m.lower() for m in modules}

    def _matches(name: str) -> bool:
        candidate = name.lower()
        return any(candidate == m or candidate.startswith(m + ".") for m in lowered)

    sites: list[dict] = []
    for file_path in iter_python_files(root):
        try:
            tree = ast.parse(file_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, SyntaxError, ValueError):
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


def relative_path(root: Path, file_path: Path | str) -> str:
    """Show ``file_path`` relative to the project root when it is inside it."""
    path = Path(file_path)
    try:
        return path.resolve().relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def file_inside_project(root: Path, file_path: str) -> Path:
    """Resolve ``file_path`` (relative or absolute) and require it inside ``root``."""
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
    return resolved
