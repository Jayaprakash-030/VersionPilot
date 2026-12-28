"""Scan a project's Python code for uses of deprecated library APIs (functions, classes or modules a library plans to remove).

It works on the AST (abstract syntax tree, Python's parsed view of source
code), so it reads code structure without running it. Which names count as
deprecated comes from a rules dict. Rules come from two places: an LLM
(large language model, the AI model) reading the release notes, and
api_diff.py, which compares the old and new versions' code directly. Each
rule says which in its "source" ("changelog", "api_diff" or both), and
each finding carries that source so reports can show it.
Called from the tool registry (scan_deprecated_apis) and the MCP server
(Model Context Protocol, a standard way for AI assistants to call tools);
its findings feed
migration_planner.py. Main entry points: DeprecatedAPIScanner.scan_repository_path
and scan_python_source.
"""

from __future__ import annotations

import ast
import io
import os
import tokenize
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List

from versionpilot.analysis.variable_tracking import MethodUse, TypeInfo, method_uses

# Folders that hold other people's code or build output, not the project's own code.
SKIPPED_DIR_NAMES = frozenset(
    {
        "venv",
        "env",
        "virtualenv",
        "site-packages",
        "node_modules",
        "__pycache__",
        "build",
        "dist",
        "htmlcov",
    }
)


# Files larger than this are skipped: hand-written code is far smaller, and
# parsing a huge generated file can take minutes or run out of memory.
MAX_SCAN_FILE_BYTES = 2_000_000


@dataclass(frozen=True)
class DeprecatedAPIFinding:
    """One place in the code that uses a deprecated API.

    Attributes:
        package: The library the rule belongs to, such as "pandas".
        symbol: The deprecated dotted name from the rules, such as "pandas.DataFrame.append".
        file_path: The file where the use was found ("<memory>" for text scans).
        line: The line number of the use.
        replacement: What to use instead, from the rule (may be empty).
        severity: How serious the rule says it is; "medium" when not given.
        note: Any extra explanation from the rule (may be empty).
        source: Where the rule came from: "changelog" (the release notes),
            "api_diff" (comparing the two versions' code) or
            "changelog+api_diff" (both).
        certainty: "confirmed" when the code clearly uses that API (an
            imported name, or a variable whose class is known), or
            "possible" when only the method name matches and the object's
            class could not be worked out. Possible findings are for a
            person or an AI to check by reading the code around them.
    """
    package: str
    symbol: str
    file_path: str
    line: int
    replacement: str
    severity: str
    note: str
    source: str = "changelog"
    certainty: str = "confirmed"

    def to_dict(self) -> Dict[str, Any]:
        """Turn this finding into a plain dictionary so it can be saved as JSON."""
        return asdict(self)


class DeprecatedAPIScannerError(Exception):
    """Raised when the folder to scan is not a valid directory or a file cannot be read."""
    pass


