# The MCP server

`versionpilot-mcp` lets a coding agent (Claude Code, Cursor) ask what would break before it upgrades a dependency. **VersionPilot gathers the evidence and the editor's own AI decides what breaks**, so it needs no key, and it doesn't use the agent graph. Setup and what each tool is for are in [USAGE.md](../USAGE.md#mcp-server-claude-code-and-cursor).

| File in `versionpilot/mcp_server/` | Job |
|---|---|
| `server.py` | Registers the five tools and the `upgrade_plan` prompt, runs over stdio |
| `tools.py` | The five tools. Doesn't import the MCP SDK, so they can be tested and called without it |
| `judging.py` | Who judges, which names the notes mention, the upgrade risk, the questions sent to a model and the checks on its answers |
| `sampling.py` | Asks the editor's model through MCP sampling |
| `project.py` | Safe paths, the project walk, and finding where a package is used |

The shape of a judged breakage and its checks are in `versionpilot/breakage_schema.py`.

## The tools

Each returns a plain dict with a `status`. On `error` it also has `error` and a `next_step` hint. All are marked read-only: nothing is written, installed or run in the project.

| Tool | How it works |
|---|---|
| `health_report` | `analyze_local_project`, plus vulnerability ids per package |
| `scan_project` | Dependencies a major version behind (minor too, if asked), major ones first, then by how many files import them |
| `get_breaking_changes` | Notes and version comparison for one package. Needs no project |
| `check_upgrade` | The evidence on which lines would break. Described next |
| `suggest_fix` | One line before and after. `_rewrite_line` changes it only when a plain name swap is clearly safe; otherwise `after` is null and the agent writes the change from the context |

## What `check_upgrade` does

1. **Find the pin.** Read the project's dependency files. A package that isn't declared, or has no version, is an error with a hint.
2. **Fetch the [release notes](release-notes.md)** from the pinned version to the target.
3. **Pull out the breaking and deprecation lines** by pattern, then the old API names those lines mention (`names_in_notes`). In "removed `a.old`, use `a.new`", only `a.old` counts.
4. **List every line that imports or uses the package** (`find_usage_sites`), and mark the ones that use a named API with `mentioned_in_notes`. A line that only calls a method on a variable, like `df.append(x)`, is listed only when it may break.
5. **[Compare the two versions](version-comparison.md) and [scan](code-scan.md) the project.** Confirmed lines go in `api_diff_breakages`, possible ones in `evidence.possible_breakages` with the code around them.
6. **Rate the upgrade** with plain code (`upgrade_risk`): `high` when the project uses a name from a breaking line, `medium` for a deprecation line, or for a major jump with breaking changes in a package the project uses, `unknown` for a major jump with no notes, otherwise `low`. It looks only at the release notes, so it can say `low` while `api_diff_breakages` has lines in it.
7. **Return it** with instructions for the judge and the answer shape, cut to 100 KB.

## Who fills in `breakages`

`VERSIONPILOT_MCP_JUDGE` decides (`judge_mode`):

| Value | What happens | `judged_by` |
|---|---|---|
| `auto` (default) | If the editor supports MCP sampling, `sampling.py` sends the evidence to the editor's model and checks the answer. Otherwise the evidence goes back as it is | `client_model` or `calling_agent` |
| `agent` | The evidence always goes back for the calling agent to judge | `calling_agent` |
| `server` | VersionPilot's own LLM key extracts rules from the notes, and the code scan finds the lines | `server_llm`, or `calling_agent` when that finds nothing |

If sampling isn't supported, fails or takes over 90 seconds, the tool returns the evidence pack, with no error.

## Checking a judge's answer

This runs when VersionPilot sees the answer: from the editor's model through sampling, or from its own LLM. When the calling agent judges, VersionPilot never sees what it decided.

A judged breakage has `file`, `line`, `old_api`, `reason`, `release_note_line`, `replacement` and `confidence`. `validate_breakages` keeps one only when:

- it is well formed
- it points at a line that was in the evidence (its own LLM's lines come from the scan, so this isn't checked there)
- its `release_note_line` is really there. Case, quotes and bullets don't matter, but a quote under 12 characters never counts. A line from the version comparison can be quoted too

Dropped ones are listed with the reason. If a model named breakages and all of them were dropped, the result goes back to the calling agent, because an empty list would read as "nothing breaks".

## Safety and limits

- **Paths:** `resolve_project_path` refuses the filesystem root and the home folder. `file_inside_project` allows only `.py` files inside the project, so a tool can't be used to read keys or `.env` files.
- **Untrusted text:** fields that quote release notes or code are named in `untrusted_fields`.
- **Size:** `fit_reply` cuts a `check_upgrade` reply to 100 KB, code context first, and `reply_truncated` says what was removed.

| Limit | Value |
|---|---|
| Python files, folders walked | 5,000 and 20,000 |
| File size | 1 MB |
| Dependencies `scan_project` checks | the first 100 |
| Usage sites listed | 60, flagged ones first |
| Possible breakages listed | 30 |
| Release-note excerpt | 3,000 characters |

When a walk stops early, `warnings` says so. Newer versions of the MCP spec are phasing sampling out, so treat it as an extra.

## Changing this part

| To | Do |
|---|---|
| Add a tool | Write the function in `tools.py`, returning a dict with a `status`. List it in `TOOL_FUNCTIONS` (`server.py`), and put its title and description in `prompts.MCP_TOOL_DESCRIPTIONS`, which is a [prompt change](prompts-and-llm.md#changing-a-prompt). Add it to the table in [USAGE.md](../USAGE.md#mcp-server-claude-code-and-cursor) and update `test_mcp_server.py` |
| Let the editor's model help with a tool | Add an async version in `sampling.py` and list it in `WRAPPERS`. It must return the plain result when sampling isn't there |
| Return text from outside | Name the field in the tool's `*_UNTRUSTED_FIELDS` list |
| Return a longer list | In `check_upgrade`, give `fit_reply` a way to cut it. Other tools don't use `fit_reply`, so set a limit there |
| Change the breakage shape | `breakage_schema.py`, plus `BREAKAGE_ANSWER_FORMAT` and `UPGRADE_PLAN_PROMPT` in `prompts.py` (a prompt change) |

**Tests:** `test_mcp_tools.py`, `test_mcp_judging.py`, `test_mcp_sampling.py`, `test_mcp_safety.py`, `test_mcp_server.py`, `test_breakage_schema.py`.
