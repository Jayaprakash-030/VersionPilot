"""Follow simple variables through a Python file so the code scan can match methods called on them.

The code scan matches names reached through imports, such as
``pd.DataFrame.append``. Most real code calls methods on variables instead:
``df = pd.read_csv(path)`` then ``df.append(other)``. This module walks a
file's AST (its parsed structure, never running it) and works out, where it
can, which class a variable holds, so ``df.append`` can be matched against a
rule for ``pandas.DataFrame.append``.

It covers the common cases and nothing clever:
- ``x = pkg.Class(...)``: a call to a name whose last part starts with a
  capital letter is taken as a class being built.
- ``x = pkg.func(...)`` and ``y = x.method(...)``: the return type comes
  from the package's own annotations, which the API comparison reads with
  griffe ("type_info" in the rules: return_types and classes).
- ``y = x``, ``x: pkg.Class = ...`` and function parameters annotated like
  ``def f(df: pd.DataFrame)``.
Anything else (loops, tuple unpacking, values passed in without an
annotation, attributes of objects) makes the variable unknown. Assignments
are read in order inside each function, so a later reassignment replaces
the earlier type; branches are not merged, the last assignment read wins.

Each use says whether the type is certain. It is not when the annotation
allows more than one class (``DataFrame | TextFileReader``) and another of
those classes also has a member with that name.

Main entry point: method_uses.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
from typing import Any, Dict, Iterable, Iterator, List, Optional


@dataclass(frozen=True)
class MethodUse:
    """One ``receiver.name`` in the code where the receiver is not an imported module or class.

    Attributes:
        name: The attribute name, such as "append".
        line: The line number.
        types: The class paths the receiver may hold, or None when unknown.
        certain: True when the matched class is the only one it can be.
        is_call: True when the attribute is called (``df.append(...)``).
        positional: Arguments passed by position, counting the receiver
            itself first, as the method's own parameter list does (self).
        keywords: Names of arguments passed by name.
        unpacked: True when ``*args`` or ``**kwargs`` is used in the call.
        receiver_is_self: True for ``self.x`` and ``cls.x``.
    """

    name: str
    line: int
    types: Optional[frozenset]
    certain: bool
    is_call: bool
    positional: int
    keywords: frozenset
    unpacked: bool
    receiver_is_self: bool


class TypeInfo:
    """The return types and classes from one or more packages' API comparisons, combined."""

    def __init__(self, infos: Iterable[Dict[str, Any]]) -> None:
        self.returns: Dict[str, List[str]] = {}
        self.classes: Dict[str, Dict[str, Any]] = {}
        self.by_path: Dict[str, str] = {}
        for info in infos:
            if not isinstance(info, dict):
                continue
            self.returns.update(info.get("return_types") or {})
            for cls, data in (info.get("classes") or {}).items():
                self.classes[cls] = data
                for path in data.get("paths") or [cls]:
                    self.by_path.setdefault(path, cls)
                self.by_path.setdefault(cls, cls)

    def class_for(self, path: str) -> str:
        """The class's own path for a name users write (pandas.DataFrame gives pandas.core.frame.DataFrame), or the name itself."""
        return self.by_path.get(path, path)

    def paths(self, cls: str) -> List[str]:
        """Every name a class can be written as, its own path included."""
        data = self.classes.get(cls)
        found = list(data.get("paths") or []) if data else []
        return found + [cls] if cls not in found else found

    def has_member(self, cls: str, name: str) -> Optional[bool]:
        """Whether a class has a public member with this name, or None when the class is unknown."""
        data = self.classes.get(cls)
        if not data or not data.get("members"):
            return None
        return name in data["members"]

    def returns_of(self, function_path: str) -> List[str]:
        return [self.class_for(c) for c in self.returns.get(function_path, [])]


_Types = tuple  # (frozenset of class paths, certain)


