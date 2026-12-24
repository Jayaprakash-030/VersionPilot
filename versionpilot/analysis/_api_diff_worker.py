"""Compare two downloaded versions of a package with griffe, in a separate process.

api_diff.py starts this file with ``python -I`` and a time limit, so that
loading a large or odd package can never hang or crash VersionPilot itself.
It imports only griffe and the standard library, never VersionPilot.

It reads one JSON request from standard input and writes one JSON answer to
standard output. Two kinds of request:

- {"action": "compare", "old_dirs": [...], "new_dirs": [...], "modules": [...],
  "allow_inspection": false, "old_dump": null, "new_dump": null}
  loads each listed top-level module from the old and the new folders and
  lists what changed.
- {"action": "dump", "dirs": [...], "modules": [...]} loads the modules with
  inspection allowed (griffe imports compiled modules to read them) and
  returns their griffe JSON. api_diff.py runs this, one version per process,
  only when inspection is turned on.

By default griffe reads the source and stub (.pyi) files without running
any of the package's code ("static loading").
"""
from __future__ import annotations

import difflib
import heapq
import json
import logging
import sys
from typing import Any

import griffe

# Kinds of change griffe reports that VersionPilot turns into rules, with
# how serious each is for code that uses the old API. A changed attribute
# value (such as a version string) and a changed return type are left out:
# the first is noise and the second griffe does not check yet.
SEVERITY = {
    "OBJECT_REMOVED": "high",
    "PARAMETER_REMOVED": "high",
    "PARAMETER_ADDED_REQUIRED": "high",
    "PARAMETER_CHANGED_REQUIRED": "high",
    "PARAMETER_CHANGED_KIND": "high",
    "PARAMETER_MOVED": "high",
    "OBJECT_CHANGED_KIND": "medium",
    "CLASS_REMOVED_BASE": "medium",
    "PARAMETER_CHANGED_DEFAULT": "low",
    "ATTRIBUTE_CHANGED_TYPE": "low",
}

MAX_CHANGES = 3000
MAX_NAME_INDEX = 200_000
RENAME_CUTOFF = 0.75


