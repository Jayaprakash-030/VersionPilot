# VersionPilot: guide for coding agents

VersionPilot tells a Python developer which lines of their code will break when they upgrade a dependency, before they upgrade. It reads the release notes, compares the old and new versions of the package's code, and scans the project for lines that use what changed.

This file is the map. Read it first, then open only the doc or module your task needs. Every module in `app/`, and nearly every function, has a docstring that says what it does and what it returns, so read the top of a file before the whole file.

## Which doc to open

| Doc | Open it when |
|---|---|
| [docs/HOW_IT_WORKS.md](docs/HOW_IT_WORKS.md) | You're changing how something behaves. It has a contents list; read only the section you need. |
| [docs/DECISIONS.md](docs/DECISIONS.md) | Something looks odd, redundant or too strict, or you want to add a dependency, a step or a new source of findings. |
| [docs/USAGE.md](docs/USAGE.md) | You need a command, an option, an environment variable or the MCP setup. |
| [docs/EVALUATION_PLAN.md](docs/EVALUATION_PLAN.md), [eval/EVAL_REPORT.md](eval/EVAL_REPORT.md) | You're changing a fixture evaluation or need its results. |
| [eval/benchmark/README.md](eval/benchmark/README.md) | You're working with the 43 real upgrades used to measure accuracy. |
| [MODEL_CARD.md](MODEL_CARD.md) | You're changing the approved baseline: scoring weights, default model or evaluation thresholds. |

## The main flow

The code scan is the centre of the project. Two sources each produce **rules** (old name, replacement, severity, note), and the scanner looks for those names in the project's code:

```
release notes ── release_notes_fetcher ── rules_extractor (LLM) ──┐
                                                                  ├─ merge_rules ─ DeprecatedAPIScanner ─ findings (file, line, fix)
old + new package code ── api_diff + _api_diff_worker (griffe) ───┘
```

The comparison needs no AI key; the release-note rules do. Not every mode uses both:

| Mode | Starts at | Goes through |
|---|---|---|
| Basic, GitHub URL | `app/main.py` | `core/pipeline.run_pipeline`: health score only, no code scan |
| Basic, local folder | `app/main.py` | `local_scan.analyze_local_project`: health score; with `--api-diff`, a scan with the comparison's rules |
| Agent (`--mode agent`, GitHub URL only) | `app/main.py` | `agents/graph.run_graph`: evidence (scans with both kinds of rule), scoring, critic, then report, or recovery and back to evidence |
| MCP server (`versionpilot-mcp`) | `app/mcp_server/server.py` | `mcp_server/tools.py`: scans with the comparison's rules and returns the release notes as evidence for the editor's own AI to judge |

## Where things live

| Path | Owns |
|---|---|
| `app/core/` | Dependency files, PyPI freshness, OSV vulnerabilities, GitHub activity, scoring, retries. Imports nothing from the rest of `app/`. |
| `app/analysis/` | Release notes, changelog patterns, version comparison, code scan, migration plan. No LLM calls. |
| `app/tools/` | `rules_extractor.py` (LLM turns notes into rules) and `tool_registry.py` (wraps the modules for the agent graph). |
| `app/agents/` | The LangGraph nodes, their shared state, and `llm_client.py`, the only code that calls an LLM provider. |
| `app/mcp_server/` | The five MCP tools, who judges (`judging.py`), MCP sampling (`sampling.py`), safe file access (`project.py`). |
| `app/prompts.py` | Every prompt and MCP tool description, under one version number. |
| `app/breakage_schema.py` | The one answer shape for a judged breakage, and its checks. |
| `config/` | Scoring weights and the approved-baseline registry. |
| `eval/`, `pipelines/` | Fixture evaluations, the benchmark dataset and the promotion gate. |

## Where to make a change

