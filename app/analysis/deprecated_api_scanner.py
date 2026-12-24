"""Scan a project's Python code for uses of deprecated library APIs (functions, classes or modules a library plans to remove).

It works on the AST (abstract syntax tree, Python's parsed view of source
code), so it reads code structure without running it. Which names count as
deprecated comes from a rules dict, usually extracted from release notes by
an LLM (large language model, the AI model) earlier in the agent pipeline.
Called from the tool registry (scan_deprecated_apis) and the MCP server
(Model Context Protocol, a standard way for AI assistants to call tools);
its findings feed
migration_planner.py. Main entry points: DeprecatedAPIScanner.scan_repository_path
and scan_python_source.
"""

from __future__ import annotations

import ast
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List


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
    """
    package: str
    symbol: str
    file_path: str
    line: int
    replacement: str
    severity: str
    note: str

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
    """
    def __init__(self, rules: Dict[str, Any] | None = None) -> None:
        """Store the rules to check against; with no rules (or an empty dict) nothing is ever flagged."""
        self.rules = rules if rules is not None else {}

    def scan_repository_path(self, repo_path: str) -> List[DeprecatedAPIFinding]:
        """Scan every .py file under a folder, including subfolders, and return all findings.

        Args:
            repo_path: Path to a local copy of the project.

        Returns:
            A list of DeprecatedAPIFinding, one per deprecated name per line.

        Raises:
            DeprecatedAPIScannerError: If the path does not exist or is not a
                folder, or a file cannot be read.
        """
        root = Path(repo_path)
        if not root.exists() or not root.is_dir():
            raise DeprecatedAPIScannerError(f"Invalid repository path: {repo_path}")

        findings: List[DeprecatedAPIFinding] = []
        for file_path in root.rglob("*.py"):
            findings.extend(self.scan_python_file(str(file_path)))
        return findings

    def scan_python_file(self, file_path: str) -> List[DeprecatedAPIFinding]:
        """Read one Python file (as UTF-8) and scan its text with scan_python_source.

        Raises:
            DeprecatedAPIScannerError: If the file cannot be opened or read.
        """
        path = Path(file_path)
        try:
            source = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise DeprecatedAPIScannerError(f"Failed to read file: {file_path}") from exc

        return self.scan_python_source(source, file_path)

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
        except SyntaxError:
            return []

        symbol_uses = list(self._extract_symbol_uses(tree))
        findings: List[DeprecatedAPIFinding] = []
        seen_findings: set[tuple[str, str, int]] = set()

        for package, package_rules in self.rules.items():
            deprecated = package_rules.get("deprecated_symbols", {})
            for symbol, metadata in deprecated.items():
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
                            )
                        )

        return findings

    def _extract_symbol_uses(self, tree: ast.AST) -> Iterable[tuple[str, int]]:
        """List every dotted name the code uses, with its line number, written with the real module name.

        Three kinds of use are reported: ``import x`` gives "x";
        ``from x import y`` gives "x.y"; and an attribute chain such as
        ``np.foo.bar`` gives "numpy.foo.bar" when ``np`` came from a plain
        ``import`` statement. Attribute chains whose first name was not
        imported that way (for example a name from ``from x import y``) are
        skipped.
        """
        module_bindings = self._extract_module_bindings(tree)

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    yield alias.name, node.lineno

            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                for alias in node.names:
                    if module:
                        yield f"{module}.{alias.name}", node.lineno
                    else:
                        yield alias.name, node.lineno

            if isinstance(node, ast.Attribute):
                full = self._attribute_to_str(node)
                if full:
                    root, separator, remainder = full.partition(".")
                    if root not in module_bindings:
                        continue
                    normalized = module_bindings[root]
                    yield f"{normalized}{separator}{remainder}", node.lineno

    def _extract_module_bindings(self, tree: ast.AST) -> Dict[str, str]:
        """Map each name that a plain ``import`` statement creates to the module it stands for.

        ``import numpy as np`` maps "np" to "numpy", ``import os.path`` maps
        "os" to "os". ``from ... import`` statements are not included.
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
