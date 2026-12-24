# How VersionPilot finds breaking changes

The details behind each step. The [README](../README.md) has the overview.

## How release notes are read

VersionPilot reads the notes for every release an upgrade crosses, not just the newest one. For a dependency pinned at `pydantic==1.10.13`, it collects the notes for every release from 1.10.14 up to the latest (or up to the target version you ask for in MCP mode), so a jump like 1.10 to 2.0 includes the releases in between.

- **Sources, in order:** GitHub releases (up to 10 pages of 100), then changelog files such as `CHANGELOG`, `HISTORY` or `NEWS` (linked from PyPI or found in the repo), then a changelog link on another site, then version sections in the PyPI description. Each source only fills versions that are still missing.
- **Version rules:** a range such as `>=1.10,<2` starts from its lowest allowed version. Package names are normalized the PyPI way, so `Typing_Extensions` and `typing-extensions` are the same package.
- **Coverage:** each result lists the releases in the range, which ones had no notes (`versions_without_notes`) and which were left out to keep the notes short (`versions_truncated`).
- **Breaking changes:** lines starting with `Breaking:` or `BREAKING CHANGE`, `feat!:`-style commits, and bullets under "Breaking changes" or "Deprecations" headings are all picked up by a plain pattern match. Deprecations become migration steps.
- **Reading them with AI:** with a key, the notes go to the model in parts of about 6,500 characters, at most 8 parts per package (when there are more, the parts with the most words like "removed" or "deprecated" are picked). The model turns each part into rules (old name, replacement, severity, note), and the rules from all parts are merged into one per name. The result has a status: `ok`, or `partial` when some parts weren't read or an answer came back cut short, with a warning saying which.
- **Without a key:** the pattern-matched lines are only hints. In the MCP server they mark the usage lines that name an API from a breaking-change or deprecation line (`mentioned_in_notes`), so the judge looks at those first. They never become file-and-line findings on their own, because on the benchmark they added false alarms and caught nothing the code comparison missed. Agent-mode reports still quote the breaking-change lines themselves as evidence.

## Comparing old and new code