class _CountingHandler(logging.Handler):
    """Count griffe's warnings and keep the first few, so the answer can say how clean the load was."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.count = 0
        self.samples: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.count += 1
        if len(self.samples) < 5:
            self.samples.append(record.getMessage()[:200])


# Folders that hold a package's own test suite, which pandas and others ship
# inside the package. Their contents are not API anyone imports.
TEST_PARTS = frozenset({"tests", "test", "conftest"})


def _is_private_path(path: str) -> bool:
    """True when any part of a dotted path starts with "_" (dunder names like __init__ do not count) or is a test folder."""
    for part in path.split("."):
        if part in TEST_PARTS:
            return True
        if part.startswith("_") and not (part.startswith("__") and part.endswith("__")):
            return True
    return False


def _load(module: str, dirs: list[str], allow_inspection: bool) -> Any:
    """Load one top-level module from the given folders only."""
    return griffe.load(
        module,
        search_paths=dirs,
        allow_inspection=allow_inspection,
        store_source=False,
        resolve_aliases=False,
    )


def _from_dump(text: str) -> Any:
    """Rebuild a griffe tree from its JSON so aliases inside it can still be resolved."""
    module = json.loads(text, object_hook=griffe.json_decoder)
    collection = griffe.ModulesCollection()
    collection.members[module.name] = module
    # griffe has no public way to attach a collection to a decoded tree.
    module._modules_collection = collection  # noqa: SLF001
    return module


def _lookup(root: Any, path: str) -> Any | None:
    """Find an object by its full dotted path inside a loaded tree, or None."""
    if path == root.path:
        return root
    prefix = root.path + "."
    if not path.startswith(prefix):
        return None
    try:
        return root[path[len(prefix):]]
    except Exception:  # noqa: BLE001
        return None


def _walk(root: Any, limit: int = MAX_NAME_INDEX):
    """Yield (object, is_alias) for every member reachable through modules and classes, once each."""
    stack = [root]
    seen: set[str] = set()
    count = 0
    while stack and count < limit:
        obj = stack.pop()
        try:
            members = list(obj.members.values())
        except Exception:  # noqa: BLE001
            continue
        for member in members:
            count += 1
            try:
                if member.is_alias:
                    yield member, True
                    continue
                yield member, False
                if member.path in seen:
                    continue
                seen.add(member.path)
                if member.is_module or member.is_class:
                    stack.append(member)
            except Exception:  # noqa: BLE001
                continue


def _alias_map(root: Any) -> dict[str, list[str]]:
    """Map each object path to the public alias paths that point at it (pandas.core.frame.DataFrame -> [pandas.DataFrame])."""
    found: dict[str, list[str]] = {}
    top = root.path.split(".")[0]
    for member, is_alias in _walk(root):
        if not is_alias:
            continue
        try:
            target = member.target_path
        except Exception:  # noqa: BLE001
            continue
        if not target or target == member.path:
            continue
        if not target.startswith(top + "."):
            continue
        if (member.path + ".").startswith(target + "."):
            continue  # points at a parent module, as with "import pandas" inside pandas
        found.setdefault(target, []).append(member.path)
    return found


MAX_PUBLIC_PATHS = 6


def _public_paths(path: str, aliases: dict[str, list[str]]) -> list[str]:
    """The ways user code can name an object: its own path if public, plus every public alias of it or of a parent.

    Aliases are followed through chains: pandas.DataFrame points at
    pandas.core.api.DataFrame, which points at pandas.core.frame.DataFrame,
    so a change to pandas.core.frame.DataFrame.append is also listed as
    pandas.DataFrame.append. Shorter paths come first.
    """
    found: set[str] = set()
    heap: list[tuple[int, str]] = [(path.count("."), path)]
    explored: set[str] = set()
    while heap and len(explored) < 600:
        _, current = heapq.heappop(heap)
        if current in explored:
            continue
        explored.add(current)
        if not _is_private_path(current):
            found.add(current)
        parts = current.split(".")
        for cut in range(len(parts), 0, -1):
            prefix = ".".join(parts[:cut])
            rest = ".".join(parts[cut:])
            for alias in aliases.get(prefix, []):
                candidate = f"{alias}.{rest}" if rest else alias
                if candidate not in explored:
                    heapq.heappush(heap, (candidate.count("."), candidate))
    ordered = sorted(found, key=lambda p: (p.count("."), p))
    return ordered[:MAX_PUBLIC_PATHS]


def _kind_name(obj: Any) -> str:
    """"function", "class", "module" or "attribute" for a griffe object."""
    try:
        return obj.kind.value
    except Exception:  # noqa: BLE001
        return "object"


def _positional_names(func: Any) -> list[str]:
    """Names of the parameters a caller fills by position, as callers see them.

    For __init__ and class methods the first parameter (self or cls) is
    dropped, because the caller never passes it.
    """
    params = list(func.parameters)
    labels = set(getattr(func, "labels", set()) or set())
    if params and (func.name == "__init__" or "classmethod" in labels):
        params = params[1:]
    return [
        p.name
        for p in params
        if p.kind in (griffe.ParameterKind.positional_only, griffe.ParameterKind.positional_or_keyword)
    ]


def _position(func: Any | None, name: str) -> int | None:
    """The 0-based slot a parameter fills when passed by position, or None."""
    if func is None:
        return None
    try:
        names = _positional_names(func)
    except Exception:  # noqa: BLE001
        return None
    return names.index(name) if name in names else None


def _call_target(path: str, func: Any | None) -> str:
    """The path callers use: the class for __init__, the function itself otherwise."""
    if func is not None and func.name == "__init__":
        return path.rsplit(".", 1)[0]
    if path.endswith(".__init__"):
        return path[: -len(".__init__")]
    return path


def _param_kind(param: Any) -> str:
    try:
        return param.kind.value
    except Exception:  # noqa: BLE001
        return ""


def _default(param: Any) -> str | None:
    value = getattr(param, "default", None)
    return None if value is None else str(value)


def _call_check(kind: str, old_param: Any, new_param: Any, old_func: Any, new_func: Any) -> dict[str, Any]:
    """Describe a signature change as something a call can be checked against."""
    name = (old_param or new_param).name
    check: dict[str, Any] = {"param": name, "position": _position(old_func, name)}
    if kind == "PARAMETER_REMOVED":
        check["check"] = "removed"
    elif kind == "PARAMETER_MOVED":
        check["check"] = "moved"
    elif kind in ("PARAMETER_ADDED_REQUIRED", "PARAMETER_CHANGED_REQUIRED"):
        check["check"] = "now_required"
        check["new_position"] = _position(new_func, name)
    elif kind == "PARAMETER_CHANGED_DEFAULT":
        check["check"] = "default_changed"
        check["old_default"] = _default(old_param)
        check["new_default"] = _default(new_param)
    elif kind == "PARAMETER_CHANGED_KIND":
        old_kind, new_kind = _param_kind(old_param), _param_kind(new_param)
        check["old_kind"], check["new_kind"] = old_kind, new_kind
        if new_kind == "keyword-only":
            check["check"] = "keyword_only_now"
        elif new_kind == "positional-only":
            check["check"] = "positional_only_now"
        else:
            check["check"] = "signature_changed"
    else:
        check["check"] = "signature_changed"
    return check


def _describe(kind: str, symbol: str, check: dict[str, Any] | None) -> str:
    """One plain sentence describing the change, used as the rule's note."""
    if check is None:
        return {
            "OBJECT_REMOVED": f"{symbol} no longer exists in the new version",
            "OBJECT_CHANGED_KIND": f"{symbol} changed kind (for example from a function to a class)",
            "CLASS_REMOVED_BASE": f"{symbol} lost a parent class",
            "ATTRIBUTE_CHANGED_TYPE": f"{symbol} changed type",
        }.get(kind, f"{symbol} changed")
    param = check["param"]
    return {
        "removed": f"{symbol}: argument '{param}' was removed",
        "moved": f"{symbol}: argument '{param}' moved to a different position",
        "now_required": f"{symbol}: argument '{param}' is now required",
        "default_changed": (
            f"{symbol}: the default of '{param}' changed from {check.get('old_default')} "
            f"to {check.get('new_default')}"
        ),
        "keyword_only_now": f"{symbol}: argument '{param}' can now only be passed by name",
        "positional_only_now": f"{symbol}: argument '{param}' can no longer be passed by name",
    }.get(check["check"], f"{symbol}: the way '{param}' is passed changed")


