# VersionPilot

AI-driven dependency health and migration assistant. Goes beyond "you are outdated" to answer:
**"what will break in your code, where, and here is the exact migration path."**

Portfolio project demonstrating agentic AI orchestration with real evaluation metrics and MLOps practices.

---

## What It Does

Most tools tell you *that* you are outdated. VersionPilot tells you:

- What is the health score of this repository's dependencies?
- Which deprecated APIs are you actively calling, and on which line?
- What breaking changes are in the release notes of your dependencies?
- What are the exact migration steps to upgrade safely?

---

## Sample Output

Real agent-mode run against `psf/requests` (trimmed):

```bash
versionpilot https://github.com/psf/requests --mode agent --json
```

```json
{
  "summary": "Overall dependency health is rated 70.09 with a Medium risk level. Migration analysis indicates potential breaking changes related to urllib3 dropping support for end-of-life Python 3.9 and PyPy3.10, alongside one medium-severity deprecation notice.",
  "health_score": 70.09,
  "risk_level": "Medium",
  "key_findings": [
    {
      "finding": "urllib3 breaking change: removed support for end-of-life Python 3.9",
      "evidence": "breakdown[packages]=urllib3 finding_count=3; findings include \"Removed support for end-of-life Python 3.9.\" severity=\"high\" (https://github.com/urllib3/urllib3/issues/3720)",
      "severity": "high"
    }
  ],
  "migration_recommendations": [
    {
      "action": "Perform a breaking-change review for urllib3: removed support for end-of-life Python 3.9 (https://github.com/urllib3/urllib3/issues/3720).",
      "priority": "high",
      "reason": "Migration step explicitly lists this as severity \"high\" and the dependency has a \"breaking_change\" finding for Python 3.9."
    }
  ],
  "data_quality": {
    "completeness": 1.0,
    "confidence": 0.9,
    "failed_steps": [],
    "migration_analysis_completeness": 0.95,
    "deprecated_api_rules_source": "dynamic"
  },
  "critic": { "passed": true, "retry_count": 0 }
}
```

Every finding carries its evidence and source link — the report node never
asserts anything that is not backed by a collected signal.

---

## Install

VersionPilot needs Python 3.11 or newer. It isn't on PyPI yet, so install it from GitHub:

```bash
pip install "git+https://github.com/Jayaprakash-030/VersionPilot"

# With the MCP server for Claude Code or Cursor
pip install "versionpilot[mcp] @ git+https://github.com/Jayaprakash-030/VersionPilot"
```

Or from a clone, for development:

```bash
git clone https://github.com/Jayaprakash-030/VersionPilot
cd VersionPilot
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev,mcp]"
```

This installs two commands: `versionpilot` (the CLI) and `versionpilot-mcp` (the MCP server).

### Keys

Set these in your shell. The `versionpilot` CLI also reads a `.env` file in the folder you run it from.

```
GITHUB_TOKEN=...                   # needed for GitHub repo checks

# Optional: an LLM key for agent mode (OpenAI or Anthropic)
VERSIONPILOT_LLM_PROVIDER=openai   # "openai" or "anthropic"
VERSIONPILOT_LLM_API_KEY=...       # key for that provider
VERSIONPILOT_LLM_MODEL=...         # optional; gpt-5.4-nano or claude-haiku-5-5 by default
```

- **GITHUB_TOKEN:** without it, GitHub's API allows only 60 unauthenticated requests an hour, and a repo check can come back with no data and a risk level of Unknown. The CLI prints a warning when it is missing. Any personal access token with public read access works.
- **LLM key (optional):** agent mode works without one: the critic uses fixed rules and the report comes from a template. With a key, those steps use the model you pick. If the `VERSIONPILOT_LLM_*` variables aren't set, VersionPilot falls back to `OPENAI_API_KEY` (and `OPENAI_MODEL`) or `ANTHROPIC_API_KEY`, whichever is set. Agent mode prints which provider and model it is using, or that it is running on its built-in rules.
- **MCP server:** needs no LLM key; the AI in your editor does the judging (see below).

---

## Usage

### Check a local project folder

Run it inside a project, or pass a folder path. VersionPilot reads every `requirements.txt` and `pyproject.toml` in the folder (skipping hidden folders, virtual environments and build output), checks each dependency against PyPI and OSV, and scores the project. It only reads files; it never installs packages or runs project code.

```bash
cd my-project
versionpilot                 # checks the current folder
versionpilot path/to/project --json
```

```
Project: /home/me/my-project
Dependency files: requirements.txt
Dependencies: 2 (1 outdated)
  flask 1.1.0 -> 3.1.3
Health Score: 71.43
Risk Level: Unknown
Saved report: artifacts/<run_id>-local.json
```

A local folder runs in basic mode. Agent mode needs a GitHub URL; pass `--repo-path` to point it at a local checkout of that repo.

