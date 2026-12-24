# How VersionPilot works

A short tour, with one page of detail per part. The [README](../README.md) says what the project is for, [AGENTS.md](../AGENTS.md) is the guide for working on the code, and [DECISIONS.md](DECISIONS.md) has the reasons behind the design.

## The idea

When you upgrade a dependency, some lines of your code may stop working. VersionPilot finds those lines first, in three steps:

1. **Find out what changed in the package,** from two sources that don't depend on each other: what its [release notes](internals/release-notes.md) say, and what a [comparison of the old and new code](internals/version-comparison.md) shows.
2. **Turn both into rules:** the old name, how serious the change is, and what to use instead.
3. **[Scan the project's code](internals/code-scan.md)** for lines that use those names. Each match is a finding with a file, a line and a certainty: `confirmed` when the code clearly uses that API, `possible` when only a method name matches or the call only relies on a changed default.

Apart from that, it gives the project a [health score](internals/dependencies-and-scoring.md) from how old and how vulnerable its dependencies are.

```
release notes ────────► rules (LLM) ──────┐
                                          ├─► merged rules ─► code scan ─► file, line, fix
old and new code ─────► rules (griffe) ───┘

PyPI, OSV, GitHub ────► health score and risk level
```

## The three modes

- **Basic** scores a GitHub repo or a local folder. For a folder, `--api-diff` adds the comparison and the scan.
- **[Agent mode](internals/agent-mode.md)** runs everything on a GitHub repo: collect the evidence, score it, check the result, retry when the check fails and a lookup hit a passing network problem, and write a report with a migration plan.
- **[The MCP server](internals/mcp-server.md)** gives the same evidence to a coding agent such as Claude Code or Cursor, whose own AI decides which lines break.

An LLM key is optional everywhere. Without one, agent mode uses fixed rules and a template, and the comparison still finds breaking lines.

## The pages

| Page | What it explains |
|---|---|
| [Release notes](internals/release-notes.md) | Finding the notes for every version in between, spotting breaking lines, turning them into rules with an LLM |
| [Version comparison](internals/version-comparison.md) | Downloading two versions, comparing them with griffe, which changes count |
| [Code scan](internals/code-scan.md) | The rules and findings, matching names and calls, following variables |
| [Dependencies and scoring](internals/dependencies-and-scoring.md) | Reading dependency files, PyPI, OSV and GitHub lookups, the score and risk level |
| [Agent mode](internals/agent-mode.md) | The five steps, the migration plan, when it retries, how the report is checked |
| [MCP server](internals/mcp-server.md) | The five tools, who judges, how answers are checked |
| [Prompts and the LLM client](internals/prompts-and-llm.md) | Where a model is used, providers, untrusted text, changing a prompt |
| [Command line](internals/command-line.md) | Which path a run takes, saved reports, finding the config |
| [Evaluation](internals/evaluation.md) | Tests, fixture evaluations, the real-upgrade benchmark, the promotion gate |

Each page has the same parts: which files do the work, the steps in order, what happens when something fails, the limits, how to change it, and its tests.

## Main limits

- Python only, from `requirements.txt` and `pyproject.toml`.
- Changes described only in the release notes need an LLM: VersionPilot's own in agent mode, or the editor's in MCP mode.
- A name that still works but behaves differently isn't caught, apart from changed default values, which are marked `possible`.
- Names a package creates at runtime, compiled modules without type stubs, and changes inside a package's private modules can't be seen by the comparison.
- Methods are matched only when the object's class can be worked out, or when the method name is distinctive.

What isn't built yet is listed in [AGENTS.md](../AGENTS.md#not-built-yet).
