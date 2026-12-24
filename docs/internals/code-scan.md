# The code scan

The scan reads each `.py` file's syntax tree and finds the lines that use an API a rule says has changed. It never imports or runs the code.

| File | Job |
|---|---|
| `versionpilot/analysis/deprecated_api_scanner.py` | `DeprecatedAPIScanner`: matches code against rules and returns findings |
| `versionpilot/analysis/variable_tracking.py` | Works out which class a variable holds, so `df.append(...)` can be matched |

## Rules: what the scan looks for

[The LLM's reading of the release notes](release-notes.md#turning-notes-into-rules-with-the-llm) and [the version comparison](version-comparison.md#from-changes-to-rules) both produce this shape, and `api_diff.merge_rules` joins them:

```python
{
    "pandas": {                                   # the PyPI package name
        "deprecated_symbols": {
            "pandas.DataFrame.append": {          # the name users write
                "replacement": "",                # what to use instead, when known
                "severity": "high",               # high, medium or low
                "note": "...",
                "source": "api_diff",             # changelog, api_diff or changelog+api_diff
                "method": True,                   # only from the comparison: it belongs to a class
                "call_checks": [...],             # only for argument changes: flag calls, not every use
            }
        },
        "type_info": {...},                       # only from the comparison: return types and class members
    }
}
```

- A rule **without** `call_checks` matches every use of the name and of anything under it, so `pkg.old` also matches `pkg.old.attr`.
- A rule **with** `call_checks` matches only the calls that the change affects.
- Rules with no `source` count as `changelog`.
- With no rules, nothing is flagged. Agent reports then say that no rules were found, so an empty result doesn't read as "nothing breaks".

## Findings: what the scan returns

`DeprecatedAPIFinding` has `package`, `symbol`, `file_path`, `line`, `replacement`, `severity`, `note`, `source` and `certainty`. There is at most one finding per name per line.

`certainty` is the important one:

| Value | When |
|---|---|
| `confirmed` | An imported name, or a variable whose class is known |
| `possible` | The class couldn't be worked out and only the method name matches; or the value can be one of several classes that have that name; or the call only relies on a changed default |

Everything downstream should keep the two apart. Reports list possible findings separately, migration plans make code fixes only from confirmed ones, and the MCP server hands possible ones to the editor's AI to check.

## Step by step

1. **Pick the files.** `scan_repository_path` walks the folder and skips code that isn't the project's own: hidden folders, virtual environments, `site-packages`, `node_modules`, build output. A file over 2 MB, unreadable or too deeply nested goes in `skipped_files`, and the scan carries on.
2. **Read and parse.** `scan_python_file` uses the encoding the file declares and replaces bad bytes. `scan_python_source` parses it. A file with a syntax error gives no findings.
3. **Work out what each imported name means** (`_extract_module_bindings`): after `import numpy as np`, `np` is `numpy`; after `from pkg import mod as m`, `m` is `pkg.mod`.
4. **Match names** (`_extract_symbol_uses`):
   - Import lines are matched by their full names. Relative imports (`from .pydantic import validator`) are the project's own modules and are skipped.
   - Dotted names such as `np.float_` are read as `numpy.float_`.
   - After `from django.utils.encoding import force_text`, every line that uses `force_text` is matched too: calls, decorators, subclassing, `isinstance` checks, or passing it as a value. Each of those lines has to be edited.
   - A name the file also assigns, takes as a parameter or defines itself isn't followed (`_followed_bare_names`), since some of its uses may be the local value.
5. **Check calls** for rules with `call_checks`. `_extract_calls` lists each call with its arguments, and `_call_problems` decides if the change breaks it:

   | Check | Breaks when the call |
   |---|---|
   | `removed` | passes the argument, by name or position |
   | `moved`, `keyword_only_now` | passes it by position |
   | `positional_only_now` | passes it by name |
   | `now_required` | doesn't pass it |
   | `default_changed` | doesn't pass it, so relies on the default (always `possible`) |
   | `signature_changed` | is made at all (any other change in how the argument is passed) |

   A call with `*args` or `**kwargs` is flagged for a removed argument it might pass, as `confirmed`, and the note says it couldn't be checked fully. It is not flagged for `now_required` or `default_changed`.
6. **Match methods on variables** (`_method_findings`), using the classes from variable tracking, described next.

## Following variables

`method_uses` in `variable_tracking.py` walks each function in order and keeps a table of which class each variable holds. A class becomes known from:

- **Building it:** `x = pd.DataFrame(...)`. A called name whose last part starts with a capital letter counts as a class.
- **A return type:** `df = pd.read_csv(path)`, when the package's own annotations say what it returns. griffe reads these and passes them as `type_info`.
- **Another variable or method:** `y = x`, and `y = x.method()` when the method's return type is known. A chained call such as `pd.read_csv(p).append(x)` works too, one call deep.
- **An annotation:** `def f(df: pd.DataFrame)` or `x: pd.DataFrame = ...`, including `A | B`, `Optional` and `Union`.

A variable becomes unknown when it is a loop variable, comes from `with ... as`, tuple unpacking or `+=`, or is assigned something that can't be worked out. Branches aren't merged: the last assignment read wins. Uses on `self` and `cls` are skipped.

Then, for `df.append(other)`:

- **Class known:** look for a rule for that class's method. The finding is `confirmed`, unless the variable may hold another class that also has the method.
- **Class unknown:** flag it as `possible`, but only when the file imports the package, the rule is for a method (not an argument change), and the name is distinctive.

A name is distinctive (`is_distinctive_name`) when it has at least 6 characters, doesn't start with `_`, and isn't a name that built-in types or many libraries use (`COMMON_METHOD_NAMES`). So `iteritems` counts, and `append`, `get` and `merge` don't.

## Used by

| Mode | Call |
|---|---|
| Agent | `ToolRegistry.scan_deprecated_apis`, with both kinds of rule merged |
| Basic, local folder with `--api-diff` | `local_scan.compare_outdated_apis`, with comparison rules |
| MCP | `_api_diff_hits` in `tools.py` with comparison rules, and `_server_breakages` with the LLM's rules when `VERSIONPILOT_MCP_JUDGE=server` |

## When something fails

`scan_repository_path` raises `DeprecatedAPIScannerError` when the path isn't a folder, and `scan_python_file` when it can't read the file. In a folder scan, a file that is unreadable, too big or too deeply nested is listed in `skipped_files`. A file with a syntax error gives no findings and isn't listed. In agent mode, a failed scan is recorded as the failed step `deprecated_api_scan`.

## Limits

- Names that come only from `from package import *` aren't found. The `wildcard_import_usage` fixture fails because of this.
- A value passed into a function with no annotation, an attribute of another object, or a loop variable has an unknown class, so a removed method on it is at best `possible`.
- Some packages hide return types in compiled code (numpy's `np.array` among them), so removed methods on numpy arrays are at best `possible`.
- Argument changes on methods are checked only when the class is known.
- Strings, comments and code run through `eval` or `getattr` aren't read.

## Changing this part

| To | Do |
|---|---|
| Match a new kind of name use | `_extract_symbol_uses`, plus a fixture under `eval/fixtures/deprecated_api/`. See [adding a scanner fixture](evaluation.md#adding-a-scanner-fixture) |
| Handle a new kind of argument change | `_call_problems`, and the matching check in the [comparison worker](version-comparison.md#changing-this-part) |
| Recognize a class in more places | `value_types`, `annotation_types` or `statement` in `_Walker`. Update the list in the module's docstring. When unsure, leave the class unknown: a wrong class gives a wrong `confirmed` finding |
| Change which names count as distinctive | `COMMON_METHOD_NAMES` and `MIN_DISTINCTIVE_LENGTH` |

**Tests:** `test_deprecated_api_scanner.py`, `test_deprecated_api_scanner_dynamic.py`, `test_variable_tracking.py`, `test_scan_noise_fixes.py`, and the fixtures through `test_evaluate_scanner.py`.