class DeprecatedAPIScanner:
    """Find deprecated API uses in Python code by matching imports and dotted names against a set of rules.

    The rules dict looks like
    ``{"package": {"deprecated_symbols": {"pkg.old_func": {"replacement": ..., "severity": ..., "note": ...}}}}``.
    A rule may also hold "source" and "call_checks". A rule with call_checks
    (an argument change found by api_diff) matches only calls that the
    change breaks, not every use of the name; see _call_problems. A
    package's rules may hold "type_info" from api_diff (which functions
    return which classes), which lets the scan follow variables.

    Methods called on variables are matched too (variable_tracking.py):
    ``df = pd.read_csv(p); df.append(x)`` matches a rule for
    pandas.DataFrame.append, as "confirmed". When the variable's class is
    unknown, a removed method is still flagged, as "possible", if its name
    is distinctive (see is_distinctive_name) and the file imports that
    package.
    """
    def __init__(self, rules: Dict[str, Any] | None = None) -> None:
        """Store the rules to check against; with no rules (or an empty dict) nothing is ever flagged."""
        self.rules = rules if rules is not None else {}
        self.skipped_files: List[str] = []
        self._symbol_index: Dict[str, tuple[str, Dict[str, Any]]] | None = None
        self._method_index: Dict[str, List[tuple[str, str, Dict[str, Any]]]] = {}
        self._type_info: TypeInfo | None = None

    def _indexes(self) -> None:
        """Build the lookups for method matching once: rules by full symbol, method rules by bare name, and type info."""
        if self._symbol_index is not None:
            return
        self._symbol_index = {}
        for package, package_rules in self.rules.items():
            for symbol, metadata in (package_rules.get("deprecated_symbols", {}) or {}).items():
                if not isinstance(metadata, dict):
                    continue
                self._symbol_index.setdefault(symbol, (package, metadata))
                parts = symbol.split(".")
                # api_diff says whether a removed name belonged to a class; for
                # release-note rules, a capitalised second-to-last part
                # (pandas.DataFrame.append) is taken as a class.
                is_method = metadata.get("method")
                if is_method is None:
                    is_method = len(parts) >= 3 and parts[-2][:1].isupper()
                if is_method and len(parts) >= 3 and not metadata.get("call_checks"):
                    self._method_index.setdefault(parts[-1], []).append((package, symbol, metadata))
        self._type_info = TypeInfo(
            (package_rules or {}).get("type_info") for package_rules in self.rules.values()
        )

    def scan_repository_path(self, repo_path: str) -> List[DeprecatedAPIFinding]:
        """Scan the project's own .py files under a folder, including subfolders, and return all findings.

        Folders that are not the project's own code are skipped: virtual
        environments (any folder holding a pyvenv.cfg file, plus names like
        "venv" and "env"), hidden folders such as ".git" or ".venv",
        "site-packages", "node_modules", "__pycache__", build output ("build",
        "dist", "*.egg-info") and similar. A file that cannot be read, is
        larger than MAX_SCAN_FILE_BYTES, or is nested too deeply for Python's
        parser is skipped and its path added to ``skipped_files``, so one bad
        file does not stop the scan.

        Args:
            repo_path: Path to a local copy of the project.

        Returns:
            A list of DeprecatedAPIFinding, one per deprecated name per line.

        Raises:
            DeprecatedAPIScannerError: If the path does not exist or is not a folder.
        """
        root = Path(repo_path)
        if not root.exists() or not root.is_dir():
            raise DeprecatedAPIScannerError(f"Invalid repository path: {repo_path}")

        self.skipped_files = []
        findings: List[DeprecatedAPIFinding] = []
        for file_path in self._iter_project_python_files(root):
            try:
                if file_path.stat().st_size > MAX_SCAN_FILE_BYTES:
                    self.skipped_files.append(str(file_path))
                    continue
                findings.extend(self.scan_python_file(str(file_path)))
            except (DeprecatedAPIScannerError, OSError, RecursionError, MemoryError):
                # A file too deeply nested for Python's parser (RecursionError
                # or MemoryError) is skipped like an unreadable one.
                self.skipped_files.append(str(file_path))
        return findings

    @staticmethod
    def _is_skipped_dir(path: Path) -> bool:
        """Return True for a folder that should not be scanned (hidden, a virtual environment, build output, ...)."""
        name = path.name
        if name.startswith(".") or name in SKIPPED_DIR_NAMES or name.endswith(".egg-info"):
            return True
        return (path / "pyvenv.cfg").is_file()

    def _iter_project_python_files(self, root: Path) -> Iterable[Path]:
        """Walk the folder tree in a stable order and yield .py files, pruning skipped folders without entering them."""
        for current, dir_names, file_names in os.walk(root):
            current_path = Path(current)
            dir_names[:] = sorted(d for d in dir_names if not self._is_skipped_dir(current_path / d))
            for file_name in sorted(file_names):
                if file_name.endswith(".py"):
                    yield current_path / file_name

    def scan_python_file(self, file_path: str) -> List[DeprecatedAPIFinding]:
        """Read one Python file and scan its text with scan_python_source.

        The file's encoding is taken from its "# -*- coding: ... -*-" line or
        byte-order mark when it has one, as Python itself does, and is UTF-8
        otherwise. Bytes that do not fit that encoding (for example an old
        Latin-1 file with no coding line) are replaced rather than failing,
        so the rest of the file is still scanned.

        Raises:
            DeprecatedAPIScannerError: If the file cannot be opened or read.
        """
        path = Path(file_path)
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise DeprecatedAPIScannerError(f"Failed to read file: {file_path}") from exc

        return self.scan_python_source(self._decode_source(raw), file_path)

    @staticmethod
    def _decode_source(raw: bytes) -> str:
        """Turn a Python file's bytes into text, using its declared encoding and replacing undecodable bytes."""
        try:
            encoding, _ = tokenize.detect_encoding(io.BytesIO(raw).readline)
        except SyntaxError:
            encoding = "utf-8"
        try:
            text = raw.decode(encoding, errors="replace")
        except LookupError:
            text = raw.decode("utf-8", errors="replace")
        return text.lstrip("\ufeff")

    def scan_python_source(self, source: str, file_path: str = "<memory>") -> List[DeprecatedAPIFinding]:
        """Check Python source text against the rules and return one finding per deprecated name per line.

        A used name matches a rule when it equals the deprecated name or
        starts with it followed by a dot (so a rule for "pkg.old" also matches
        "pkg.old.attr"). Code that does not parse (a syntax error) gives an
        empty list instead of an error.

        Args:
            source: The Python code as text.
            file_path: The name to record in each finding.

        Returns:
            A list of DeprecatedAPIFinding.
        """
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            return []

        symbol_uses = list(self._extract_symbol_uses(tree))
        calls: List[_Call] | None = None
        findings: List[DeprecatedAPIFinding] = []
        seen_findings: set[tuple[str, str, int]] = set()

        for package, package_rules in self.rules.items():
            deprecated = package_rules.get("deprecated_symbols", {})
            for symbol, metadata in deprecated.items():
                checks = metadata.get("call_checks")
                if checks:
                    if calls is None:
                        calls = list(self._extract_calls(tree))
                    for call in calls:
                        if call.name != symbol:
                            continue
                        problems = _call_problems(call, checks)
                        finding_key = (symbol, file_path, call.line)
                        if not problems or finding_key in seen_findings:
                            continue
                        seen_findings.add(finding_key)
                        severity = max(
                            (p[1] for p in problems), key=lambda s: _SEVERITY_RANK.get(s, 0)
                        )
                        findings.append(
                            DeprecatedAPIFinding(
                                package=package,
                                symbol=symbol,
                                file_path=file_path,
                                line=call.line,
                                replacement=str(metadata.get("replacement", "")),
                                severity=severity,
                                note="; ".join(p[0] for p in problems),
                                source=str(metadata.get("source", "changelog")),
                                certainty=_problems_certainty(problems),
                            )
                        )
                    continue
                for used_symbol, line in symbol_uses:
                    if used_symbol == symbol or used_symbol.startswith(symbol + "."):
                        finding_key = (symbol, file_path, line)
                        if finding_key in seen_findings:
                            continue
                        seen_findings.add(finding_key)
                        findings.append(
                            DeprecatedAPIFinding(
                                package=package,
                                symbol=symbol,
                                file_path=file_path,
                                line=line,
                                replacement=str(metadata.get("replacement", "")),
                                severity=str(metadata.get("severity", "medium")),
                                note=str(metadata.get("note", "")),
                                source=str(metadata.get("source", "changelog")),
                            )
                        )

        findings.extend(self._method_findings(tree, file_path, seen_findings))
        return findings

    def _method_findings(
        self, tree: ast.Module, file_path: str, seen: set[tuple[str, str, int]]
    ) -> List[DeprecatedAPIFinding]:
        """Match methods and attributes used on variables (``df.append``) against the rules.

        With a known class, the rule for that class's method is used and the
        finding is "confirmed", unless the variable may hold more than one
        class and another of them also has that name ("possible"). With an
        unknown class, only removed methods with a distinctive name are
        flagged, as "possible", and only when the file imports the package.
        Argument-change rules are only checked on known classes.
        """
        self._indexes()
        if not self._symbol_index:
            return []
        bindings = self._extract_module_bindings(tree)
        imported_roots = {value.split(".")[0] for value in bindings.values()}
        info = self._type_info or TypeInfo([])
        findings: List[DeprecatedAPIFinding] = []
        for use in method_uses(tree, bindings, info):
            if use.receiver_is_self:
                continue
            if use.types:
                match = self._typed_match(use, info)
                if match is None:
                    continue
                package, symbol, metadata, certain = match
                note = str(metadata.get("note", ""))
                severity = str(metadata.get("severity", "medium"))
                checks = metadata.get("call_checks")
                if checks:
                    if not use.is_call:
                        continue
                    problems = _call_problems(
                        _Call(symbol, use.line, use.positional, use.keywords, use.unpacked), checks
                    )
                    if not problems:
                        continue
                    note = "; ".join(p[0] for p in problems)
                    severity = max((p[1] for p in problems), key=lambda s: _SEVERITY_RANK.get(s, 0))
                    certain = certain and _problems_certainty(problems) == "confirmed"
                certainty = "confirmed" if certain else "possible"
            else:
                if not is_distinctive_name(use.name):
                    continue
                candidates = sorted(
                    (c for c in self._method_index.get(use.name, []) if c[1].split(".")[0] in imported_roots),
                    key=lambda c: (c[1].count("."), c[1]),
                )
                if not candidates:
                    continue
                package, symbol, metadata = candidates[0]
                note = str(metadata.get("note", ""))
                others = sorted({c[1] for c in candidates[1:]} - {symbol})
                if others:
                    note += f"; the same name was also removed from {', '.join(others[:3])}"
                severity = str(metadata.get("severity", "medium"))
                certainty = "possible"
            key = (symbol, file_path, use.line)
            if key in seen:
                continue
            seen.add(key)
            if certainty == "possible":
                note = (note + "; " if note else "") + (
                    "matched by method name only: the object's class could not be worked out, "
                    "so check the code around this line"
                )
            findings.append(
                DeprecatedAPIFinding(
                    package=package,
                    symbol=symbol,
                    file_path=file_path,
                    line=use.line,
                    replacement=str(metadata.get("replacement", "")),
                    severity=severity,
                    note=note,
                    source=str(metadata.get("source", "changelog")),
                    certainty=certainty,
                )
            )
        return findings

    def _typed_match(
        self, use: MethodUse, info: TypeInfo
    ) -> tuple[str, str, Dict[str, Any], bool] | None:
        """Find the rule for ``<class>.<name>`` among the classes a variable may hold, and say whether it is certain."""
        assert self._symbol_index is not None
        for cls in sorted(use.types or ()):
            for path in info.paths(cls):
                found = self._symbol_index.get(f"{path}.{use.name}")
                if found is None:
                    continue
                package, metadata = found
                certain = use.certain or all(
                    info.has_member(other, use.name) is False for other in use.types if other != cls
                )
                return package, f"{path}.{use.name}", metadata, certain
        return None

    def _extract_calls(self, tree: ast.AST) -> Iterable["_Call"]:
        """List every call whose function is an imported name, written with the real module name.

        ``from pkg import f; f(1, x=2)`` and ``import pkg; pkg.f(1, x=2)``
        both give a _Call named "pkg.f" with one positional argument and the
        keyword "x". Calls on local variables (``df.append(...)``) are
        skipped, as in _extract_symbol_uses.
        """
        bindings = self._extract_module_bindings(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Name):
                name = bindings.get(func.id)
            elif isinstance(func, ast.Attribute):
                full = self._attribute_to_str(func)
                name = None
                if full:
                    root, separator, remainder = full.partition(".")
                    if root in bindings:
                        name = f"{bindings[root]}{separator}{remainder}"
            else:
                name = None
            if not name:
                continue
            positional = sum(1 for arg in node.args if not isinstance(arg, ast.Starred))
            keywords = frozenset(kw.arg for kw in node.keywords if kw.arg)
            unpacked = any(isinstance(arg, ast.Starred) for arg in node.args) or any(
                kw.arg is None for kw in node.keywords
            )
            yield _Call(name, node.lineno, positional, keywords, unpacked)

    def _extract_symbol_uses(self, tree: ast.AST) -> Iterable[tuple[str, int]]:
        """List every dotted name the code uses, with its line number, written with the real module name.

        Three kinds of use are reported: ``import x`` gives "x";
        ``from x import y`` gives "x.y"; and an attribute chain such as
        ``np.foo.bar`` gives "numpy.foo.bar" when ``np`` came from an import.
        That includes ``from pkg import mod`` followed by ``mod.old_func()``,
        which gives "pkg.mod.old_func". Attribute chains whose first name was
        not imported (a local variable, say) are skipped.

        A bare name bound by ``from pkg import X`` or ``import pkg.mod as m``
        is followed to every later use too: ``X(...)``, ``@X``,
        ``class C(X)``, ``isinstance(v, X)`` and ``X`` passed as a value all
        give "pkg.X" at their own line. So a removed function is flagged on
        each line that calls it, not just on the import line. Each line is
        one finding (the import line and every use line), because each one
        has to be edited; the scan never reports the same symbol twice on
        one line. A name that the file also assigns, takes as a parameter
        or defines itself is not followed, since some of its uses may be
        the local value rather than the import. ``import numpy as np`` is
        not followed as a bare name either: ``np`` on its own is the whole
        package, and its uses are already read as ``np.attr`` chains.
        """
        module_bindings = self._extract_module_bindings(tree)
        followed = self._followed_bare_names(tree, module_bindings)

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    yield alias.name, node.lineno

            if isinstance(node, ast.ImportFrom):
                # A relative import (``from .pydantic import validator``) is
                # the project's own module, not the package of that name.
                if node.level:
                    continue
                module = node.module or ""
                for alias in node.names:
                    if module:
                        yield f"{module}.{alias.name}", node.lineno
                    else:
                        yield alias.name, node.lineno

            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in followed:
                yield followed[node.id], node.lineno

            if isinstance(node, ast.Attribute):
                full = self._attribute_to_str(node)
                if full:
                    root, separator, remainder = full.partition(".")
                    if root not in module_bindings:
                        continue
                    normalized = module_bindings[root]
                    yield f"{normalized}{separator}{remainder}", node.lineno

    @staticmethod
    def _followed_bare_names(tree: ast.AST, bindings: Dict[str, str]) -> Dict[str, str]:
        """The imported names whose bare uses are reported, mapped to their full names (see _extract_symbol_uses)."""
        candidates = {name: full for name, full in bindings.items() if "." in full}
        if not candidates:
            return {}
        rebound: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                rebound.add(node.id)
            elif isinstance(node, ast.arg):
                rebound.add(node.arg)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                rebound.add(node.name)
            elif isinstance(node, ast.ExceptHandler) and node.name:
                rebound.add(node.name)
            elif isinstance(node, (ast.Global, ast.Nonlocal)):
                rebound.update(node.names)
            elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
                rebound.add(node.name)
            elif isinstance(node, ast.MatchMapping) and node.rest:
                rebound.add(node.rest)
        return {name: full for name, full in candidates.items() if name not in rebound}

    def _extract_module_bindings(self, tree: ast.AST) -> Dict[str, str]:
        """Map each name an import creates to the full dotted name it stands for.

        ``import numpy as np`` maps "np" to "numpy", ``import os.path`` maps
        "os" to "os", and ``from pkg import mod as m`` maps "m" to "pkg.mod"
        (mod may be a submodule, a class or a function; all are mapped the
        same way). Relative imports (``from . import x``) and ``import *``
        are left out, since the package they come from is not known here.
        """
        bindings: Dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        bindings[alias.asname] = alias.name
                    else:
                        root = alias.name.split(".", maxsplit=1)[0]
                        bindings[root] = root
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    bindings[alias.asname or alias.name] = f"{node.module}.{alias.name}"
        return bindings

    def _attribute_to_str(self, node: ast.Attribute) -> str | None:
        """Turn an attribute chain like ``a.b.c`` into the text "a.b.c"; return None if it does not start with a plain name (for example ``f().x``)."""
        parts: List[str] = []
        current: ast.AST | None = node

        while isinstance(current, ast.Attribute):
            parts.append(current.attr)
            current = current.value

        if isinstance(current, ast.Name):
            parts.append(current.id)
        else:
            return None

        return ".".join(reversed(parts))


