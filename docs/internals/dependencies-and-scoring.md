# Dependencies, health score and risk

This part finds a project's dependencies, checks how old and how vulnerable they are, and turns that into a health score. The score is separate from the [code scan](code-scan.md): breaking lines don't change it.

Everything here is in `app/core/`, which imports nothing from the rest of `app/`.

| File | Job |
|---|---|
| `pipeline.py` | `run_pipeline`: runs every check on a GitHub repo and scores it. Also holds the three part scores |
| `dependency_parser.py` | Reads `requirements.txt` and `pyproject.toml`, from text or from GitHub |
| `local_project.py` | Finds and reads the same files in a local folder |
| `dependency_freshness.py` | Compares each dependency with its latest PyPI release |
| `vulnerability_scanner.py` | Looks up known vulnerabilities on OSV |
| `github_client.py` | Stars, last push, last release and issue counts |
| `risk_scoring.py` | Reads the scoring config, works out the weighted total and the risk label |
| `models.py` | The frozen dataclasses passed between them, such as `DependencySpec` and `HealthReport` |
| `retry.py`, `http.py` | Retries, and the shared User-Agent |

`app/local_scan.py` runs the same checks on a local folder.

## Reading dependency files

A dependency becomes a `DependencySpec`: `name`, `version` (the one version that describes it best) and `specifier` (the full rule).

- **From a folder:** `read_local_dependencies` searches level by level, so the files near the top are found first. It stops at 10,000 folders or 5 seconds and says so. It skips hidden folders, virtual environments and build output, files over 5 MB, and links to files outside the project.
- **From GitHub:** `fetch_dependencies` lists the default branch's file tree and downloads each match.
- Both read at most 20 files (`MAX_MANIFEST_FILES`), nested ones included.

Parsing:

- `parse_requirements_specs` reads the text the way pip does: joined lines, comments, `--hash` and other options, and skips option-only lines such as `-r` or `-e`.
- `parse_pyproject_specs` reads `[project] dependencies`, every optional group, and Poetry's main table. Poetry's `^1.2` and `~1.2` become normal ranges.
- A package listed twice becomes one entry with the rules joined. If two files pin different exact versions, the first file wins.
- `version` is the exact pin when there is one, otherwise the highest lower bound. `>=2.0,<3` gives `2.0`, and `<3` gives none.

## Checking each dependency

- **Freshness** (`check_dependency_freshness`): one PyPI request per dependency that has a version. Each gets a row with `latest_version`, `gap_level` (`major`, `minor`, `patch` or `none`), `outdated` and `status` (`ok`, `unpinned`, `not_found` or `lookup_failed`). By default only a major version behind counts as outdated; `include_gap_levels` in the scoring config changes that.
- **Vulnerabilities** (`fetch_security_metrics`): one batch request to OSV. The counts are **dependencies**, not vulnerabilities: each affected dependency counts once, at its worst severity. `classify_vulnerability` uses the advisory's severity word, then its CVSS v3 score, then falls back to `medium`.

## The score

The weights come from `config/scoring_v1.yaml`.

| Part | Weight | How it is scored, from 100 |
|---|---:|---|
| Activity | 30% | Minus 1 per day since the last push (at most 100), 0.2 per day since the last release (at most 24) and 2 per open issue (at most 40), plus up to 15 for the share of issues closed |
| Dependencies | 40% | Minus the percentage that are outdated |
| Security | 30% | Minus 40 per critical, 20 per high, 8 per medium and 2 per low |

- **Risk** (`determine_risk_level`): 75 or more is `Low`, 50 or more is `Medium`, below that is `High`. A critical or high vulnerability makes it at least `Medium`. If a key lookup failed (GitHub, dependency files, PyPI or OSV), it is `Unknown`.
- **Data completeness** starts at 1.0 and loses the weight of each failed lookup: GitHub 0.35, dependency files 0.30, OSV 0.20, PyPI 0.15. Local folders leave GitHub out and scale up the rest.
- **Confidence** is 0.1 below completeness. For a GitHub repo it is at most 0.5 when the risk is `Unknown`.
- **Local folders** have no GitHub activity, so that part is left out and the other weights are scaled up to fill 100%.

