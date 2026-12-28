# Comparing the old and new version of a package

Release notes are written by people and often leave things out. So VersionPilot also downloads the version you're on and the version you're moving to, compares their code with [griffe](https://mkdocstrings.github.io/griffe/latest/guide/users/checking/) (the open-source tool behind mkdocstrings), and turns the differences into rules for the [code scan](code-scan.md). No AI is involved, so it works without any key.

| File | Job |
|---|---|
| `versionpilot/analysis/api_diff.py` | Downloads both versions, runs the comparison, turns changes into rules, saves results |
| `versionpilot/analysis/_api_diff_worker.py` | Runs griffe in its own process and lists what changed. The only file that imports griffe |

| Used by | How |
|---|---|
| Agent mode | Each dependency's current and latest version, up to 20 packages a run |
| Basic mode, local folder | With `--api-diff`, each outdated package, up to 20 |
| MCP server | `check_upgrade` returns it in `api_diff` and the lines it breaks in `api_diff_breakages`; `get_breaking_changes` returns it in `api_diff` |

## Step by step

`compare_package_versions(package, from_version, to_version)` is the entry point. It never raises.

1. **Check it can run.** It returns `skipped` when `VERSIONPILOT_API_DIFF=0`, or when the versions can't be read or the new one isn't newer, and `unavailable` when griffe isn't installed.
2. **Look for a saved result** for the same package, two versions, result format and griffe version.
3. **Download both versions** (`fetch_version`) from PyPI into a private cache, `~/.cache/versionpilot/packages` or a folder under `VERSIONPILOT_CACHE_DIR`. `_pick_file` prefers a pure-Python wheel, then a wheel for this machine, then any wheel, then the source archive. Nothing is installed.
4. **Unpack only what's needed** (`_unpack`): `.py` and `.pyi` files, plus compiled modules, which are listed but not opened.
5. **Find the modules to compare** (`top_level_modules`), at most 8. Test, docs and example folders are left out.
6. **Run griffe in a separate process** (`_run_worker`, `python -I`, an empty folder, 3 minutes at most). JSON goes in and comes out, so a huge or odd package can't hang or crash VersionPilot.
7. **Turn changes into rules** (`changes_to_rules`), save the result and return it.

**Result:** `status`, `reason`, `changes` (each with a `description`), `change_count` and `rules`.

| Status | Meaning |
|---|---|
| `ok` | Everything was compared |
| `partial` | Something was left out, and `reason` says what |
| `skipped`, `unavailable` | It didn't run, and `reason` says why |
| `error` | A download or the comparison failed |

## How the worker finds changes

`_compare_module` in `_api_diff_worker.py` starts from `griffe.find_breaking_changes` and then cleans up what griffe reports:

- **Private names are dropped:** any path with a part starting with `_`, and the test folders some packages ship.
- **Private files, public names:** many packages write a function in `pkg/_impl.py` and offer it as `pkg.func`. griffe reports a change there under the private path, or not at all, so `_offered_from_private` finds these functions and classes and reports their changed arguments under the names users import. A name counts as offered when no part of its path starts with `_` and its module's `__all__`, if there is one, lists it.
- **Public paths:** a function defined in `pkg/impl.py` and also exported as `pkg.func` is reported under both names (`_public_paths`, up to 6).
- **Moved, not removed:** a name that can still be imported from the old public place isn't reported (`_resolves`). numpy 2 moved `numpy.core` to `numpy._core`, but `np.sum` still works, so uses of `np.sum` aren't flagged. An old path that still works only through a forwarding module or a `deprecated` module becomes a low-severity deprecation instead of a removal.
- **Hints for removed names** (`_hint_for_removed`, `_removed_aliases`): a hint is always a public name, never a private file. It says "looks renamed" when a new name of the same kind in the same place is similar enough, or "moved" when exactly one other place now has it.
- **A class that lost a parent class:** uses of the class aren't flagged. Only the methods and attributes it got from that parent and no longer has are reported, as removed methods (`_lost_inherited_members`).
- **Type information** (`_type_info`): which functions return which classes, and which members each class has. The scan uses it to follow variables.

| Severity | Changes |
|---|---|
| high | Name removed; argument removed, moved, newly required, or now only by position or only by name |
| medium | A function became a class (or similar); a class lost a parent |
| low | Default value changed; an old path that still works but is deprecated |

## From changes to rules

`changes_to_rules` writes one rule per public name, in the shape described in [Rules](code-scan.md#rules-what-the-scan-looks-for).

- **Removed name:** a rule that matches every use of it.
- **Changed argument:** a rule with `call_checks`, so only the calls it affects are flagged. Removing `color` from `draw(size, color="red")` flags `draw(1, "blue")` and `draw(1, color="blue")`, but not `draw(1)`.
- **Changed default:** kept only when `default_change_matters` says the new value can change behaviour. A new default that is only a placeholder such as `lib.no_default`, the same value written another way, or a change to or from `None` doesn't count. What's left is low severity and gives `possible` findings.

`merge_rules(changelog_rules, api_rules)` joins these with the rules from the [release notes](release-notes.md). When both name the same thing:

- `source` becomes `changelog+api_diff`
- the release notes' replacement and note win, and an empty one is filled in from the comparison
- the higher severity wins
- `call_checks` are dropped, so the rule matches every use of the name

## Safety

- Only `files.pythonhosted.org` over https, and the file must match PyPI's sha256.
- At most 80 MB per archive, 400 MB unpacked and 40,000 files. Paths that try to leave the folder are refused (`_safe_member`).
- No package code runs. The one exception is `VERSIONPILOT_API_DIFF_INSPECT=1`, which lets griffe import a package to read its compiled modules. It's off by default, uses a separate process per version, and has a time limit.

## Limits

- **Compiled modules** (`.so`, `.pyd`) with no type stubs can't be read, so the result is `partial` and names them. Compiled modules whose own name starts with `_` aren't mentioned.
- **Methods removed from a class written in a private file** aren't reported, only its changed arguments are. Most uses of such a method could only be matched by name, and trying it on the benchmark gave false alarms and nothing else.
- **Names passed on from another package** aren't checked. Flask 1 let you write `from flask import Markup`, which it only imported from jinja2; its removal in Flask 3 isn't reported.
- **A whole private module offered under a public name** (`from . import _impl as api`) isn't compared, only functions and classes are. Neither is code in a second top-level package with a private name: `pytest` keeps nearly everything in `_pytest`.
- **Return types of functions in private files** aren't collected, so the scan can't follow a variable that holds what such a function returns.
- **Names created at runtime**, for example by a module-level `__getattr__`, aren't visible. So removals of names an old version only served that way, such as `np.float` in numpy 1.24, are missed.
- **APIs that still exist but warn** (`np.row_stack` in numpy 2.0, SQLAlchemy's `Query.get()`) look unchanged. Only the release notes can catch them.
- **Behaviour changes** with the same name and arguments can't be seen.

## Changing this part

| To | Do |
|---|---|
| Report a new kind of change | Find it in `_compare_module` and give it a severity in `SEVERITY`, make the rule in `changes_to_rules`, then **bump `RESULT_FORMAT`** in `api_diff.py`. Otherwise old saved comparisons are reused and the change seems to do nothing |
| Add a new argument check | Write it in `_call_check` (worker) and handle it in `_call_problems` ([scanner](code-scan.md)). Bump `RESULT_FORMAT` |
| Quiet a false alarm | First see whether it's the change that is wrong (worker) or the match (scanner) |

When you try a change on a GitHub URL, use `--mode agent --force`: basic mode doesn't compare versions there, and whole reports are also reused.

**Tests:** `test_api_diff.py` (download, unpack, comparison), `test_api_diff_private_files.py` (private files, public names), `test_scan_noise_fixes.py` (moved names, defaults, lost parents), `test_api_diff_integration.py` (all three modes). `tests/conftest.py` turns the comparison off for every other test; a test that needs it sets `VERSIONPILOT_API_DIFF=1` and serves small fake packages.