### Check a GitHub repository

```bash
# Deterministic pipeline: fast, no LLM
versionpilot https://github.com/owner/repo --mode basic --json

# LangGraph multi-agent system: full analysis with LLM synthesis
versionpilot https://github.com/owner/repo --mode agent --json

# Agent mode with a local checkout instead of an automatic clone
versionpilot https://github.com/psf/requests --mode agent --repo-path /path/to/requests --json
```

### Options

```bash
--mode basic|agent              # default: basic
--config config/scoring_v1.yaml # scoring config (the bundled copy is used by default)
--repo-path PATH                # local checkout for code-level scans in agent mode
--output report.json            # default: artifacts/<run_id>.json
--force                         # recompute even if the report already exists
--json                          # print the report JSON to stdout
--debug                         # full tracebacks on agent-mode failure
```

### How release notes are read

VersionPilot reads the notes for every release an upgrade crosses, not just the newest one. For a dependency pinned at `pydantic==1.10.13`, it collects the notes for every release from 1.10.14 up to the latest (or up to the target version you ask for in MCP mode), so a jump like 1.10 to 2.0 includes the releases in between.

- **Sources, in order:** GitHub releases (up to 10 pages of 100), then changelog files such as `CHANGELOG`, `HISTORY` or `NEWS` (linked from PyPI or found in the repo), then a changelog link on another site, then version sections in the PyPI description. Each source only fills versions that are still missing.
- **Version rules:** a range such as `>=1.10,<2` starts from its lowest allowed version. Package names are normalized the PyPI way, so `Typing_Extensions` and `typing-extensions` are the same package.
- **Coverage:** each result lists the releases in the range, which ones had no notes (`versions_without_notes`) and which were left out to keep the notes short (`versions_truncated`).
- **Breaking changes:** lines starting with `Breaking:` or `BREAKING CHANGE`, `feat!:`-style commits, and bullets under "Breaking changes" or "Deprecations" headings are all picked up. Deprecations become migration steps.

---

## MCP server (Claude Code and Cursor)