| To change | Edit | Also |
|---|---|---|
| What counts as an API change between two versions | `_compare_module` in `analysis/_api_diff_worker.py` (finds it), `changes_to_rules` in `analysis/api_diff.py` (makes the rule) | Bump `RESULT_FORMAT` in `api_diff.py`, or old saved comparisons are reused. When trying it on a GitHub URL, pass `--force` too, since whole reports are also reused |
| How code is matched against rules | `DeprecatedAPIScanner` in `analysis/deprecated_api_scanner.py`: `scan_python_source` for names, `_method_findings` for variables (it also sets `possible` or `confirmed`), `_call_problems` for argument changes | For a new kind of match on names, add a fixture under `eval/fixtures/deprecated_api/`, then update the totals in `tests/unit/test_evaluate_scanner.py` and wherever they are quoted (README, model card, HOW_IT_WORKS, EVAL_REPORT, `config/model_registry.json`) |
| Which variables get a known class | `analysis/variable_tracking.py` | Its module docstring lists the cases covered. No fixture needed: fixtures don't record certainty |
| Which changelog lines count as breaking | `ChangelogAnalyzer` patterns in `analysis/changelog_analyzer.py` | These are hints, never file-and-line findings |
| Where release notes come from | `fetch_release_notes_for_range` in `analysis/release_notes_fetcher.py` | |
| Any prompt or tool description | `app/prompts.py` | Bump `PROMPTS_VERSION` and add the new `prompts.prompts_fingerprint()` value to `KNOWN_FINGERPRINTS` in `tests/unit/test_prompts.py` |
| An agent step | Its node in `app/agents/`; order and retry rule in `graph.py` | New state keys go in both `VersionPilotState` and `create_initial_state` in `state.py` |
| An MCP tool | `mcp_server/tools.py`, listed in `TOOL_FUNCTIONS` in `server.py` | Title and description go in `prompts.MCP_TOOL_DESCRIPTIONS`, which counts as a prompt change (row above); update `tests/unit/test_mcp_server.py` and the tool table in `docs/USAGE.md` |
| Scoring | Weights in `config/scoring_v1.yaml`; the three part scores in `core/pipeline.py`; the weighted total and risk cut-offs in `core/risk_scoring.py` | The GitHub and local paths share these |
| A new dependency file format | `MANIFEST_FILENAMES` and a parser in `core/dependency_parser.py`; `_parse_dependency_file` in `core/local_project.py` | |
| A CLI option | `parse_args` in `app/main.py` | If it changes a GitHub run's result, add it to `build_cache_key` |

## Commands

```bash
pip install -e ".[dev,mcp]"        # Python 3.11+; dev includes griffe
python -m pytest                   # all tests: no network, no keys
python -m pytest tests/unit/test_deprecated_api_scanner.py
python -m app.main path/to/project --api-diff
python -m app.mcp_server           # MCP server over stdio
python -m eval.evaluate_scanner eval/fixtures/deprecated_api   # only wildcard_import_usage should fail
python -m pipelines.promote_model  # before approving new weights, prompts or a default model
```

CI runs the full test suite on Python 3.12 for every pull request into `main`.

## Rules to keep

- **Never run the code being checked.** The user's project is only read, never imported, installed or edited. Packages are downloaded and read, not installed. The one exception is `VERSIONPILOT_API_DIFF_INSPECT=1`, which imports packages and is off by default.
- **Everything works without an LLM key.** Any step that calls an LLM needs a plain-code fallback, or a status that says it was skipped.
- **The LLM never sets facts.** Scores, risk, counts and file-and-line findings come from code. LLM text is kept only when it matches the evidence. In MCP mode the editor's AI picks the breaking lines, but only from lines it was shown.
- **Text from outside is untrusted.** Wrap release notes, changelogs and project code in `prompts.untrusted_block` before they go into a prompt.
- **Record failures, don't raise.** `ToolRegistry` methods and MCP tools return a `status`; a failed lookup lands in `failed_steps` and lowers confidence. It must never look like a clean result.
- **`possible` is not `confirmed`.** Keep the two apart in counts, reports and migration plans.
- **`griffe` is imported only in `_api_diff_worker.py`**, and the MCP SDK only in `server.py` and `sampling.py`. Both are optional installs.
- **Calls to GitHub, PyPI and OSV** go through `core/retry.run_with_retry` and send `core/http.USER_AGENT`.
- A new package folder under `app/` must be added to `[tool.setuptools] packages` in `pyproject.toml`, or a pip install leaves it out.
- Add tests with every change, in the matching `tests/unit/test_<module>.py`. They use fakes for every network and LLM call. `tests/conftest.py` turns the version comparison off; a test that needs it sets `VERSIONPILOT_API_DIFF=1` and serves fake packages.
- `eval/*.json`, `config/*` (except the two tracked files) and `artifacts/` are git-ignored. A new file there won't show up in `git status`; one that belongs in the repo needs an exception in `.gitignore`.
- Ask before adding a dependency. Commit messages are one short plain line.

## Keep these docs true

When a change alters behaviour, structure, a command or a limit, update the matching doc **in the same change**:

- Behaviour or limits: the matching section of `docs/HOW_IT_WORKS.md`
- Options, environment variables or MCP tools: `docs/USAGE.md`
- A new design choice, or reversing one: `docs/DECISIONS.md`
- A file added, moved or given a new job, or a new rule to follow: this file

Keep this file short, since it loads into every session. Put detail in `docs/` and link to it. Don't list things here that change often, such as test counts or work in progress.
