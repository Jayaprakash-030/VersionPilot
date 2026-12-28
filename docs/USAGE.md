# Using VersionPilot

Setup, keys and options. The [README](../README.md) has the short version.

## Install

VersionPilot needs Python 3.11 or newer. It isn't on PyPI yet, so install it from GitHub:

```bash
pip install "git+https://github.com/Jayaprakash-030/VersionPilot"

# With the MCP server for Claude Code or Cursor, and the comparison it uses
pip install "versionpilot[mcp,api-diff] @ git+https://github.com/Jayaprakash-030/VersionPilot"

# With the old-vs-new API comparison (adds griffe)
pip install "versionpilot[api-diff] @ git+https://github.com/Jayaprakash-030/VersionPilot"
```

Or from a clone, for development:

```bash
git clone https://github.com/Jayaprakash-030/VersionPilot
cd VersionPilot
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev,mcp]"
```

The `dev` extra includes griffe, so a development install has the API comparison too.

This installs two commands: `versionpilot` (the CLI) and `versionpilot-mcp` (the MCP server).

## Keys

Set these in your shell. The `versionpilot` CLI also reads a `.env` file in the folder you run it from.

```
GITHUB_TOKEN=...                   # needed for GitHub repo checks

# Optional: an LLM key for agent mode (OpenAI, Anthropic or Gemini)
VERSIONPILOT_LLM_PROVIDER=openai   # "openai", "anthropic" or "gemini"
VERSIONPILOT_LLM_API_KEY=...       # key for that provider
VERSIONPILOT_LLM_MODEL=...         # optional; the defaults are under "AI model settings"
```

- **GITHUB_TOKEN:** without it, GitHub's API allows only 60 unauthenticated requests an hour, and a repo check can come back with no data and a risk level of Unknown. The CLI prints a warning when it is missing. Any personal access token with public read access works.
- **LLM key (optional):** agent mode works without one: the critic uses fixed rules and the report comes from a template. With a key, those steps use the model you pick. If the `VERSIONPILOT_LLM_*` variables aren't set, VersionPilot uses the first of these that is set: `OPENAI_API_KEY` (with `OPENAI_MODEL`), `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`. To use Gemini while an OpenAI key is around, set `VERSIONPILOT_LLM_PROVIDER=gemini`. Agent mode prints which provider and model it is using, or that it is running on its built-in rules.
- **MCP server:** needs no LLM key; the AI in your editor does the judging (see below).

### AI model settings

VersionPilot works with OpenAI (through the Responses API), Anthropic (through the Messages API) or Gemini (through the Gemini API's `generateContent`). Pick one with `VERSIONPILOT_LLM_PROVIDER`, `VERSIONPILOT_LLM_API_KEY` and, optionally, `VERSIONPILOT_LLM_MODEL` (see [Keys](#keys)).

| Provider | Default model |
|---|---|
| `openai` | `gpt-5.4-nano` |
| `anthropic` | `claude-haiku-5-5` |
| `gemini` | `gemini-3.5-flash-lite` |

A Gemini key comes from [Google AI Studio](https://aistudio.google.com/apikey). VersionPilot asks Google not to store its requests. On Gemini's free tier Google may use what you send to improve its products, so use a paid project for private code.

All LLM steps have deterministic fallbacks, so agent mode still finishes when no key is set. In MCP mode the editor's own AI does the judging by default, so no key is needed there.

## Check a local project folder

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

Add `--api-diff` to also compare each outdated package's current and latest code and list the lines in the folder that would break (see [Comparing the old and new version](internals/version-comparison.md)). It needs no AI key.

```bash
versionpilot path/to/project --api-diff
```

## Check a GitHub repository

```bash
# Deterministic pipeline: fast, no LLM
versionpilot https://github.com/owner/repo --mode basic --json

# LangGraph multi-agent system: full analysis with LLM synthesis
versionpilot https://github.com/owner/repo --mode agent --json

# Agent mode with a local checkout instead of an automatic clone
versionpilot https://github.com/psf/requests --mode agent --repo-path /path/to/requests --json
```

## Command-line options

```bash
--mode basic|agent              # default: basic
--config config/scoring_v1.yaml # scoring config (the bundled copy is used by default)
--repo-path PATH                # local checkout for code-level scans in agent mode
--output report.json            # default: artifacts/<run_id>.json
--force                         # recompute even if the report already exists
--json                          # print the report JSON to stdout
--api-diff                      # local folders: compare old and new code of outdated packages
--debug                         # full tracebacks on agent-mode failure
```

## MCP server (Claude Code and Cursor)

`versionpilot-mcp` is a read-only [MCP](https://modelcontextprotocol.io) server over stdio. It lets a coding agent ask what would break before it upgrades a dependency. None of its tools write files, install packages or run project code; they read the project folder and query PyPI, OSV and GitHub release notes, and download package files from PyPI into a private cache to compare versions.

| Tool | What it does |
|------|--------------|
| `health_report` | Scores a local project's dependencies: outdated packages and known vulnerabilities |
| `scan_project` | Lists dependencies with an upgrade waiting, ranked by how much code imports them |
| `get_breaking_changes` | Breaking changes and deprecations in a package's release notes between two versions, plus the API changes found by comparing the two versions' code |
| `check_upgrade` | The evidence on which lines would break if a package moved to a target version, including the lines the code comparison already confirms (`api_diff_breakages`) |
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

## Running the tests

```bash
pip install -e ".[dev,mcp]"
pytest                 # all tests (testpaths is set to tests/)
pytest tests/unit -v   # unit only
```