_SEVERITY_RANK = {"high": 3, "medium": 2, "low": 1}


@dataclass(frozen=True)
class _Call:
    """One call to an imported function: its full name, line, how many arguments were passed by position, and which by name."""
    name: str
    line: int
    positional: int
    keywords: frozenset
    unpacked: bool  # *args or **kwargs used, so the arguments cannot all be seen


def _problems_certainty(problems: List[tuple[str, str, str]]) -> str:
    """"possible" when every problem is a changed default the call relies on, else "confirmed".

    Leaving out an argument whose default changed only matters if the new
    default changes what the code does next, which the scan can't tell, so
    those calls are flagged as possible (and low severity), not confirmed.
    """
    return "possible" if problems and all(p[2] == "default_changed" for p in problems) else "confirmed"


def _call_problems(call: _Call, checks: Iterable[Dict[str, Any]]) -> List[tuple[str, str, str]]:
    """Say which of a rule's argument changes break this call, as (reason, severity, check kind) triples.

    Each check comes from api_diff and names one argument, its old position
    when it could be passed by position, and what changed:
    - removed: breaks when the call passes the argument by name or fills
      its old position.
    - moved / keyword_only_now: breaks when the call fills the old position.
    - positional_only_now: breaks when the call passes it by name.
    - now_required: breaks when the call does not pass it at all.
    - default_changed: the call relies on the old default when it does not
      pass the argument; flagged as low severity and, through
      _problems_certainty, as "possible". api_diff only writes this check
      when the change can alter behaviour (see default_change_matters).
    - anything else: flagged on every call.
    A call that uses *args or **kwargs is flagged for any check it might
    hit, with a reason saying it could not be checked fully.
    """
    problems: List[tuple[str, str, str]] = []
    for check in checks:
        kind = str(check.get("check", ""))
        param = str(check.get("param", ""))
        position = check.get("position")
        severity = str(check.get("severity", "high"))
        by_name = param in call.keywords
        by_position = isinstance(position, int) and call.positional > position
        passed = by_name or by_position
        if kind == "removed":
            if passed:
                problems.append((f"passes '{param}', which was removed", severity, kind))
            elif call.unpacked:
                problems.append((f"may pass '{param}' (removed) through *args or **kwargs", severity, kind))
        elif kind == "moved":
            if by_position:
                problems.append((f"passes '{param}' by position, and its position changed", severity, kind))
        elif kind == "keyword_only_now":
            if by_position:
                problems.append((f"passes '{param}' by position, but it must now be passed by name", severity, kind))
        elif kind == "positional_only_now":
            if by_name:
                problems.append((f"passes '{param}' by name, but it can no longer be", severity, kind))
        elif kind == "now_required":
            new_position = check.get("new_position")
            filled = by_name or (isinstance(new_position, int) and call.positional > new_position)
            if not filled and not call.unpacked:
                problems.append((f"does not pass '{param}', which is now required", severity, kind))
        elif kind == "default_changed":
            if not passed and not call.unpacked:
                problems.append(
                    (
                        f"relies on the default of '{param}', which changed from "
                        f"{check.get('old_default')} to {check.get('new_default')}",
                        severity,
                        kind,
                    )
                )
        else:
            problems.append((f"the way '{param}' is passed changed", severity, kind))
    return problems