`run_pipeline` returns a `HealthReport`; `analyze_local_project` returns a dict. Both carry the score, the risk, the part scores, the counts, `failed_steps` and `failed_reasons`.

## When something fails

A failed step never stops the run. Its name goes in `failed_steps` and its message in `failed_reasons`, and the risk becomes `Unknown`. Zeros stand in for its numbers, which can make the score look better, not worse. That is why the risk and confidence matter more than the score when a step has failed.

- `transient_failed_steps` lists failures a retry could fix: a timeout, a dropped connection, HTTP 429 or a server error (`is_transient_error`). Agent mode retries only for these. A 403, which GitHub often sends for a rate limit, doesn't count.
- `permanent_failure` is set for a bad URL or a repository GitHub doesn't know.
- When PyPI answers for none of the pinned packages, freshness counts as failed, not as "nothing outdated".
- One package's failed PyPI lookup gives that row `lookup_failed` and nothing more.
- A folder with no dependency file raises `NoDependencyFilesError`, and one where no file can be read raises `DependencyParserError`, because there is nothing to report on.

`run_with_retry` makes 3 tries in all, waiting 0.2 and then 0.4 seconds, and only for problems that can pass. A 404 or 403 is raised at once.

## Limits

- `setup.py`, `setup.cfg`, `Pipfile`, lockfiles and other languages aren't read. Neither are `[dependency-groups]` and Poetry's groups in `pyproject.toml`.
- On a GitHub run, a dependency file that downloads but can't be parsed is ignored without a note. A repo whose only `pyproject.toml` is invalid looks like one with no dependencies. Local runs do report it.
- A failed dependency-file lookup on GitHub is never listed in `transient_failed_steps`, so agent mode doesn't retry for that alone.
- A failed latest-release or closed-issue lookup counts as "none" and isn't recorded.
- OSV's batch reply normally has only vulnerability ids and no severities, so most show as `medium`. Getting the real ones would take one more request per vulnerability.
- A range such as `>=2.0` is checked on OSV as if exactly 2.0 were installed.
- `GITHUB_TOKEN` is sent when reading dependency files and release notes, but the activity lookup in `github_client.py` doesn't send it. That step stays on GitHub's 60-requests-an-hour limit.
- GitHub's open-issue number includes pull requests.
- The GitHub search doesn't skip vendored folders the way the local one does.

## Changing this part

| To | Do |
|---|---|
| Change weights or what counts as outdated | `config/scoring_v1.yaml`. `_parse_simple_yaml` is a small hand-written reader, so a new setting needs code there and in `ScoringConfig` |
| Change a part score | `compute_activity_score`, `compute_dependency_score` or `compute_security_score` in `pipeline.py`. All modes share them |
| Change the risk cut-offs | `risk_level_from_score` in `risk_scoring.py` |
| Read a new dependency file | Add its name to `MANIFEST_FILENAMES`, write a parser that returns `DependencySpec` items, and call it in `fetch_dependencies` and in `_parse_dependency_file` (`local_project.py`) |
| Add a new check | Call it in both `run_pipeline` and `analyze_local_project`. Record its failure, add it to `_CRITICAL_STEPS` if the score means nothing without it, and give it a weight in `compute_data_quality` (they must add up to 1) and in `_LOCAL_STEP_WEIGHTS` |

New weights or cut-offs change the approved baseline, so also follow [the promotion gate](evaluation.md#the-promotion-gate).

**Tests:** `test_pipeline.py`, `test_dependency_parser.py`, `test_local_project.py`, `test_local_scan.py`, `test_dependency_freshness.py`, `test_vulnerability_scanner.py`, `test_github_client.py`, `test_risk_scoring.py`, `test_config_resolution.py`, `test_retry.py`, plus `tests/behavioral/test_scoring_behavior.py` and `tests/integration/test_pipeline_integration.py`.
