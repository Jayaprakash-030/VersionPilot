# Agent mode

Agent mode checks a GitHub repo in full: health score, release notes, version comparison, code scan and a migration plan, with a check on its own results at the end. It runs with `--mode agent`. Five steps are wired into a [LangGraph](https://langchain-ai.github.io/langgraph/) graph.

```
evidence ──► scoring ──► critic ──► report
   ▲                        │
   └─────── recovery ◄──────┘   only when a retry could help, at most twice
```

| File in `versionpilot/agents/` | Job |
|---|---|
| `graph.py` | Wires the steps, decides on retries, times each step. `run_graph` is the entry point |
| `state.py` | `VersionPilotState`, the shared dictionary, and `create_initial_state` |
| `evidence_node.py` | Collects everything |
| `scoring_node.py` | Works out score, risk and confidence |
| `critic_node.py` | Looks for results that contradict themselves |
| `recovery_node.py` | Prepares a retry |
| `report_node.py` | Writes the report |
| `migration_filter.py` | Drops noisy migration steps, with the LLM |
| `llm_client.py` | See [prompts and the LLM client](prompts-and-llm.md) |

Two helpers sit outside the folder: `versionpilot/tools/tool_registry.py` (wraps the other modules so none can raise) and `versionpilot/analysis/migration_planner.py` (builds the plan).

Each step reads the state and returns only the keys it changed. Only four places use the LLM: rule extraction, the migration filter, the critic and the report. The critic, the filter and the report fall back to plain code without a key, and rule extraction returns no rules, so a run always finishes.

## 1. Evidence

`evidence_node` does all the collecting, through `ToolRegistry`:

1. **Basic pipeline:** the same GitHub, PyPI and OSV checks as [basic mode](dependencies-and-scoring.md).
2. **Dependency list** (`list_dependencies`).
3. **For each dependency:**
   - fetch the [release notes](release-notes.md) from its version to the latest
   - [compare the two versions](version-comparison.md), for up to 20 packages a run (`MAX_API_DIFF_PACKAGES`)
   - have the LLM turn the notes into rules
   - find breaking-change lines by pattern
4. **Code scan:** clone the repo (only the latest commit, 120 seconds at most), merge both kinds of rule and run the [scan](code-scan.md). The clone is deleted afterwards. With `--repo-path`, that folder is scanned instead.
5. **Gather the breaking-change lines** of all packages.
6. **Migration plan:** build it, then filter it.

Each tool leaves a `provenance` record with its status and time, so the report can say what it is based on. `migration_analysis_completeness` is the share of the migration checks that worked. Without a key, each package's rule extraction counts as not done, so it is below 1.

If the URL is bad or GitHub doesn't know the repository, the dependency list, the per-dependency work and the clone are skipped, since they would fail the same way.

**The migration plan** (`MigrationPlanner.generate_plan`) has up to three kinds of step:

| Priority | From | Limit |
|---|---|---|
| 1, fix code | `confirmed` scan findings, one step per name with up to 3 example places | none |
| 2, review | Breaking-change lines from the notes | 8 in all, 3 per package |
| 3, plan for | Deprecation lines from the notes, unless the scan already found that name | 5 in all, 2 per package |

Effort is `low` up to 2 steps, `medium` up to 6 and `high` above that. Priority 3 steps don't count, but when the LLM filter runs it recounts all the steps left, priority 3 included.

**The filter** (`filter_migration_plan`) shows only the priority 2 steps to the LLM, which picks the ones to keep. It can't add or rewrite any.

## 2. Scoring

`scoring_node` uses the [same formulas](dependencies-and-scoring.md#the-score) as basic mode, then takes any recovery penalty off the confidence. No LLM.

## 3. Critic

`critic_node` runs three fixed checks (`_deterministic_check`). A run fails when:

1. the score is above 80 although a lookup failed
2. the dependency files couldn't be read, yet the dependency score is a perfect 100
3. the risk is `Low` with a critical or high vulnerability

With a key, the LLM is asked too. It can fail a run that passed the fixed checks, but it can't pass one that they failed.

## 4. Recovery

`should_retry_or_report` is the only branch in the graph. It sends a run to recovery only when the critic failed it, at least one failure could pass on a retry (`transient_failed_steps`), and it has retried fewer than 2 times. Everything else goes to the report, because collecting the same data again would give the same answer.

`recovery_node` clears the failure records, adds 0.2 to the confidence penalty and goes back to evidence.

## 5. Report

`report_node` first builds a complete report from the state with no LLM (`_template_report`). With a key, the LLM's version of four fields can replace the template's, one field at a time, and only after a check:

| Field | Kept when |
|---|---|
| `summary` | It names no other risk level, doesn't hide vulnerabilities or claim all is well when it isn't, and has no links or commands. The facts sentence from the state always comes first |
| `key_findings` | Every finding names something the scan found, none is missing, and no severity is lowered |
| `migration_recommendations`, `upstream_breaking_change_hints` | The steps are exactly the plan's steps. They can be reordered and explained, not added, dropped or reworded |

The score, risk, security counts and data quality always come from the state.

- `migration_recommendations` come from the project's own code. `upstream_breaking_change_hints` come only from release notes and still need checking.
- `possible_findings` are listed apart from `key_findings`. When the LLM writes `key_findings`, though, the check requires every scan finding to appear, so possible ones are in there too.
- `data_quality` says what the report rests on: failed steps with reasons, how many findings each source gave, the state of each comparison, and packages whose rules may be incomplete.
- If the critic never passed, the risk reads `Unverified`. If a key lookup failed, `health_score` is null.

## A failing run, step by step

For a repository that doesn't exist: evidence records a permanent failure and skips the per-dependency work, the clone and the scan. Scoring gives more than 80, because zeros (no outdated packages, no vulnerabilities) score well. The critic fails it for exactly that. Nothing could pass on a retry, so it goes straight to the report, which reads `Unverified` with no health score.

If the graph itself raises an error, the [command line](command-line.md) runs basic mode instead.

## Limits

- It needs a GitHub URL. A local folder runs in basic mode only.
- Dependencies are handled one after another, so a big project takes a while.
- A lookup that failed on a passing problem isn't retried when the critic accepts the result anyway.
- There is no step that plans which tools to run: evidence always runs the same list. [DECISIONS.md](../DECISIONS.md#no-planner-step-in-the-agent-graph) says why.
- LLM calls are marked for LangSmith tracing. There is no other tracing.

## Changing this part

| To | Do |
|---|---|
| Collect something new | Add a method to `ToolRegistry` that returns a `status` and never raises. Call it in `evidence_node`, add a `provenance` record and record its failure |
| Add a state key | In both `VersionPilotState` and `create_initial_state` |
| Add a step to the graph | Write the node, then add it and its edges in `build_graph`, wrapped in `with_timing` |
| Add a fixed check | `_deterministic_check`. It must hold with no LLM |
| Add a report field | `_template_report`. If the LLM may write it, add it to `LLM_FIELDS`, give it a check in `_accepted_llm_fields`, and ask for it in `REPORT_SYSTEM` ([a prompt change](prompts-and-llm.md#changing-a-prompt)) |

**Tests:** `test_evidence_node.py`, `test_scoring_node.py`, `test_critic_node.py`, `test_recovery_node.py`, `test_report_node.py`, `test_migration_filter.py`, `test_migration_planner.py`, `test_graph_skeleton.py`, `test_graph_retry_loop.py`, `test_state.py`, `test_tool_registry.py`, `test_clone_repo.py`, `test_telemetry.py`.