# Method names too common to match on name alone: anything a built-in type
# has (list.append, dict.get, str.split, ...), plus names many libraries use
# for their own methods. A removed method with one of these names is only
# flagged when the object's class is known.
_BUILTIN_NAMES = frozenset(
    name
    for kind in (object, type, list, dict, set, frozenset, tuple, str, bytes, bytearray, int, float, complex, bool)
    for name in dir(kind)
)
COMMON_METHOD_NAMES = _BUILTIN_NAMES | frozenset(
    {
        "add", "apply", "build", "call", "close", "columns", "compile", "connect", "create",
        "data", "delete", "describe", "dtype", "dump", "dumps", "execute", "fetch", "filter",
        "find", "fit", "flush", "group", "handle", "head", "info", "insert", "items", "iter",
        "join", "load", "loads", "map", "match", "max", "mean", "merge", "min", "name", "next",
        "open", "parse", "plot", "predict", "process", "query", "read", "reduce", "remove",
        "render", "replace", "reset", "run", "sample", "save", "search", "send", "set", "shape",
        "show", "size", "start", "stop", "sum", "tail", "to_dict", "to_list", "tolist",
        "transform", "type", "update", "validate", "value", "values", "write",
    }
)
MIN_DISTINCTIVE_LENGTH = 6


def is_distinctive_name(name: str) -> bool:
    """True when a method name is rare enough to flag on its name alone.

    The rule: at least MIN_DISTINCTIVE_LENGTH (6) characters, not private
    or special (no leading underscore), and not in COMMON_METHOD_NAMES
    (every name a built-in type has, plus common library method names).
    "iteritems" and "swapaxes" are distinctive; "append", "get" and
    "copy" are not.
    """
    return (
        len(name) >= MIN_DISTINCTIVE_LENGTH
        and not name.startswith("_")
        and name not in COMMON_METHOD_NAMES
    )