def _name_index(root: Any) -> dict[str, list[str]]:
    """Map each public object name in a tree to the paths where it is defined (not aliases)."""
    index: dict[str, list[str]] = {}
    for member, is_alias in _walk(root):
        if is_alias:
            continue
        try:
            path = member.path
        except Exception:  # noqa: BLE001
            continue
        if _is_private_path(path):
            continue
        index.setdefault(member.name, []).append(path)
    return index


def _same_kind(old_obj: Any, new_obj: Any) -> bool:
    """True when two objects are the same kind (both functions, both classes...), or either kind is unknown."""
    try:
        old_kind = None if old_obj is None or old_obj.is_alias else old_obj.kind
        new_kind = None if new_obj is None or new_obj.is_alias else new_obj.kind
    except Exception:  # noqa: BLE001
        return True
    return old_kind is None or new_kind is None or old_kind == new_kind


def _hint_for_removed(
    path: str, old_root: Any, new_root: Any, new_index: dict[str, list[str]]
) -> tuple[str, str]:
    """Guess where a removed object went: a similar name newly added in the same place, or the same name elsewhere.

    Only names that did not exist in the old version count as a rename, so
    an older, different function with a similar name is never suggested.
    The "same name elsewhere" guess is only made for module-level objects
    (not methods), and only when exactly one place has that name.

    Returns:
        (replacement, reason), or ("", "") when there is no good guess.
    """
    parent_path, _, name = path.rpartition(".")
    new_parent = _lookup(new_root, parent_path) if parent_path else None
    old_parent = _lookup(old_root, parent_path) if parent_path else None
    if new_parent is not None:
        try:
            old_names = set(old_parent.all_members) if old_parent is not None else set()
            added = [n for n in new_parent.all_members if not n.startswith("_") and n not in old_names]
        except Exception:  # noqa: BLE001
            added = []
        old_obj = _lookup(old_root, path)
        for candidate in difflib.get_close_matches(name, added, n=3, cutoff=RENAME_CUTOFF):
            new_obj = _lookup(new_root, f"{parent_path}.{candidate}")
            if _same_kind(old_obj, new_obj):
                return f"{parent_path}.{candidate}", "renamed"
    if old_parent is None or not getattr(old_parent, "is_module", False):
        return "", ""
    others = [p for p in new_index.get(name, []) if p != path]
    others = [p for p in others if getattr(_lookup(new_root, p.rpartition(".")[0]), "is_module", False)]
    if len(others) == 1:
        return others[0], "moved"
    return "", ""


