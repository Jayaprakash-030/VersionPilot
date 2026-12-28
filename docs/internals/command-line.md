# The command line and saved reports

`versionpilot` starts at `main` in `versionpilot/main.py`. It decides which kind of check to run, runs it, and saves a JSON report. What each option does is in [USAGE.md](../USAGE.md#command-line-options).

## Which path a run takes

`is_remote_target` (in `versionpilot/local_scan.py`) looks at the target:

| Target | Path |
|---|---|
| A folder (the default is the current one) | `run_local`, then `analyze_local_project` |
| A GitHub link | `run_pipeline` ([basic mode](dependencies-and-scoring.md)) |
| A GitHub link with `--mode agent` | `run_graph` ([agent mode](agent-mode.md)) |

**A local folder.** `run_local` prints the project, its outdated packages, the score and the risk. With `--api-diff`, `compare_outdated_apis` compares each outdated package's versions (up to 20), scans the folder with those rules, and adds an `api_diff` section with the lines that break. Agent mode isn't available here and exits with code 2. A folder with no readable dependency file exits with code 1.

**A GitHub link.** `main` warns when `GITHUB_TOKEN` isn't set, looks for a report it can reuse, runs the check and writes the report. If agent mode raises an error, it runs basic mode instead and marks the report with `agent_fallback: true` and `agent_error`.

## Saved reports

Reports go to `artifacts/<run_id>.json`, with `-agent` or `-local` added to the name for those modes, or to the `--output` path. The run id is a hash of the target and the config version, so the same check always has the same file.

A GitHub run reuses its saved report when all of these hold (`build_cache_key` and `load_cached_report`):

- the link, mode, `--repo-path`, config file contents and, in agent mode, the LLM provider and model are the same
- `failed_steps` was empty. Failed release notes, rules or comparisons don't count here, so such a report is still reused
- it isn't a basic report saved after agent mode failed

`--force` skips the saved report, and so does `--output`. Local runs always recompute.

There is no time limit on a saved report. It is reused even if the project has new commits or a new release has come out since, and also after you change VersionPilot's own code, so **use `--force` when testing a change** on a GitHub link.

Two other things are saved, both in the user's cache folder: [downloaded packages and finished comparisons](version-comparison.md#step-by-step).

## Finding the config

`--config` defaults to `config/scoring_v1.yaml`. `_resolve_config_path` tries the path as given, then the repo checkout, then the copy bundled in the installed package (`versionpilot/_config`), so the command works from any folder.

## Changing this part

- **A new option:** add it in `parse_args`, then to the options in [USAGE.md](../USAGE.md#command-line-options). If it changes a GitHub run's result, add it to `build_cache_key`, or an old report is returned.
- **A new report field:** agent reports are built in `_template_report` ([agent mode](agent-mode.md)), local ones in `analyze_local_project`, basic ones from `HealthReport`.

**Tests:** `test_main.py`, `test_main_local.py`, `test_main_llm_note.py`, `test_main_token_warning.py`.