def _dotted(node: ast.AST) -> Optional[str]:
    """``a.b.c`` as text, or None when it does not start with a plain name."""
    parts: List[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return ".".join(reversed(parts))


class _Walker:
    def __init__(self, bindings: Dict[str, str], info: TypeInfo) -> None:
        self.bindings = bindings
        self.info = info
        self.uses: List[MethodUse] = []

    # -- names and types ----------------------------------------------

    def resolve(self, node: ast.AST) -> Optional[str]:
        """The full dotted name of an imported name or attribute chain (``pd.DataFrame`` gives "pandas.DataFrame")."""
        text = _dotted(node)
        if not text:
            return None
        root, _, rest = text.partition(".")
        if root not in self.bindings:
            return None
        return f"{self.bindings[root]}.{rest}" if rest else self.bindings[root]

    def annotation_types(self, node: Optional[ast.AST]) -> Optional[_Types]:
        """Classes named by an annotation: ``pd.DataFrame``, ``A | B``, ``Optional[A]``, or a quoted name."""
        if node is None:
            return None
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            try:
                node = ast.parse(node.value, mode="eval").body
            except SyntaxError:
                return None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            left, right = self.annotation_types(node.left), self.annotation_types(node.right)
            parts = [t for t in (left, right) if t]
            if not parts:
                return None
            classes = frozenset().union(*(t[0] for t in parts))
            return classes, len(classes) == 1
        if isinstance(node, ast.Subscript):
            outer = (_dotted(node.value) or "").rsplit(".", 1)[-1]
            if outer == "Optional":
                return self.annotation_types(node.slice)
            if outer == "Union":
                elements = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
                parts = [t for t in (self.annotation_types(e) for e in elements) if t]
                if not parts:
                    return None
                classes = frozenset().union(*(t[0] for t in parts))
                return classes, len(classes) == 1
            return None
        name = self.resolve(node)
        if not name:
            return None
        return frozenset({self.info.class_for(name)}), True

    def value_types(self, node: ast.AST, env: Dict[str, _Types]) -> Optional[_Types]:
        """The classes an expression evaluates to, when this module can tell."""
        if isinstance(node, ast.Name):
            return env.get(node.id)
        if not isinstance(node, ast.Call):
            return None
        func = node.func
        name = self.resolve(func)
        if name:
            returned = self.info.returns_of(name)
            if returned:
                return frozenset(returned), len(returned) == 1
            last = name.rsplit(".", 1)[-1]
            if last[:1].isupper():
                return frozenset({self.info.class_for(name)}), True
            return None
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id in env:
            classes, _ = env[func.value.id]
            returned: List[str] = []
            for cls in classes:
                for path in self.info.paths(cls):
                    for found in self.info.returns_of(f"{path}.{func.attr}"):
                        if found not in returned:
                            returned.append(found)
                    if returned:
                        break
            if returned:
                return frozenset(returned), len(returned) == 1
        return None

    # -- walking --------------------------------------------------------

    def record_uses(self, node: ast.AST, env: Dict[str, _Types]) -> None:
        """Record every ``name.attr`` in an expression or simple statement, skipping nested functions and classes."""
        calls: Dict[int, ast.Call] = {}
        nodes = list(_walk_no_scopes(node))
        for item in nodes:
            if isinstance(item, ast.Call) and isinstance(item.func, ast.Attribute):
                calls[id(item.func)] = item
        for item in nodes:
            if not isinstance(item, ast.Attribute):
                continue
            receiver = item.value
            if isinstance(receiver, ast.Name) and receiver.id in self.bindings:
                continue  # an imported module or class: the scanner's import matching handles it
            if _dotted(receiver) and _dotted(receiver).split(".")[0] in self.bindings:
                continue
            types: Optional[_Types] = None
            is_self = isinstance(receiver, ast.Name) and receiver.id in ("self", "cls")
            if isinstance(receiver, ast.Name) and not is_self:
                types = env.get(receiver.id)
            elif isinstance(receiver, ast.Call):
                types = self.value_types(receiver, env)
            call = calls.get(id(item))
            positional = keywords = unpacked = None
            if call is not None:
                positional = 1 + sum(1 for a in call.args if not isinstance(a, ast.Starred))
                keywords = frozenset(k.arg for k in call.keywords if k.arg)
                unpacked = any(isinstance(a, ast.Starred) for a in call.args) or any(
                    k.arg is None for k in call.keywords
                )
            self.uses.append(
                MethodUse(
                    name=item.attr,
                    line=item.lineno,
                    types=types[0] if types else None,
                    certain=bool(types and types[1]),
                    is_call=call is not None,
                    positional=positional or 0,
                    keywords=keywords or frozenset(),
                    unpacked=bool(unpacked),
                    receiver_is_self=is_self,
                )
            )

    def assign(self, targets: List[ast.AST], value_types: Optional[_Types], env: Dict[str, _Types]) -> None:
        for target in targets:
            if isinstance(target, ast.Name):
                if value_types:
                    env[target.id] = value_types
                else:
                    env.pop(target.id, None)
            else:
                for name in ast.walk(target):
                    if isinstance(name, ast.Name):
                        env.pop(name.id, None)

    def block(self, statements: List[ast.stmt], env: Dict[str, _Types]) -> None:
        for statement in statements:
            self.statement(statement, env)

    def statement(self, node: ast.stmt, env: Dict[str, _Types]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            inner = dict(env)
            arguments = node.args
            for arg in arguments.posonlyargs + arguments.args + arguments.kwonlyargs:
                found = self.annotation_types(arg.annotation)
                if found:
                    inner[arg.arg] = found
                else:
                    inner.pop(arg.arg, None)
            for decorator in node.decorator_list:
                self.record_uses(decorator, env)
            self.block(node.body, inner)
            env.pop(node.name, None)
            return
        if isinstance(node, ast.ClassDef):
            for part in node.bases + node.decorator_list:
                self.record_uses(part, env)
            self.block(node.body, dict(env))
            return
        if isinstance(node, ast.Assign):
            self.record_uses(node.value, env)
            for target in node.targets:
                if not isinstance(target, ast.Name):
                    self.record_uses(target, env)
            self.assign(node.targets, self.value_types(node.value, env), env)
            return
        if isinstance(node, ast.AnnAssign):
            if node.value is not None:
                self.record_uses(node.value, env)
            found = self.annotation_types(node.annotation) or (
                self.value_types(node.value, env) if node.value is not None else None
            )
            self.assign([node.target], found, env)
            return
        if isinstance(node, ast.AugAssign):
            self.record_uses(node.value, env)
            self.assign([node.target], None, env)
            return
        if isinstance(node, (ast.For, ast.AsyncFor)):
            self.record_uses(node.iter, env)
            self.assign([node.target], None, env)
            self.block(node.body, env)
            self.block(node.orelse, env)
            return
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                self.record_uses(item.context_expr, env)
                if item.optional_vars is not None:
                    self.assign([item.optional_vars], None, env)
            self.block(node.body, env)
            return
        if isinstance(node, (ast.If, ast.While)):
            self.record_uses(node.test, env)
            self.block(node.body, env)
            self.block(node.orelse, env)
            return
        if isinstance(node, ast.Try) or type(node).__name__ == "TryStar":
            self.block(node.body, env)
            for handler in node.handlers:
                if handler.name:
                    env.pop(handler.name, None)
                self.block(handler.body, env)
            self.block(node.orelse, env)
            self.block(node.finalbody, env)
            return
        if type(node).__name__ == "Match":
            self.record_uses(node.subject, env)
            for case in node.cases:
                self.block(case.body, env)
            return
        self.record_uses(node, env)


def _walk_no_scopes(node: ast.AST) -> Iterator[ast.AST]:
    """Like ast.walk, but does not go into nested functions, lambdas or classes."""
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        for child in ast.iter_child_nodes(current):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                continue
            stack.append(child)


def method_uses(tree: ast.Module, bindings: Dict[str, str], info: TypeInfo) -> List[MethodUse]:
    """List every attribute use on something that is not an import, with the receiver's class where known.

    Args:
        tree: The parsed file.
        bindings: Imported names, as DeprecatedAPIScanner._extract_module_bindings gives them.
        info: Return types and classes from the API comparison (may be empty).
    """
    walker = _Walker(bindings, info)
    walker.block(tree.body, {})
    return walker.uses