def _removed_aliases(old_root: Any, new_root: Any) -> list[tuple[str, str]]:
    """Find imports like ``from pkg import name`` that worked in the old version and not in the new one.

    griffe skips names a module only imports (an alias) unless the module
    lists them in __all__, but user code often imports them from there
    (pandas.DataFrame is really pandas.core.frame.DataFrame). An alias that
    is gone from its module in the new version is reported here, with the
    public path in the new version when it still has one.

    Returns:
        (alias path, where the object is now or "") pairs.
    """
    top = old_root.path.split(".")[0]
    new_aliases = _alias_map(new_root)
    defined = _defined_names(new_root)
    found: list[tuple[str, str]] = []
    for member, is_alias in _walk(old_root):
        if not is_alias:
            continue
        try:
            path, target = member.path, member.target_path
        except Exception:  # noqa: BLE001
            continue
        if not target or target == path or _is_private_path(path):
            continue
        if not target.startswith(top + ".") or (path + ".").startswith(target + "."):
            continue
        parent_path, _, name = path.rpartition(".")
        new_parent = _lookup(new_root, parent_path)
        if new_parent is None:
            continue  # the whole module went away; griffe reports that
        try:
            if name in new_parent.all_members:
                continue
        except Exception:  # noqa: BLE001
            continue
        if _resolves(new_root, path) or _served_by_getattr(new_root, path, defined):
            continue
        # Suggest a name people can import, never the private file it is written in.
        now = [] if _lookup(new_root, target) is None else (
            [target] if not _is_private_path(target) else _public_paths(target, new_aliases)
        )
        found.append((path, now[0] if now else ""))
    return found


def _defined_names(root: Any) -> set[str]:
    """Every name defined anywhere in a tree, private modules included (used to tell a moved object from a removed one)."""
    names: set[str] = set()
    for member, is_alias in _walk(root):
        if not is_alias:
            try:
                names.add(member.name)
            except Exception:  # noqa: BLE001
                continue
    return names


_DEPRECATED_PARTS = frozenset({"deprecated", "_deprecated", "deprecation", "deprecations", "_compat_deprecated"})


def _points_into_deprecated(root: Any, path: str) -> bool:
    """True when ``path`` is an alias into a module the package marks as deprecated (pydantic 2's ``pydantic.deprecated``)."""
    obj = _lookup(root, path)
    try:
        target = obj.target_path if obj is not None and obj.is_alias else ""
    except Exception:  # noqa: BLE001
        return False
    return any(part in _DEPRECATED_PARTS for part in target.split("."))


def _resolves(root: Any, path: str) -> bool:
    """True when ``path`` can still be imported or reached in the tree.

    An alias counts: numpy 2 still has numpy.sum, as a name numpy/__init__
    imports from numpy._core. What the alias points at is not checked,
    because static reading does not expand ``from x import *``, so the
    target often looks missing when it is not. A name the parent module
    lists in ``__all__`` counts too (pydantic 2 lists EmailStr there and
    gets it through ``from .networks import *``, which griffe can miss
    when the name is defined under ``if TYPE_CHECKING``).
    """
    if _lookup(root, path) is not None:
        return True
    parent_path, _, name = path.rpartition(".")
    parent = _lookup(root, parent_path) if parent_path else None
    try:
        exports = parent.exports if parent is not None and parent.is_module else None
    except Exception:  # noqa: BLE001
        return False
    return bool(exports) and name in {str(e) for e in exports}


def _served_by_getattr(root: Any, path: str, defined: set[str]) -> bool:
    """True when ``path`` is likely still served by a module-level ``__getattr__`` that forwards to the moved object.

    numpy 2 moved numpy.core to numpy._core and left numpy/core/*.py as
    small modules whose ``__getattr__`` hands out the moved objects with a
    deprecation warning. A removed path counts as served when its parent
    module still exists, defines ``__getattr__``, and an object with the
    same name is still defined somewhere in the package. A name that is
    gone everywhere (numpy.float_) is still treated as removed, even
    though numpy's own ``__getattr__`` catches it to raise a clearer error.
    """
    parent_path, _, name = path.rpartition(".")
    if not parent_path or name not in defined:
        return False
    parent = _lookup(root, parent_path)
    try:
        return parent is not None and parent.is_module and "__getattr__" in parent.members
    except Exception:  # noqa: BLE001
        return False


MAX_INHERITED_LOSSES = 400


