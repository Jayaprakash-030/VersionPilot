# VersionPilot

Find out what an upgrade will break in your Python code, and where, before you upgrade.

Tools like Dependabot tell you a dependency is out of date. They don't tell you whether your code still works on the new version. VersionPilot reads the release notes, compares the old and new versions of the package's code, and scans your project for the lines that use anything that was removed, renamed, deprecated or changed. Each finding comes with the file, the line and what to use instead.

---

## Quick start

Python 3.11 or newer. Install from GitHub with the old-vs-new code comparison:

```bash
pip install "versionpilot[api-diff] @ git+https://github.com/Jayaprakash-030/VersionPilot"
```

Check a local project and list the lines that would break:

```bash
cd my-project
versionpilot --api-diff
```

```
Project: /home/me/my-project
Dependency files: requirements.txt
Dependencies: 2 (1 outdated)
  flask 1.1.0 -> 3.1.3
Health Score: 71.43
...
```

Set `GITHUB_TOKEN` for checks that read GitHub. Everything else is optional.

## Three ways to run it

| Mode | What it does | Needs an AI key? |
|---|---|---|
| Basic (`versionpilot <folder or GitHub URL>`) | Scores dependencies on activity, outdated versions and known vulnerabilities; with `--api-diff`, lists the breaking lines in a local folder | No |
| Agent (`--mode agent`) | Collects all the evidence, scores it, checks its own result and writes a report with migration steps | Optional (OpenAI, Anthropic or Gemini); without one it uses fixed rules and a template |
| MCP server (`versionpilot-mcp`) | Tools for Claude Code or Cursor; your editor's own AI judges what breaks | No |

Add the MCP server to Claude Code:

```bash
pip install "versionpilot[mcp,api-diff] @ git+https://github.com/Jayaprakash-030/VersionPilot"
claude mcp add versionpilot -- versionpilot-mcp
```

Keys, Cursor setup, every option and the MCP tools are in [docs/USAGE.md](docs/USAGE.md).

---

## How it works

```
release notes ──────────────► breaking changes and deprecations ─┐
                              (read by AI)                       │
                                                                 ├──► rules ──► scan of your code ──► file, line, fix
old vs new package code ────► removed, renamed, changed APIs ────┘
(griffe, no AI)

PyPI, OSV, GitHub ──────────► health score and risk level
```

- **Release notes** are read for every version the upgrade crosses.
- **The code comparison** downloads both versions from PyPI and compares them with [griffe](https://mkdocstrings.github.io/griffe/), so it catches removals the notes never mention. Nothing is installed or run.
- **The code scan** reads your code's syntax tree and follows each imported name and simple variable to the lines that use it. A finding is `confirmed` when the code clearly uses that API, or `possible` when only a method name matches.
- **Agent mode** runs these steps as a LangGraph graph: evidence, scoring, a critic that checks the result, a recovery step that retries failed lookups, and a report in which every finding traces back to evidence.

The details are in [docs/HOW_IT_WORKS.md](docs/HOW_IT_WORKS.md). To work on the code, by hand or with a coding agent, start from [AGENTS.md](AGENTS.md).

---

## Results

Measured on 43 real upgrades from 26 open-source projects (numpy 2, pandas 2, pydantic 2, SQLAlchemy 2, Django, Flask and more), scored against the lines each project changed in its own fix commit. These numbers are for the no-AI mode.

| | Before this round | Now |
|---|---|---|
| Breaks found (of the 422 it's built to catch) | 36.5% | **62.8%** |
| Without the largest project (Netflix dispatch) | 33.1% | **39.8%** |
| False alarms | 843 | **244** |
| Findings that point at a real break | 10% | **35%** |

- By kind of change: 89% of removed APIs found, 82% of renamed, 30% of deprecated, 27% of changed arguments.
- What each fix changed, the score per package and what is still missed are in [the full results](eval/benchmark/results/RESULTS.md).
- **Not measured yet:** the AI mode that reads release notes, and a comparison with a plain coding AI. Both need an AI key.
- **Main limits:** changes described only in the release notes (such as SQLAlchemy 2.0's `select([...])`) need the AI mode. APIs that still exist but warn at run time, names a package only creates at run time, and behaviour changes (same name, different result) aren't caught. Methods on objects whose class can't be worked out, such as numpy arrays, are only reported as `possible`.

A separate set of 30 hand-written scanner fixtures passes 29 of 30 ([eval/EVAL_REPORT.md](eval/EVAL_REPORT.md)).

---

## License

MIT. See [LICENSE](LICENSE).
