"""Read-only helpers the MCP tools use to look at a project folder on disk.

They find the project folder and its declared dependencies, list its Python
files, and find where a package is imported. Nothing here writes to the
project, installs packages or runs project code; it only lists and reads files.
Main entry points: resolve_project_path, load_dependencies, find_import_sites.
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
    folder is rarely the user's project. Any other path goes to the
    local-scan resolver in app/core/local_project.py, which expands "~",
    makes the path absolute and checks that the folder exists.

    Raises:
        ProjectPathError: If the path is empty, does not exist, or is not a folder.
    """
    if not project_path or not str(project_path).strip():
        raise ProjectPathError("project_path is empty; pass the project's root folder")
    return _resolve_local_path(project_path)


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


def iter_python_files(root: Path, limit: int = MAX_PYTHON_FILES) -> Iterator[Path]:
    """Yield the project's .py files one at a time, skipping virtualenvs, caches and build folders.

    Folders are walked in sorted order so results are stable, symbolic links
    to folders are not followed, and the skip rules are the local-folder
    scan's own (_is_skipped_dir: hidden folders, virtual environments,
    node_modules, build, dist and similar). Used by find_import_sites and the
    check_upgrade tool.

    Args:
        root: The project folder to search.
        limit: Stop after this many files (5000 by default), so a huge
            folder cannot stall the server.
    """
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


def find_import_sites(root: Path, package: str) -> list[dict]:
    """Return every import of ``package`` in the project as {file, line, module}.

    Parses each Python file from iter_python_files into an AST (abstract
    syntax tree, Python's own structured view of the code) and checks every
    ``import x`` and ``from x import y`` statement. A module counts when it is
    one of the package's import names (from import_names_for) or a submodule
    of one, ignoring case. Relative imports (``from . import x``) and files
    that cannot be read or parsed are skipped. Used by the scan_project and
    check_upgrade tools.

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
    """Show ``file_path`` relative to the project root when it is inside it.

    Returns a forward-slash path such as "src/app.py". A file outside the
    root comes back as given, also with forward slashes.
    """
    path = Path(file_path)
    try:
        return path.resolve().relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def file_inside_project(root: Path, file_path: str) -> Path:
    """Resolve ``file_path`` (relative or absolute) and require it inside ``root``.

    A safety check for the suggest_fix tool: an agent can pass any path, so
    this stops it reading files outside the project folder, for example
    through "../" or a symbolic link that points elsewhere. A relative path is
    taken from the project root, and "~" is expanded.

    Returns:
        The absolute path of an existing file inside the project.

    Raises:
        ProjectPathError: If the path leads outside the project folder or the
            file does not exist.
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
    return resolved