def _lost_inherited_members(
    path: str, removed_bases: list[Any], old_root: Any, new_root: Any
) -> list[str]:
    """Names a class got from a parent class it no longer has, and no longer has in the new version.

    These are the uses that can actually break when a class loses a
    parent class: calling ``obj.method()`` where only the old parent gave
    the class that method. When a parent was only moved or renamed, the
    class still has those members, so nothing is returned. Returns [] when
    either class cannot be read fully.
    """
    new_cls = _lookup(new_root, path)
    if new_cls is None:
        return []
    try:
        new_names = set(new_cls.all_members)
    except Exception:  # noqa: BLE001
        return []
    lost: set[str] = set()
    for base in removed_bases:
        try:
            base_path = base if isinstance(base, str) else base.canonical_path
        except Exception:  # noqa: BLE001
            continue
        base_obj = _lookup(old_root, base_path)
        if base_obj is None or getattr(base_obj, "is_alias", False):
            continue
        try:
            names = set(base_obj.all_members)
        except Exception:  # noqa: BLE001
            continue
        lost.update(n for n in names - new_names if not n.startswith("_"))
    return sorted(lost)


def _hidden_by_all(module: Any, name: str) -> bool:
    """True when a module lists its public names in ``__all__`` and ``name`` is not one of them.

    A list griffe could not read in full (``__all__ = [...] + other.__all__``)
    hides nothing, since the name may be in the part it could not read.
    """
    try:
        exports = module.exports
        if not exports or any(not isinstance(e, str) for e in exports):
            return False
        return name not in exports
    except Exception:  # noqa: BLE001
        return False


def _final(root: Any, path: str) -> Any | None:
    """The function, class or other object a path leads to, with every import on the way followed, or None."""
    obj = _lookup(root, path)
    try:
        return obj.final_target if obj is not None and obj.is_alias else obj
    except Exception:  # noqa: BLE001
        return None


def _offered_from_private(old_root: Any, new_root: Any) -> list[tuple[list[str], Any, Any]]:
    """Find functions and classes that users import from a public place but that are written in a private file.

    ``pkg/__init__.py`` often holds only ``from ._impl import read``. griffe
    skips such a name unless ``__all__`` lists it, and otherwise reports its
    changes under ``pkg._impl.read``, a name nobody uses. So these objects
    are compared separately, under their public names. A name counts as
    public when no part of its path starts with "_" and its module's
    ``__all__``, if there is one, lists it. Objects that stay in public
    files in both versions are left to griffe's own walk.

    Returns:
        (public names, shortest first; the old object; the new object) for
        each object that both versions offer under the same name.
    """
    names: dict[str, list[str]] = {}
    for member, is_alias in _walk(old_root):
        if not is_alias:
            continue
        try:
            path = member.path
            if _is_private_path(path) or not member.parent.is_module or _hidden_by_all(member.parent, member.name):
                continue
            target = member.final_target.path
        except Exception:  # noqa: BLE001
            continue  # imported from another package, or from somewhere griffe cannot follow
        names.setdefault(target, []).append(path)

    pairs: list[tuple[list[str], Any, Any]] = []
    for target, paths in names.items():
        paths.sort(key=lambda p: (p.count("."), p))
        old_obj = _final(old_root, paths[0])
        still = [(p, obj) for p in paths if (obj := _final(new_root, p)) is not None]
        if old_obj is None or not still:
            continue  # gone from every public place: _removed_aliases reports it
        new_obj = still[0][1]
        if not (_is_private_path(target) or _is_private_path(new_obj.path)):
            continue
        if not (old_obj.is_function or old_obj.is_class):
            continue
        same = [p for p, obj in still if obj.path == new_obj.path]
        pairs.append((same[:MAX_PUBLIC_PATHS], old_obj, new_obj))
    return pairs


def _member_name(obj: Any, owner: Any) -> str:
    """How to reach ``obj`` from ``owner``: "" for the owner itself, "append" or "Inner.run" for something in a class.

    A member a class inherits is named as if it were its own.
    """
    if obj.path == owner.path:
        return ""
    if obj.path.startswith(owner.path + "."):
        return obj.path[len(owner.path) + 1:]
    return obj.name