`versionpilot-mcp` is a read-only [MCP](https://modelcontextprotocol.io) server over stdio. It lets a coding agent ask what would break before it upgrades a dependency. None of its tools write files, install packages or run project code; they read the project folder and query PyPI, OSV and GitHub release notes.

| Tool | What it does |
|------|--------------|
| `health_report` | Scores a local project's dependencies: outdated packages and known vulnerabilities |
| `scan_project` | Lists dependencies with an upgrade waiting, ranked by how much code imports them |
| `get_breaking_changes` | Breaking changes and deprecations in a package's release notes between two versions |
| `check_upgrade` | The evidence on which lines would break if a package moved to a target version |
| `suggest_fix` | A before/after line for one breaking line, with the code around it (reads the file, never edits it) |

It also has an `upgrade_plan` prompt that walks through upgrading one dependency with these tools.

### Your coding agent's AI does the judging

The MCP server needs no AI key of its own. VersionPilot gathers the evidence with plain code and the AI you already use in Claude Code or Cursor decides what breaks:

- **Evidence pack:** `check_upgrade` returns the breaking changes and deprecations from the release notes for the version range, the API names they mention, an excerpt of the notes, and every line that imports or uses the package with the code around it. Lines that use an API the notes name are flagged. It also returns plain scores (version gap, counts and an upgrade risk) and short instructions telling the agent how to judge.
- **Client's model, when available:** if the editor supports MCP sampling, VersionPilot asks the editor's own model to judge the lines and returns its answer in `breakages` (`judged_by: "client_model"`). If sampling isn't supported or fails, the tool returns the evidence pack and your agent judges from it.

- **One answer shape:** every judge answers in the same shape: `file`, `line`, `old_api`, `reason`, `release_note_line` (the release-note line it relied on, copied from the evidence), `replacement` and `confidence`. `check_upgrade` returns it as `answer_schema`. VersionPilot drops any finding from the editor's model or its own LLM that points at a line it wasn't shown or doesn't cite a real release-note line, and lists what it dropped.

`VERSIONPILOT_MCP_JUDGE` picks who judges:

| Value | Who judges |
|-------|------------|
| `auto` (default) | The editor's model through sampling when it's offered, otherwise your agent from the evidence pack |
| `agent` | Always your agent from the evidence pack; never sends a sampling request |
| `server` | VersionPilot's own LLM key (the same `VERSIONPILOT_LLM_*` settings as agent mode) |

`VERSIONPILOT_MCP_SAMPLING_TIMEOUT` sets how many seconds to wait for the editor's model (default 90).

**Claude Code:**

```bash
claude mcp add versionpilot -- versionpilot-mcp
```

**Cursor:** add this to `~/.cursor/mcp.json` (all projects) or `.cursor/mcp.json` in a project:

```json
{
  "mcpServers": {
    "versionpilot": {
      "command": "versionpilot-mcp"
    }
  }
}
```

If `versionpilot-mcp` isn't on the editor's PATH, use the full path to it inside your virtual environment. Set `GITHUB_TOKEN` in the environment the editor starts the server with. No AI key is needed unless you set `VERSIONPILOT_MCP_JUDGE=server`.

---

## Architecture

### LangGraph graph (agent mode)

```
START → evidence_node → scoring_node → critic_node
             ↑                              ↓
        recovery_node ←── [fail] ──── [pass/fail]
                                            ↓ [pass, retries used up, or a retry can't help]
                                       report_node → END
```

Five nodes. Every run does the full check.

| Node | Type | Responsibility |
|------|------|---------------|
| `evidence_node` | Deterministic | Runs all tools, auto-clones repo, tracks provenance |
| `scoring_node` | Deterministic | Computes health score from collected signals |
| `critic_node` | LLM (rules without a key) | Validates consistency, flags suspicious results |
| `recovery_node` | Deterministic | Clears the failed lookups, lowers confidence, sends the run back to `evidence_node` to collect the data again (at most twice) |
| `report_node` | LLM (template without a key) | Writes the grounded final report; keeps each LLM field only when it matches the evidence |

Recovery is skipped when a retry can't help: a URL that isn't a GitHub repository link, or a repository GitHub says doesn't exist (or is private).

---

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
│   ├── deprecated_api_scanner.py  AST scanner for deprecated symbols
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

---

## Evaluation

```bash
# Batch runner: pass a text file with one GitHub repository URL per line
python -m eval.run_eval --repos-file my_repos.txt --output eval/eval_report.json
```

The focused portfolio evaluation plan is documented in
[docs/EVALUATION_PLAN.md](docs/EVALUATION_PLAN.md). It measures:

- Deprecated API scanner precision, recall, F1, and source-line accuracy
- Rules extraction quality across repeated live LLM runs
- Scoring behavioral correctness
- Controlled migration outcomes
- Post-migration test success on controlled fixes
- Reliability under simulated API and LLM failures

The completed baseline is published in [eval/EVAL_REPORT.md](eval/EVAL_REPORT.md):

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
[config/model_registry.json](config/model_registry.json). The model card is in
[MODEL_CARD.md](MODEL_CARD.md).

Run the promotion gate before approving changes to prompts, scoring weights,
model configuration, or evaluation behavior:

```bash
python -m pipelines.promote_model
```

The gate validates the registry, checks the current evaluation artifacts, and
runs focused evaluation unit tests.

---

## Testing

```bash
pip install -e ".[dev,mcp]"
pytest                 # all tests (testpaths is set to tests/)
pytest tests/unit -v   # unit only
```

---

## LLM Configuration

VersionPilot works with OpenAI (through the Responses API) or Anthropic (through the Messages API). Pick one with `VERSIONPILOT_LLM_PROVIDER`, `VERSIONPILOT_LLM_API_KEY` and, optionally, `VERSIONPILOT_LLM_MODEL` (see [Keys](#keys)).

| Provider | Default model |
|---|---|
| `openai` | `gpt-5.4-nano` |
| `anthropic` | `claude-haiku-5-5` |

All LLM steps have deterministic fallbacks, so agent mode still finishes when no key is set. In MCP mode the editor's own AI does the judging by default, so no key is needed there.

---

## Health Report Output

```json
{
  "summary": "...",
  "health_score": 78.4,
  "risk_level": "medium",
  "key_findings": [
    {"finding": "...", "evidence": "...", "severity": "high"}
  ],
  "migration_recommendations": [
    {"action": "...", "priority": "high", "reason": "..."}
  ],
  "data_quality": {
    "completeness": 0.95,
    "confidence": 0.88,
    "failed_steps": []
  }
}
```

---

## Known Limitations

- `dependency_parser` discovers nested `requirements.txt` and `pyproject.toml` files, but does not yet parse `setup.py`, `setup.cfg`, `Pipfile`, lockfiles, or non-Python manifests.
- An unpinned dependency (or a rule with no lower bound, such as `<3`) has no starting version, so only the latest release's notes are read.
- Very long ranges are trimmed to about 30,000 characters of notes; the trimmed releases are listed in `versions_truncated`.
- Auto-clone uses `--depth=1` (sufficient for AST scanning, no full git history).
- Deprecated API scanning does not resolve symbols introduced only through wildcard imports such as `from package import *`.
- GitHub releases are read up to 10 pages (1,000 releases); older ones come from changelog files or PyPI when those have them.
- A local folder runs in basic mode only; agent mode needs a GitHub URL.
- npm / non-Python ecosystems not yet supported.

---

## License

MIT. See [LICENSE](LICENSE).
