# VersionPilot: guide for coding agents

VersionPilot tells a Python developer which lines of their code will break when they upgrade a dependency, before they upgrade. It reads the release notes, compares the old and new versions of the package's code, and scans the project for lines that use what changed.

Read this file first. It covers what is built, how each part works and where it lives. For the details of one part, open its page in [docs/internals/](docs/internals/) instead of reading all of its code. Nearly every function also has a docstring that says what it does and returns.

## The main flow

Two sources each produce **rules** (old name, replacement, severity, note), and the scanner looks for those names in the project's code. The matches are **findings** (file, line, certainty).

```
release notes ── release_notes_fetcher ── rules_extractor (LLM) ──┐
                                                                  ├─ merge_rules ─ DeprecatedAPIScanner ─ findings (file, line, fix)
old + new package code ── api_diff + _api_diff_worker (griffe) ───┘
```

The comparison needs no AI key; the release-note rules do. Not every mode uses both:

| Mode | Starts at | Goes through |
|---|---|---|
| Basic, GitHub URL | `versionpilot/main.py` | `core/pipeline.run_pipeline`: health score only, no code scan |
| Basic, local folder | `versionpilot/main.py` | `local_scan.analyze_local_project`: health score; with `--api-diff`, a scan with the comparison's rules |
| Agent (`--mode agent`, GitHub URL only) | `versionpilot/main.py` | `agents/graph.run_graph`: evidence (scans with both kinds of rule), scoring, critic, then report, or recovery and back to evidence |
| MCP server (`versionpilot-mcp`) | `versionpilot/mcp_server/server.py` | `mcp_server/tools.py`: scans with the comparison's rules and returns the release notes as evidence for the editor's own AI to judge |

## What is implemented

### Release notes for every version in between
`versionpilot/analysis/release_notes_fetcher.py`, `changelog_analyzer.py`

- `fetch_release_notes_for_range` collects notes for each release from the pinned version to the target: GitHub releases, then changelog files, then a changelog link on another site, then the PyPI description. Each source only fills versions still missing.
- The text is capped at about 30,000 characters, keeping versions that mention breaking changes first. The result lists versions with no notes and versions left out.
- `ChangelogAnalyzer` marks breaking-change and deprecation lines by pattern. These are hints, never file-and-line findings.

Details: [release-notes.md](docs/internals/release-notes.md)

### Rules from the notes, with an LLM
`versionpilot/tools/rules_extractor.py`

- `RulesExtractor.build_rules_dict` sends the notes in parts of 6,500 characters (at most 8) and gets back a JSON list of old names with replacement, severity and note.
- A cut-off answer keeps its complete rules, and the status becomes `partial`. With no key the status is `unavailable` and the run goes on.