def _breakages(old_root: Any, new_root: Any):
    """Yield (breakage, path, public paths) for every change griffe finds that user code can meet.

    First griffe's own walk of the package, then the changed arguments of the
    objects from _offered_from_private, under their public names. Anything
    with no public name is left out.
    """
    for breakage in griffe.find_breaking_changes(old_root, new_root):
        try:
            path = breakage.obj.path
        except Exception:  # noqa: BLE001
            continue
        if not _is_private_path(path):
            yield breakage, path, None

    for names, old_obj, new_obj in _offered_from_private(old_root, new_root):
        # griffe compares the members of two modules, so each pair goes into
        # two empty ones. The objects themselves are not moved or changed.
        old_box, new_box = griffe.Module("old"), griffe.Module("new")
        old_box.members["it"], new_box.members["it"] = old_obj, new_obj
        was_public, old_obj.public = old_obj.public, True
        try:
            found = list(griffe.find_breaking_changes(old_box, new_box))
        except Exception:  # noqa: BLE001 - one odd object must not lose the rest
            continue
        finally:
            old_obj.public = was_public
        for breakage in found:
            # Only arguments: a method removed from such a class would mostly
            # be matched by its name alone, on objects of any other class.
            if not breakage.kind.name.startswith("PARAMETER_"):
                continue
            try:
                rest = _member_name(breakage.obj, new_obj)
            except Exception:  # noqa: BLE001
                continue
            paths = [f"{name}.{rest}" if rest else name for name in names]
            if not _is_private_path(paths[0]):
                yield breakage, paths[0], paths


def _compare_module(old_root: Any, new_root: Any) -> list[dict[str, Any]]:
    """List every change between two versions of one top-level module as plain dicts."""
    aliases = _alias_map(old_root)
    new_index = _name_index(new_root)
    defined = _defined_names(new_root)
    changes: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    lost_members: list[dict[str, Any]] = []
    # Added last: one package can have thousands, and they must not push
    # removed names out of the capped list.
    from_private: list[dict[str, Any]] = []

    for breakage, path, offered in _breakages(old_root, new_root):
        kind = breakage.kind.name
        if kind not in SEVERITY:
            continue
        change: dict[str, Any] = {"kind": kind, "severity": SEVERITY[kind]}
        if kind.startswith("PARAMETER_"):
            old_func = _lookup(old_root, path)
            new_func = _lookup(new_root, path)
            check = _call_check(kind, breakage.old_value, breakage.new_value, old_func, new_func)
            target = _call_target(path, old_func if old_func is not None else new_func)
            if _is_private_path(target):
                continue
            change.update(
                symbol=target,
                object_kind="function",
                call_check=check,
                description=_describe(kind, target, check),
                public_paths=(
                    [_call_target(p, None) for p in offered] if offered else _public_paths(target, aliases)
                ),
            )
            key = (kind, target, check["param"])
        else:
            change.update(
                symbol=path,
                object_kind=_kind_name(breakage.obj),
                description=_describe(kind, path, None),
                public_paths=_public_paths(path, aliases),
            )
            if kind == "OBJECT_REMOVED":
                # Public names that still work in the new version are not
                # breaks: numpy.sum still resolves after numpy moved
                # numpy.core.fromnumeric to numpy._core. Names still handed
                # out by a module-level __getattr__ shim, or re-exported from
                # a "deprecated" module, are kept apart as deprecations
                # ("shim_paths").
                still, shim, gone = [], [], []
                for public in change["public_paths"]:
                    if _resolves(new_root, public):
                        # pydantic 2 still exports validator, but from
                        # pydantic.deprecated: importable, yet deprecated.
                        (shim if _points_into_deprecated(new_root, public) else still).append(public)
                    elif _served_by_getattr(new_root, public, defined):
                        shim.append(public)
                    else:
                        gone.append(public)
                if not gone and not shim and change["public_paths"]:
                    continue
                change["public_paths"] = gone
                if not gone:
                    change.update(
                        kind="OBJECT_MOVED",
                        severity="low",
                        description=(
                            f"{path} moved inside the package; its old import path still works, but only "
                            f"through a compatibility or deprecated module, so it may warn"
                        ),
                    )
                if shim:
                    change["shim_paths"] = shim
                if still:
                    change["still_importable_as"] = still[:MAX_PUBLIC_PATHS]
                try:
                    change["in_class"] = bool(breakage.obj.parent.is_class)
                except Exception:  # noqa: BLE001
                    change["in_class"] = False
                replacement, reason = _hint_for_removed(path, old_root, new_root, new_index)
                if replacement:
                    change["replacement"] = replacement
                    change["hint"] = reason
            if kind == "CLASS_REMOVED_BASE" and len(lost_members) < MAX_INHERITED_LOSSES:
                old_cls = _lookup(old_root, path)
                if old_cls is not None:
                    for name in _lost_inherited_members(path, list(breakage.old_value or []), old_root, new_root):
                        try:
                            if name in old_cls.members:
                                continue  # its own member; griffe compares it directly
                        except Exception:  # noqa: BLE001
                            continue
                        member = f"{path}.{name}"
                        lost_members.append(
                            {
                                "kind": "OBJECT_REMOVED",
                                "severity": "high",
                                "symbol": member,
                                "object_kind": "attribute",
                                "in_class": True,
                                "description": (
                                    f"{member} is gone: {path} got it from a parent class it no longer has"
                                ),
                                "public_paths": _public_paths(member, aliases),
                            }
                        )
            key = (kind, path, "")
        if key in seen:
            continue
        seen.add(key)
        (from_private if offered else changes).append(change)
        if len(changes) >= MAX_CHANGES:
            return changes

    removed_symbols = {c["symbol"] for c in changes if c["kind"] == "OBJECT_REMOVED"}
    for change in lost_members:
        if change["symbol"] in removed_symbols or len(changes) >= MAX_CHANGES:
            continue
        removed_symbols.add(change["symbol"])
        changes.append(change)
    for path, now in _removed_aliases(old_root, new_root):
        if path in removed_symbols:
            continue
        change = {
            "kind": "OBJECT_REMOVED",
            "severity": "high",
            "symbol": path,
            "object_kind": "alias",
            "description": (
                f"{path} can no longer be imported from there"
                + (f"; it is still at {now}" if now else "")
            ),
            "public_paths": [path],
        }
        if now:
            change["replacement"] = now
            change["hint"] = "moved"
        changes.append(change)
        if len(changes) >= MAX_CHANGES:
            break
    return changes + from_private[: MAX_CHANGES - len(changes)]


