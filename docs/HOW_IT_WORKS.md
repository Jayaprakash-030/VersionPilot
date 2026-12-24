# How VersionPilot works

The details behind each step. The [README](../README.md) has the overview, [AGENTS.md](../AGENTS.md) the short map of the code, and [DECISIONS.md](DECISIONS.md) the reasons behind the design.

**Finding what breaks**
- [How release notes are read](#how-release-notes-are-read)
- [Comparing old and new code](#comparing-old-and-new-code)
- [How the code scan works](#how-the-code-scan-works)
- [Rules and findings: the shared data](#rules-and-findings-the-shared-data)

**The modes**
- [Scores and risk](#scores-and-risk)
- [Agent mode](#agent-mode)
- [The MCP server](#the-mcp-server)

**Limits, evaluation and files**
- [Known Limitations](#known-limitations)
- [Fixture evaluation](#fixture-evaluation)
- [MLOps Baseline](#mlops-baseline)
- [Project Structure](#project-structure)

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

## Rules and findings: the shared data

Everything that finds breaking lines passes through two shapes.

**Rules** are what the scanner looks for. `RulesExtractor.build_rules_dict` and `api_diff.compare_package_versions` both produce this shape, and `api_diff.merge_rules` joins them:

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

- A rule with `call_checks` matches only calls that the change breaks. A rule without it matches every use of the name, and of anything under it (`pkg.old` also matches `pkg.old.attr`).
- `merge_rules` keeps one rule per name. When both sources have it, the release notes' replacement and note win (an empty one is filled from the comparison), the higher severity wins, and `call_checks` are dropped, so the rule matches every use of the name.
- Empty rules mean nothing is flagged. Reports then say that no rules were found, so an empty result doesn't read as "nothing breaks".

**Findings** are `DeprecatedAPIFinding` records: `package`, `symbol`, `file_path`, `line`, `replacement`, `severity`, `note`, `source` and `certainty` (`confirmed` or `possible`). There is at most one finding per name per line.

In the MCP server, a finding that a model judged has a different shape, a **breakage** (`app/breakage_schema.py`): `file`, `line`, `old_api`, `reason`, `release_note_line`, `replacement` and `confidence`.

## Scores and risk

The health score measures how well kept the dependencies are. It is separate from the code scan: breaking lines don't change it. The part scores are worked out in `app/core/pipeline.py`, the weighted total and risk cut-offs in `app/core/risk_scoring.py`, and the weights are in `config/scoring_v1.yaml`.

| Part | Weight | How it is scored, from 100 |
|---|---:|---|
| Activity | 30% | Minus 1 per day since the last push (at most 100), 0.2 per day since the last release (at most 24) and 2 per open issue (at most 40), plus up to 15 for the share of issues closed |
| Dependencies | 40% | Minus the percentage that are outdated. By default only a major version behind counts (`include_gap_levels`) |
| Security | 30% | Minus 40 per critical, 20 per high, 8 per medium and 2 per low vulnerability |

- **Risk:** 75 or more is `Low`, 50 or more is `Medium`, below that is `High`. Any critical or high vulnerability makes it at least `Medium`. If a key lookup failed (GitHub, dependency files, PyPI or OSV), it is `Unknown`.
- **Data completeness** starts at 1.0 and loses the weight of each failed lookup. **Confidence** is 0.1 below it, and at most 0.5 when the risk is `Unknown`.
- **Local folders** have no GitHub activity, so the other two weights are scaled up to fill 100%.
- **Failures:** each failed step is listed in `failed_steps` with its message in `failed_reasons`, and the run carries on.
- **Reused reports:** a GitHub run saves its report in `artifacts/`. The next run reuses it only when the link, mode, local copy, config contents and LLM all match and no step had failed (`build_cache_key` and `load_cached_report` in `app/main.py`). `--force` skips this. Local runs always recompute.

`GITHUB_TOKEN` is sent when reading dependency files and release notes. The activity lookup (`app/core/github_client.py`) doesn't send it yet, so that one step stays on GitHub's 60-requests-an-hour limit.

## Agent mode

`app/agents/graph.py` wires five steps into a LangGraph graph. Each step reads the shared state (`VersionPilotState` in `app/agents/state.py`) and returns only the keys it changed.

```
evidence ──► scoring ──► critic ──► report
   ▲                        │
   └─────── recovery ◄──────┘   only when a retry could help, at most twice
```

1. **Evidence** (`evidence_node.py`) does all the collecting, through `ToolRegistry`:
   - the same GitHub, PyPI and OSV checks as basic mode
   - for each dependency: release notes, the old-vs-new comparison (up to 20 packages), rules from the notes (LLM), and pattern-matched breaking changes
   - a shallow clone of the repo, unless `--repo-path` was given, deleted after the scan
   - the code scan with both kinds of rule merged, then a migration plan. With an LLM key, a filter drops noisy steps that were only pattern-matched; it can't add or rewrite any

   Each tool leaves a `provenance` record with its status, so the report can say what it is based on.
2. **Scoring** (`scoring_node.py`) applies the formulas above, then subtracts any recovery penalty from the confidence. No LLM.
3. **Critic** (`critic_node.py`) looks for results that contradict themselves, using three fixed checks that always run: a score above 80 when a lookup failed, a perfect dependency score when the dependency files couldn't be read, and `Low` risk with a critical or high vulnerability. With a key, the LLM is asked too, and it can add a failure but not overrule a fixed check.
4. **Recovery** (`recovery_node.py`) clears the failure records, takes 0.2 off the confidence and goes back to evidence. `should_retry_or_report` only sends a run here when the critic failed it and at least one lookup failed on a passing network problem (a timeout, a dropped connection, a rate limit or a server error). A bad URL or a missing repository goes straight to the report.
5. **Report** (`report_node.py`) builds a complete report from the state with no LLM. With a key, the LLM's summary, findings and steps replace the template's one field at a time, and only when they match the evidence. Score, risk, security counts and data quality always come from the state. If the critic never passed, the risk reads `Unverified`. If a key lookup failed, the health score is left out.

For example, a repository that doesn't exist goes evidence, scoring, critic, report, with no retry: the per-dependency work, the clone and the scan are skipped, the empty data scores above 80, the critic fails it, and the report reads `Unverified` with no health score.

If the graph itself fails, the CLI runs basic mode instead and marks the report with `agent_fallback`.

**LLM calls** all go through `LLMClient` in `app/agents/llm_client.py`, which picks the provider, retries, counts tokens and estimates cost. Each call is marked for LangSmith tracing. Four steps use it: the rules extractor, the migration filter, the critic and the report.

## The MCP server

`app/mcp_server/server.py` registers the five functions in `tools.py` as read-only tools and one prompt. Each tool returns a plain dict with a `status`; on `error` it also gives a `next_step` hint. How to set it up and what each tool does is in [USAGE.md](USAGE.md#mcp-server-claude-code-and-cursor).

It differs from the CLI in one main way: **VersionPilot gathers the evidence and the editor's own AI decides what breaks.** So it needs no key, and it doesn't use the agent graph.

What `check_upgrade` does:

1. Reads the project's pinned version and fetches the release notes from there to the target version.
2. Pulls the breaking and deprecation lines out of the notes by pattern, and the API names those lines mention.
3. Lists every line of the project that imports or uses the package, and marks the ones that use a named API (`mentioned_in_notes`).
4. Compares the two versions' code and scans the project with those rules. Confirmed lines go in `api_diff_breakages`, possible ones in `evidence.possible_breakages`.
5. Returns it all with instructions, the answer shape and an upgrade risk worked out by plain code (`judging.upgrade_risk`).

Who fills in `breakages` depends on `VERSIONPILOT_MCP_JUDGE`:

| Value | What happens | `judged_by` |
|---|---|---|
| `auto` (default) | If the editor supports MCP sampling, `sampling.py` sends the evidence to the editor's model and checks the answer. Otherwise the evidence goes back as it is | `client_model` or `calling_agent` |
| `agent` | The evidence always goes back for the calling agent to judge | `calling_agent` |
| `server` | VersionPilot's own LLM key extracts rules from the notes, and the code scan finds the lines | `server_llm`, or `calling_agent` when that finds nothing |

- **Checking answers:** `validate_breakages` keeps a finding only when it is well formed, points at a line that was in the evidence, and quotes a release-note line (or comparison line) that is really there. Dropped findings are listed with the reason. If a model named breakages and all of them were dropped, the result goes back to the calling agent, because an empty list would read as "nothing breaks".
- **Limits:** replies are cut to 100 KB (`fit_reply`), and `reply_truncated` says what was left out.
- **Safety:** file paths must stay inside the project folder (`project.py`). Fields holding text from release notes or code are named in `untrusted_fields`.
- `tools.py` doesn't import the MCP SDK, so the tools can be tested and called without the `mcp` extra.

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
runs focused evaluation unit tests. The artifacts (`eval/*_report.json`) are
git-ignored, so in a fresh clone the gate fails until you create them with the
`--output` commands in [EVAL_REPORT.md](../eval/EVAL_REPORT.md). The rules
extraction and migration ones need an LLM key.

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
│   ├── http.py             the User-Agent sent with every request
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
  benchmark/              43 real upgrades with the lines each project changed
  EVAL_REPORT.md          published evaluation results

docs/
  HOW_IT_WORKS.md         this file
  USAGE.md                setup, keys, options and MCP tools
  DECISIONS.md            design choices and the reasons for them
  EVALUATION_PLAN.md      evaluation methodology

pipelines/
  promote_model.py         promotion gate for baseline approval

tests/
  unit/  integration/  behavioral/
```