Details: [release-notes.md](docs/internals/release-notes.md#turning-notes-into-rules-with-the-llm)

### Comparison of the old and new code, without AI
`versionpilot/analysis/api_diff.py`, `_api_diff_worker.py`

- `compare_package_versions` downloads both versions from PyPI into a private cache, unpacks only the Python files, and runs griffe on them in a separate process with a time limit. Nothing is installed or run.
- It finds removed, renamed and moved names, changed arguments and changed defaults, and leaves out changes that don't affect callers, such as a moved name that can still be imported from the old place. Changed arguments of functions and classes written in a private file are reported under the public names they are imported by.
- `changes_to_rules` turns changes into rules. Argument changes become `call_checks`, so only the calls they affect are flagged. `merge_rules` joins them with the release-note rules. Finished comparisons are saved and reused.

Details: [version-comparison.md](docs/internals/version-comparison.md)

### The code scan
`versionpilot/analysis/deprecated_api_scanner.py`

- `DeprecatedAPIScanner` parses each `.py` file and matches import lines, dotted names (`np.float_`) and every later use of an imported name against the rules.
- For argument changes, `_call_problems` checks each call's arguments.
- Every finding is `confirmed` (the code clearly uses that API) or `possible` (only the method name matches, or the call relies on a changed default).

Details: [code-scan.md](docs/internals/code-scan.md)

### Following variables
`versionpilot/analysis/variable_tracking.py`

- `method_uses` works out a variable's class from a class being built, a known return type, another variable, or an annotation. So `df = pd.read_csv(p)` then `df.append(x)` matches `pandas.DataFrame.append`.
- When the class is unknown, a removed method is flagged as `possible`, and only if its name is distinctive (`is_distinctive_name`).

Details: [code-scan.md](docs/internals/code-scan.md#following-variables)

### Dependencies, health score and risk
`versionpilot/core/`, `versionpilot/local_scan.py`

- Reads every `requirements.txt` and `pyproject.toml` (Poetry included), checks each package against PyPI for its age and OSV for known vulnerabilities, and reads the repo's activity from GitHub.
- Score: activity 30%, dependencies 40%, security 30%, set in `config/scoring_v1.yaml`. The part scores are in `core/pipeline.py`, the total and risk cut-offs in `core/risk_scoring.py`.
- When a whole lookup fails (GitHub, dependency files, PyPI or OSV), it goes in `failed_steps`, lowers the confidence and makes the risk `Unknown`.

Details: [dependencies-and-scoring.md](docs/internals/dependencies-and-scoring.md)

### Agent mode
`versionpilot/agents/`, `versionpilot/tools/tool_registry.py`, `versionpilot/analysis/migration_planner.py`

- A LangGraph graph: `evidence_node` collects everything, `scoring_node` scores it, `critic_node` checks for contradictions, and `report_node` writes the report. When the critic rejects the result and a lookup failed on a passing network problem, `recovery_node` sends it back to evidence, at most twice.
- `MigrationPlanner` builds ordered steps: fixes from confirmed findings first, then changes to review, then deprecations to plan for. `migration_filter.py` lets the LLM drop noisy review steps.
- The report is complete without an LLM. With one, its text is used one field at a time, and only when it matches the evidence.

Details: [agent-mode.md](docs/internals/agent-mode.md)

### The MCP server
`versionpilot/mcp_server/`, `versionpilot/breakage_schema.py`

- Five read-only tools: `check_upgrade`, `scan_project`, `get_breaking_changes`, `suggest_fix` and `health_report`, plus an `upgrade_plan` prompt.
- `check_upgrade` returns evidence: breaking lines from the notes, the lines that use the package, and the lines the comparison says will break. The editor's AI decides, either from the reply or through MCP sampling (`sampling.py`).
- When a model's answer comes back to VersionPilot, `validate_breakages` keeps it only if it points at a line that was shown and quotes a real release-note line.

Details: [mcp-server.md](docs/internals/mcp-server.md)

### Prompts and the LLM client
`versionpilot/prompts.py`, `versionpilot/agents/llm_client.py`

- Every system prompt, tool description and judging instruction is in one file under `PROMPTS_VERSION`. A test fails when the text changes and the version doesn't.
- `LLMClient` works with OpenAI, Anthropic or Gemini, retries, and counts tokens and cost. Used by the rules extractor, migration filter, critic and report.
- `untrusted_block` marks text written by others as data, not instructions.

Details: [prompts-and-llm.md](docs/internals/prompts-and-llm.md)

### Command line and saved reports
`versionpilot/main.py`

- `main` picks the mode from the target and options and saves a JSON report in `artifacts/`. A GitHub run reuses a saved report for the same link, options, config and LLM, even if the repo or its packages have changed since. `--force` skips that.

Details: [command-line.md](docs/internals/command-line.md)

### Evaluation
`eval/`, `pipelines/promote_model.py`

- Fixture evaluations for the scanner, rules extraction, scoring, migrations, reliability and report grounding; a gate to run before approving a new baseline.
- `eval/benchmark/run_benchmark.py` runs VersionPilot on 43 real upgrades and `score_benchmark.py` compares the findings with the lines each project changed in its own fix. The modes are no AI, AI rules from the notes, and a plain AI model to compare against.

Details: [evaluation.md](docs/internals/evaluation.md)

## Not built yet

Don't assume these exist, and don't describe them as working:

- Names that come only from `from package import *`.
- `setup.py`, `setup.cfg`, `Pipfile`, lockfiles, and any language but Python.
- Migration guides linked from the release notes.
- Agent mode on a local folder; it needs a GitHub URL.
- Behaviour changes where the name and arguments stay the same.
- Methods removed from a class written in a private file (`pkg/_impl.py`), and any change in a second top-level package with a private name (`pytest`'s `_pytest`).
- APIs that still exist but warn when used, unless the release notes are read by an LLM.
- Tracing beyond LangSmith.
- Evaluations of the prompts.
- Benchmark results for the two AI modes. The runner supports them, but only the no-AI mode has been run.
- A release on PyPI; install from GitHub.

## Other docs

| Doc | Open it when |
|---|---|
| [docs/HOW_IT_WORKS.md](docs/HOW_IT_WORKS.md) | You want the short tour, or to see all the pages in one list. |
| [docs/DECISIONS.md](docs/DECISIONS.md) | Something looks odd, redundant or too strict, or you want to add a dependency, a step or a new source of findings. |
| [docs/USAGE.md](docs/USAGE.md) | You need a command, an option, an environment variable or the MCP setup. |
| [docs/EVALUATION_PLAN.md](docs/EVALUATION_PLAN.md), [eval/EVAL_REPORT.md](eval/EVAL_REPORT.md) | You need the reasons behind an evaluation, or its results. |
| [eval/benchmark/README.md](eval/benchmark/README.md), [results/RESULTS.md](eval/benchmark/results/RESULTS.md) | You're running the benchmark on the 43 real upgrades, or need its latest score. |
| [MODEL_CARD.md](MODEL_CARD.md) | You're changing the approved baseline: scoring weights, default model or evaluation thresholds. |

## Where to make a change

| To change | Edit | Also |
|---|---|---|
| What counts as an API change between two versions | `_compare_module` in `analysis/_api_diff_worker.py` (finds it), `changes_to_rules` in `analysis/api_diff.py` (makes the rule) | Bump `RESULT_FORMAT` in `api_diff.py`, or old saved comparisons are reused. When trying it on a GitHub URL, use `--mode agent --force`, since basic mode doesn't compare there and whole reports are also reused |
| How code is matched against rules | `DeprecatedAPIScanner` in `analysis/deprecated_api_scanner.py`: `scan_python_source` for names, `_method_findings` for variables (it also sets `possible` or `confirmed`), `_call_problems` for argument changes | For a new kind of match on names, add a fixture under `eval/fixtures/deprecated_api/`, then update the totals wherever they are quoted; [evaluation.md](docs/internals/evaluation.md#adding-a-scanner-fixture) has the list |
| Which variables get a known class | `analysis/variable_tracking.py` | Its module docstring lists the cases covered. No fixture needed: fixtures don't record certainty |
| Which changelog lines count as breaking | `ChangelogAnalyzer` patterns in `analysis/changelog_analyzer.py` | These are hints, never file-and-line findings |
| Where release notes come from | `fetch_release_notes_for_range` in `analysis/release_notes_fetcher.py` | |
| Any prompt or tool description | `versionpilot/prompts.py` | Bump `PROMPTS_VERSION` and add the new `prompts.prompts_fingerprint()` value to `KNOWN_FINGERPRINTS` in `tests/unit/test_prompts.py` |
| An agent step | Its node in `versionpilot/agents/`; order and retry rule in `graph.py` | New state keys go in both `VersionPilotState` and `create_initial_state` in `state.py` |
| An MCP tool | `mcp_server/tools.py`, listed in `TOOL_FUNCTIONS` in `server.py` | Title and description go in `prompts.MCP_TOOL_DESCRIPTIONS`, which counts as a prompt change (row above); update `tests/unit/test_mcp_server.py` and the tool table in `docs/USAGE.md` |
| Scoring | Weights in `config/scoring_v1.yaml`; the three part scores in `core/pipeline.py`; the weighted total and risk cut-offs in `core/risk_scoring.py` | The GitHub and local paths share these |
| A new dependency file format | `MANIFEST_FILENAMES`, a parser and `fetch_dependencies` in `core/dependency_parser.py`; `_parse_dependency_file` in `core/local_project.py` | Update "Not built yet" here, and the lists of supported files in `docs/HOW_IT_WORKS.md` and `docs/USAGE.md` |
| A CLI option | `parse_args` in `versionpilot/main.py` | If it changes a GitHub run's result, add it to `build_cache_key` |

## Commands

```bash
pip install -e ".[dev,mcp]"        # Python 3.11+; dev includes griffe
python -m pytest                   # all tests: no network, no keys
python -m pytest tests/unit/test_deprecated_api_scanner.py
python -m versionpilot.main path/to/project --api-diff
python -m versionpilot.mcp_server  # MCP server over stdio
python -m eval.evaluate_scanner eval/fixtures/deprecated_api   # only wildcard_import_usage should fail
python -m pipelines.promote_model  # before approving new weights, prompts or a default model
python eval/benchmark/run_benchmark.py && python eval/benchmark/score_benchmark.py   # 43 real upgrades, no AI; needs the network
```

CI runs the full test suite on Python 3.12 for every pull request into `main`.

## Rules to keep

- **Never run the code being checked.** The user's project is only read, never imported, installed or edited. Packages are downloaded and read, not installed. The one exception is `VERSIONPILOT_API_DIFF_INSPECT=1`, which imports packages and is off by default.
- **Everything works without an LLM key.** Any step that calls an LLM needs a plain-code fallback, or a status that says it was skipped.
- **The LLM never sets facts.** Scores, risk, counts and file-and-line findings come from code. LLM text is kept only when it matches the evidence. In MCP mode the editor's AI picks the breaking lines from the evidence it is given.
- **Text from outside is untrusted.** Wrap release notes, changelogs and project code in `prompts.untrusted_block` before they go into a prompt.
- **Record failures, don't raise.** `ToolRegistry` methods and MCP tools return a `status`; a failed lookup lands in `failed_steps` and lowers confidence. It must never look like a clean result.
- **`possible` is not `confirmed`.** Keep the two apart in counts, reports and migration plans.
- **`griffe` is imported only in `_api_diff_worker.py`**, and the MCP SDK only in `server.py` and `sampling.py`. Both are optional installs.
- **New calls to GitHub, PyPI and OSV** go through `core/retry.run_with_retry` and send `core/http.USER_AGENT`. In `core/`, GitHub calls use `github_headers` and `open_github` from `core/http.py`, so the token reaches GitHub only.
- A new package folder under `versionpilot/` must be added to `[tool.setuptools] packages` in `pyproject.toml`, or a pip install leaves it out.
- Add tests with every change, in the matching `tests/unit/test_<module>.py`. They use fakes for every network and LLM call. `tests/conftest.py` turns the version comparison off; a test that needs it sets `VERSIONPILOT_API_DIFF=1` and serves fake packages.
- `eval/*.json`, the benchmark's `scores_*.json`, `config/*` (except the two tracked files) and `artifacts/` are git-ignored. A new file there won't show up in `git status`; one that belongs in the repo needs an exception in `.gitignore`.
- Ask before adding a dependency. Commit messages are one short plain line.

## Keep these docs true

When a change alters behaviour, structure, a command or a limit, update the matching doc **in the same change**:

| You changed | Update |
|---|---|
| `analysis/release_notes_fetcher.py`, `changelog_analyzer.py`, `tools/rules_extractor.py` | `docs/internals/release-notes.md` |
| `analysis/api_diff.py`, `_api_diff_worker.py` | `docs/internals/version-comparison.md` |
| `analysis/deprecated_api_scanner.py`, `variable_tracking.py` | `docs/internals/code-scan.md` |
| `core/`, `local_scan.py`, `config/scoring_v1.yaml` | `docs/internals/dependencies-and-scoring.md` |
| `agents/`, `tools/tool_registry.py`, `analysis/migration_planner.py` | `docs/internals/agent-mode.md` |
| `mcp_server/`, `breakage_schema.py` | `docs/internals/mcp-server.md` |
| `prompts.py`, `agents/llm_client.py` | `docs/internals/prompts-and-llm.md` |
| `main.py` | `docs/internals/command-line.md` |
| `eval/`, `pipelines/` | `docs/internals/evaluation.md` |
| An option, environment variable or MCP tool | `docs/USAGE.md` too |
| A design choice, new or reversed | `docs/DECISIONS.md` too |
| A feature added, finished or removed, a file moved, or a new rule to follow | This file too: "What is implemented", "Not built yet" and the tables |

- A new part of the system gets its own page in `docs/internals/`, linked from here and from `docs/HOW_IT_WORKS.md`.
- This file loads into every session, so keep each feature here to a few lines and put the detail in its page. Say each thing in one place and link to it.
- Leave out things that change often, such as test counts, benchmark scores or work in progress.