MAX_RETURN_TYPES = 20_000


def _annotation_classes(expr: Any, root: Any, depth: int = 0) -> list[str]:
    """The package classes a return annotation names.

    Handles ``A``, ``A | B``, ``Optional[A]``, ``Union[A, B]``, a generic
    class such as ``ndarray[Any, dtype]`` (gives ndarray) and a type alias
    such as numpy's ``NDArray`` (followed to what it stands for). Other
    shapes, like ``list[A]`` or ``Callable[...]``, give [], because the
    value is then not an A. Each name is resolved to the class's own path
    and kept only when it is a class in this package.
    """
    names: list[Any] = []

    def collect(node: Any) -> None:
        kind = type(node).__name__
        if kind == "ExprName":
            names.append(node)
        elif kind == "ExprBinOp" and getattr(node, "operator", "") == "|":
            collect(node.left)
            collect(node.right)
        elif kind == "ExprSubscript":
            if str(getattr(node, "left", "")).split(".")[-1] in ("Optional", "Union"):
                inner = node.slice
                for element in getattr(inner, "elements", [inner]):
                    collect(element)
            else:
                collect(node.left)

    collect(expr)
    top = root.path.split(".")[0]
    found: list[str] = []
    for name in names:
        try:
            path = name.canonical_path
        except Exception:  # noqa: BLE001
            continue
        if not path or not path.startswith(top + ".") or str(name) == "None":
            continue
        obj = _lookup(root, path)
        try:
            if obj is not None and obj.is_alias:
                obj = obj.final_target
        except Exception:  # noqa: BLE001
            obj = None
        if obj is None:
            continue
        if getattr(obj, "is_attribute", False) and depth < 2 and getattr(obj, "value", None) is not None:
            for cls in _annotation_classes(obj.value, root, depth + 1):
                if cls not in found:
                    found.append(cls)
            continue
        if not getattr(obj, "is_class", False):
            continue
        if obj.path not in found:
            found.append(obj.path)
    return found


