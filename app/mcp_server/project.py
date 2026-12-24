"""Read-only helpers for working with a project folder on disk.

Nothing in this module writes to the project, installs packages, or runs
project code. It only lists and reads files.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
from typing import Callable, Iterator

from app.core.dependency_parser import (
    DependencyParserError,
    parse_pyproject_specs,
    parse_requirements_specs,
)
from app.core.models import DependencySpec

# Interface the local-folder scanner (wave1/local-scan) is expected to provide:
#   load(project_path: str) -> list[DependencySpec]
# It reads the dependency manifests (requirements.txt, pyproject.toml) inside a
# local folder and raises DependencyParserError when they cannot be parsed.
DependencyLoader = Callable[[str], list[DependencySpec]]

SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".venv",
        "venv",
        "env",
        ".env",
        ".tox",
        ".nox",
        ".mypy_cache",
        ".pytest_cache",
        "__pycache__",
        "node_modules",
        "site-packages",
        "build",
        "dist",
        ".eggs",
    }
)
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


class ProjectPathError(ValueError):
    """Raised when a project path is missing or not a folder."""


def resolve_project_path(project_path: str) -> Path:
    """Return the absolute folder for ``project_path`` or raise ProjectPathError."""
    if not project_path or not str(project_path).strip():
        raise ProjectPathError("project_path is empty; pass the project's root folder")
    path = Path(os.path.expanduser(str(project_path))).resolve()
    if not path.exists():
        raise ProjectPathError(f"Folder not found: {path}")
    if not path.is_dir():
        raise ProjectPathError(f"Not a folder: {path}")
    return path


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise DependencyParserError(f"Could not read {path.name}: {exc}") from exc


def fallback_load_dependencies(project_path: str) -> list[DependencySpec]:
    """Minimal loader: top-level requirements.txt and pyproject.toml only.

    Used until the local-scan loader is wired in with set_dependency_loader().
    """
    root = resolve_project_path(project_path)
    specs: list[DependencySpec] = []
    seen: set[str] = set()
    for name, parser in (
        ("requirements.txt", parse_requirements_specs),
        ("pyproject.toml", parse_pyproject_specs),
    ):
        manifest = root / name
        if not manifest.is_file():
            continue
        for spec in parser(_read_text(manifest)):
            if spec.name not in seen:
                specs.append(spec)
                seen.add(spec.name)
    return specs


_dependency_loader: DependencyLoader = fallback_load_dependencies


def set_dependency_loader(loader: DependencyLoader | None) -> None:
    """Swap the function that reads a local project's dependencies.

    Pass ``None`` to go back to the built-in fallback.
    """
    global _dependency_loader
    _dependency_loader = loader or fallback_load_dependencies


def load_dependencies(project_path: str) -> list[DependencySpec]:
    """Read a local project's declared dependencies through the active loader."""
    resolve_project_path(project_path)
    return list(_dependency_loader(project_path))


def iter_python_files(root: Path, limit: int = MAX_PYTHON_FILES) -> Iterator[Path]:
    """Yield project .py files, skipping virtualenvs, caches and build folders."""
    count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames if d not in SKIP_DIRS and not d.endswith(".egg-info")
        )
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