Release notes are written by people and often leave things out. So VersionPilot also downloads the version you're on and the version you're moving to, and compares their code directly with [griffe](https://mkdocstrings.github.io/griffe/latest/guide/users/checking/), the open-source tool behind mkdocstrings. No AI is involved, so this works without any key.

- **What it finds:** functions, classes and other names that were removed; names that look renamed (a similar new name in the same place) or moved (no longer importable from the old place, with where they are now); and changed arguments (removed, moved, newly required, now keyword-only, or a changed default).
- **Only calls that really break:** for an argument change, the code scan flags a call only when that call is affected. Removing `color` from `draw(size, color="red")` flags `draw(1, "blue")` and `draw(1, color="blue")`, but not `draw(1)`.
- **Changed defaults:** flagged only on calls that leave the argument out, and only when the new default can change what the call does. A new default that is a placeholder such as `lib.no_default` or `_NoArg.NO_ARG` (how libraries mark an argument as deprecated), the same value written another way, or a change to or from `None` (which usually means "work it out at run time", as with pandas 2's `copy=None`) doesn't count. What's left, like `False` to `True`, or a placeholder giving way to a real value when a deprecation ends, is reported as low severity and `possible`, since whether it matters depends on what the code does next.
- **Moved, not removed:** a name that moved inside the package but can still be imported from the old public place isn't flagged. numpy 2 moved `numpy.core` to `numpy._core`, but `np.sum` and `np.linalg.norm` still work, so they aren't reported. An old path that still works only through a forwarding module (a module-level `__getattr__`, as in numpy 2's `numpy/core/*.py`) is a low-severity deprecation instead of a removal.
- **A class that lost a parent class:** uses of the class aren't flagged. Only the methods and attributes the class got from that parent and no longer has are reported, as removed methods, and argument checks on the class still run. The change itself stays in the report's evidence list.
- **Not flagged:** private names (starting with `_`) and the test folders some packages ship.
- **Where findings come from:** every finding says its `source`: `changelog` (the LLM read it in the release notes), `api_diff` (the code comparison found it) or `changelog+api_diff` (both). When both name the same thing, the release notes' replacement and note are kept. Agent-mode reports show the source on each key finding and count findings by source under `data_quality`.
- **Where it runs:** agent mode compares each dependency's current and latest version (up to 20 packages a run). Basic mode does it for a local folder with `--api-diff`. In the MCP server, `check_upgrade` returns the result in `api_diff` and the lines it breaks in `api_diff_breakages`, and `get_breaking_changes` returns it in `api_diff`.

How it stays safe and bounded:

- Both versions are downloaded from PyPI into a private cache (`~/.cache/versionpilot/packages`, or `VERSIONPILOT_CACHE_DIR`). Nothing is installed into your environment and no package code is run. Only files from `files.pythonhosted.org` are used, their checksum must match PyPI's, and only `.py` and `.pyi` files are unpacked, within size limits.
- griffe runs in a separate Python process with a time limit (3 minutes), so a huge or odd package can't hang VersionPilot. A finished comparison is saved, so asking about the same two versions again is instant.
- Each run reports a status: `ok`, `partial` (something was left out, and `reason` says what), `skipped`, `unavailable` (griffe isn't installed) or `error`.

Limits:

- Compiled modules (`.so`/`.pyd`) with no type stubs can't be read without running them, so the result is `partial` and names them. Setting `VERSIONPILOT_API_DIFF_INSPECT=1` lets griffe import them to read them. That runs the package's own code, so it happens in a separate process per version with a time limit, and it's off by default.
- Names a package creates at runtime (for example through a module-level `__getattr__`, or imports inside `if` blocks) aren't visible to the comparison. So removals of names an old version only served that way, such as `np.float` in numpy 1.24 or `pd.Int64Index`, are missed.
- APIs that still exist but warn when used (`np.row_stack` in numpy 2.0, SQLAlchemy's `Query.get()`) look unchanged to the comparison; only the release notes can catch them.
- Variables are only followed in simple cases. A value passed into a function with no annotation, an attribute of another object, or a loop variable has an unknown class, so a removed method on it is only reported as `possible`, and only when its name is distinctive. Some packages hide return types in compiled code (numpy's `np.array` among them), so removed methods on numpy arrays are at best `possible`.

Set `VERSIONPILOT_API_DIFF=0` to turn the comparison off.

## How the code scan works

The scan reads each `.py` file's syntax tree (it never imports or runs the code) and matches what the code uses against the rules from the release notes and the code comparison.

- **Imports:** `import x`, `import x.y as z` and `from x import y` are matched by their full names, so a removed module or name is flagged on its import line. Relative imports (`from .pydantic import validator`) are the project's own modules and are skipped.
- **Every later use of an imported name:** after `from django.utils.encoding import force_text`, every line that uses `force_text` is flagged too: calls, decorators (`@validator(...)`), subclassing, `isinstance` checks, attribute access and passing it as a value. Each line is one finding (the import line and each use line), since each one has to be edited, and the same name is never reported twice on one line. A name the file also assigns, takes as a parameter or defines itself isn't followed, since some of its uses may be the local value.
- **Dotted names:** `np.float_` and `mod.old_func()` are read with the real module name (`numpy.float_`).
- **Methods called on variables:** the scan follows simple variables, so `df = pd.read_csv(path)` then `df.append(other)` is matched against `pandas.DataFrame.append`. It works out a variable's class from a class being built (`pd.DataFrame(...)`), from the package's own return types (which griffe reads, for example `read_csv` returns a DataFrame), from `y = x` and `y = x.method()`, and from annotations such as `def f(df: pd.DataFrame)`. This works for release-note rules too.
- **Confirmed or possible:** every finding is marked `confirmed` (an imported name, or a variable whose class is known) or `possible`. A finding is `possible` when the object's class couldn't be worked out but the method name matches one that was removed, as in `rows = load_rows(); rows.iteritems()`. That only happens for distinctive names: at least 6 characters and not a name that built-in types use (`append`, `get`, `copy`, `items` and so on) or that many libraries use (`head`, `merge`, `apply` and similar), and only when the file imports the package. It's also `possible` when a value can be one of several classes and more than one of them has that name, and when a call only relies on a changed default. Reports list possible findings separately (`possible_findings`), and migration plans only use confirmed ones. In the MCP server, `check_upgrade` puts possible lines in `evidence.possible_breakages`, with the code around them, for your coding agent's AI to confirm by reading the code.

## Known Limitations

- `dependency_parser` discovers nested `requirements.txt` and `pyproject.toml` files, but does not yet parse `setup.py`, `setup.cfg`, `Pipfile`, lockfiles, or non-Python manifests.
- An unpinned dependency (or a rule with no lower bound, such as `<3`) has no starting version, so only the latest release's notes are read.
- Very long ranges are trimmed to about 30,000 characters of notes; the trimmed releases are listed in `versions_truncated`.
- Auto-clone uses `--depth=1` (sufficient for AST scanning, no full git history).
- Deprecated API scanning does not resolve symbols introduced only through wildcard imports such as `from package import *`. Methods on variables are followed only in simple cases (see [How the code scan works](#how-the-code-scan-works)); removed methods on numpy arrays are only reported as `possible`.
- Behaviour changes are out of scope: when a name keeps working but does something different (a pydantic 2 `Optional[X]` field with no default becoming required, a changed default the code relies on), VersionPilot doesn't flag it, apart from changed defaults marked `possible`.
- Changes described only in the release notes, such as SQLAlchemy 2.0's `select([...])` call shape or marshmallow 4's "don't use `fields.Field()` directly", need the AI step: the no-key mode can't see them.
- The old-vs-new code comparison can't see inside compiled modules without type stubs (unless `VERSIONPILOT_API_DIFF_INSPECT=1`), or names a package creates at runtime.
- GitHub releases are read up to 10 pages (1,000 releases); older ones come from changelog files or PyPI when those have them.
- A local folder runs in basic mode only; agent mode needs a GitHub URL.
- npm / non-Python ecosystems not yet supported.

## Fixture evaluation

```bash
# Batch runner: pass a text file with one GitHub repository URL per line
python -m eval.run_eval --repos-file my_repos.txt --output eval/eval_report.json
```

The focused portfolio evaluation plan is documented in
[docs/EVALUATION_PLAN.md](EVALUATION_PLAN.md). It measures:

- Deprecated API scanner precision, recall, F1, and source-line accuracy
- Rules extraction quality across repeated live LLM runs
- Scoring behavioral correctness
- Controlled migration outcomes
- Post-migration test success on controlled fixes
- Reliability under simulated API and LLM failures

The completed baseline is published in [eval/EVAL_REPORT.md](../eval/EVAL_REPORT.md):

| Evaluation | Result |
|---|---:|
| Deprecated API scanner fixtures | 29 / 30 fixtures passed |
| Rules extraction fixtures | 48 / 48 live runs passed |
| Scoring behavior checks | 15 / 15 checks passed |
| Controlled migration cases | 3 / 3 cases passed |
| Post-migration tests | 3 / 3 tests passed |
| Reliability scenarios | 10 / 10 scenarios passed |

## MLOps Baseline

The current approved system baseline is recorded in
[config/model_registry.json](../config/model_registry.json). The model card is in
[MODEL_CARD.md](../MODEL_CARD.md).

Run the promotion gate before approving changes to prompts, scoring weights,
model configuration, or evaluation behavior:

```bash
python -m pipelines.promote_model
```

The gate validates the registry, checks the current evaluation artifacts, and
runs focused evaluation unit tests.

## Project Structure

```
app/
├── core/               V1 pipeline foundations
│   ├── pipeline.py         orchestrates GitHub → deps → freshness → OSV → score
│   ├── risk_scoring.py     weighted scoring (activity 30% / deps 40% / security 30%)
│   ├── models.py           frozen dataclasses (RepoMetrics, DependencyMetrics, etc.)
│   ├── github_client.py    GitHub API calls
│   ├── dependency_parser.py  nested requirements.txt / pyproject.toml parser
│   ├── dependency_freshness.py  version-aware outdated detection
│   ├── local_project.py    finds and reads dependency files in a local folder
│   ├── vulnerability_scanner.py  OSV batch security scan
│   └── retry.py            exponential backoff with jitter
├── analysis/           Phase 2 differentiator tools
│   ├── deprecated_api_scanner.py  AST scanner for deprecated symbols and broken calls
│   ├── api_diff.py                compares a package's old and new versions with griffe
│   ├── _api_diff_worker.py        runs griffe in its own process with a time limit
│   ├── variable_tracking.py       follows simple variables so df.append(...) can be matched
│   ├── changelog_analyzer.py      regex parser for breaking changes
│   ├── release_notes_fetcher.py   release notes for every version in an upgrade range
│   └── migration_planner.py       ordered migration steps from findings
├── agents/             LangGraph multi-agent system
│   ├── graph.py             StateGraph + conditional edges + run_graph()
│   ├── state.py             VersionPilotState TypedDict
│   ├── evidence_node.py
│   ├── scoring_node.py
│   ├── critic_node.py
│   ├── recovery_node.py
│   ├── report_node.py
│   ├── migration_filter.py  dedupes and confirms migration recommendations
│   └── llm_client.py        LLM client for OpenAI or Anthropic
├── tools/              LangGraph tool wrappers
│   ├── tool_registry.py     wraps all modules as callable tools + clone_repo
│   └── rules_extractor.py   LLM extracts deprecation rules from release notes
├── mcp_server/         read-only MCP server (versionpilot-mcp)
│   ├── server.py            stdio server, tool and prompt registration
│   ├── tools.py             the five MCP tools (no AI key needed)
│   ├── judging.py           evidence pack, who judges, sampling requests and reply checks
│   ├── sampling.py          asks the editor's own model through MCP sampling
│   └── project.py           safe project-path and file resolution, usage sites
├── prompts.py          every LLM prompt and judging instruction, with PROMPTS_VERSION
├── breakage_schema.py  the shared breakage answer shape and its checks
├── local_scan.py       local-folder analysis (versionpilot with a folder target)
└── main.py             CLI entry point (versionpilot)

config/
  scoring_v1.yaml       scoring weights and thresholds (bundled into the package)
  model_registry.json   approved baseline registry

eval/
  run_eval.py             batch evaluation runner
  evaluate_*.py           focused evaluations (scanner, rules, scoring, migrations, reliability, groundedness)
  fixtures/               evaluation fixtures
  agent_runs/             saved agent-mode reports
  EVAL_REPORT.md          published evaluation results

docs/
  EVALUATION_PLAN.md      evaluation methodology

pipelines/
  promote_model.py         promotion gate for baseline approval

tests/
  unit/  integration/  behavioral/
```