def _type_info(root: Any, aliases: dict[str, list[str]]) -> dict[str, Any]:
    """What the code scan needs to follow variables: which package functions return which package classes.

    Returns:
        {"return_types": {function path as users write it: [class paths]},
        "classes": {class path: {"paths": [ways users can name it],
        "members": [its public member names]}}}. Methods are listed under
        each public name of their class, so "pandas.DataFrame.copy" is
        there as well as "pandas.core.frame.DataFrame.copy".
    """
    returns: dict[str, list[str]] = {}
    classes: dict[str, dict[str, Any]] = {}
    class_paths: dict[str, list[str]] = {}

    def paths_of(path: str) -> list[str]:
        if path not in class_paths:
            class_paths[path] = _public_paths(path, aliases) or [path]
        return class_paths[path]

    for member, is_alias in _walk(root):
        if is_alias or len(returns) >= MAX_RETURN_TYPES:
            continue
        try:
            if not member.is_function or _is_private_path(member.path):
                continue
            annotations = [member.returns] if member.returns is not None else []
            annotations += [o.returns for o in (getattr(member, "overloads", None) or []) if o.returns is not None]
            parent = member.parent
        except Exception:  # noqa: BLE001
            continue
        found: list[str] = []
        for annotation in annotations:
            if str(annotation) == "Self" and getattr(parent, "is_class", False):
                candidates = [parent.path]
            else:
                candidates = _annotation_classes(annotation, root)
            for candidate in candidates:
                if candidate not in found:
                    found.append(candidate)
        if not found:
            continue
        if getattr(parent, "is_class", False):
            names = [f"{p}.{member.name}" for p in paths_of(parent.path)]
        else:
            names = _public_paths(member.path, aliases) or [member.path]
        for name in names:
            returns[name] = found
        for cls in found:
            if cls in classes:
                continue
            obj = _lookup(root, cls)
            try:
                members = sorted(n for n in obj.all_members if not n.startswith("_")) if obj is not None else []
            except Exception:  # noqa: BLE001
                members = []
            classes[cls] = {"paths": paths_of(cls), "members": members}
    return {"return_types": returns, "classes": classes}


def compare(request: dict[str, Any]) -> dict[str, Any]:
    """Load both versions of each module and collect the changes; see the module docstring for the request."""
    handler = _CountingHandler()
    logger = logging.getLogger("griffe")
    logger.addHandler(handler)
    logger.setLevel(logging.WARNING)
    logger.propagate = False

    allow_inspection = bool(request.get("allow_inspection"))
    dumps_old = request.get("old_dump") or {}
    dumps_new = request.get("new_dump") or {}
    changes: list[dict[str, Any]] = []
    errors: list[str] = []
    compared: list[str] = []
    type_info: dict[str, Any] = {"return_types": {}, "classes": {}}
    for module in request.get("modules", []):
        try:
            old_root = _from_dump(dumps_old[module]) if module in dumps_old else _load(
                module, request["old_dirs"], allow_inspection
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"could not load {module} from the old version: {type(exc).__name__}: {exc}"[:300])
            continue
        try:
            new_root = _from_dump(dumps_new[module]) if module in dumps_new else _load(
                module, request["new_dirs"], allow_inspection
            )
        except Exception:  # noqa: BLE001
            # The whole top-level module is gone in the new version.
            changes.append(
                {
                    "kind": "OBJECT_REMOVED",
                    "severity": "high",
                    "symbol": module,
                    "object_kind": "module",
                    "description": f"{module} no longer exists in the new version",
                    "public_paths": [module],
                }
            )
            compared.append(module)
            continue
        try:
            changes.extend(_compare_module(old_root, new_root))
            compared.append(module)
            info = _type_info(old_root, _alias_map(old_root))
            type_info["return_types"].update(info["return_types"])
            type_info["classes"].update(info["classes"])
        except Exception as exc:  # noqa: BLE001
            errors.append(f"comparing {module} failed: {type(exc).__name__}: {exc}"[:300])
        if len(changes) >= MAX_CHANGES:
            break

    return {
        "changes": changes[:MAX_CHANGES],
        "truncated": len(changes) >= MAX_CHANGES,
        "compared_modules": compared,
        "type_info": type_info,
        "errors": errors,
        "griffe_warning_count": handler.count,
        "griffe_warning_samples": handler.samples,
    }


def dump(request: dict[str, Any]) -> dict[str, Any]:
    """Load modules with inspection allowed and return each one's griffe JSON."""
    logging.getLogger("griffe").setLevel(logging.ERROR)
    sys.path[:0] = list(request["dirs"])
    out: dict[str, str] = {}
    errors: list[str] = []
    for module in request.get("modules", []):
        try:
            out[module] = _load(module, request["dirs"], True).as_json(full=True)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"could not inspect {module}: {type(exc).__name__}: {exc}"[:300])
    return {"dumps": out, "errors": errors}


def main() -> None:
    request = json.loads(sys.stdin.read())
    action = request.get("action", "compare")
    answer = dump(request) if action == "dump" else compare(request)
    sys.stdout.write(json.dumps(answer))


if __name__ == "__main__":
    main()
