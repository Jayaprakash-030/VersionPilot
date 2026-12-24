# Real-upgrade benchmark

`real_upgrades.jsonl` holds 43 real cases where a public Python project fixed its code for a breaking or deprecating dependency upgrade. Each case points at the commit where the developers made the fix, so the lines they changed are a known answer. The benchmark runs VersionPilot on the project as it was just before that commit and checks whether it flags the same lines.

The runner is not built yet. This folder only holds the dataset and how it will be scored.

## Cases

| Package | Cases | Labelled sites | Upgrades |
|---|---|---|---|
| numpy | 5 | 10 | 1.23 to 1.24, 1.26 to 2.0 |
| django | 4 | 31 | 3.2 to 4.0, 4.1 to 5.1, 5.0 to 5.1 |
| werkzeug | 4 | 8 | 1.0 to 2.1, 2.0 to 2.1, 2.1 to 2.2, 2.3 to 3.0 |
| pandas | 3 | 32 | 1.5 to 2.0, 2.1 to 2.2 |
| sqlalchemy | 3 | 57 | 1.4 to 2.0 |
| openai | 3 | 38 | 0.28 to 1.0 |
| pydantic | 3 | 277 | 1.10 to 2.0, 2.x to 3.0 |
| pytest | 3 | 3 | 6.1 to 6.2, 7.2 to 8.0, 7.4 to 8.0 |
| marshmallow | 3 | 87 | 2.x to 3.0, 3.23 to 4.0 |
| flask | 2 | 21 | 2.2 to 2.3, 2.3 to 3.1 |
| jinja2 | 2 | 12 | 2.11 to 3.1, 3.0 to 3.1 |
| langchain | 2 | 3 | 0.0.350 to 0.1, 0.1 to 0.2 |
| urllib3 | 2 | 18 | 1.26 to 2.0 |
| scikit-learn | 2 | 5 | 0.22 to 0.24, 1.1 to 1.2 |
| langchain-community | 1 | 1 | 0.2 to 0.3 |
| matplotlib | 1 | 1 | 3.7 to 3.8 |

The projects range from small libraries (dataset, webargs, apispec) to large applications (zulip, redash, Netflix dispatch). 32 cases are removals, 7 are deprecations and 4 are behavior changes. 157 of the 604 labelled sites are in test files.

## Fields

One JSON object per line.

| Field | Meaning |
|---|---|
| `id` | Unique case name |
| `package` | The upgraded dependency, as its pip name |
| `from_version`, `to_version` | The release boundary that breaks the code: the last version where the old API worked, and the version that removed, deprecated or changed it. These come from the package's release notes, not from the project's own pins. |
| `change_kind` | `removal`, `deprecation` or `behavior_change` |
| `repo_url`, `license` | The project and its license (all permissive: MIT, MIT-0, BSD or Apache-2.0) |
| `project_size` | `small`, `medium` or `large`, a rough size of the codebase |
| `migration_commit` | The commit that fixed the code: `sha`, `url`, `subject`, `date` |
| `base_commit` | The parent of the migration commit. VersionPilot scans this snapshot. |
| `ground_truth_complete` | `false` when the commit has migration changes that are not labelled (see Notes below) |
| `notes` | Anything a scorer should know about the case |
| `ground_truth` | The labelled sites, one per diff hunk |

Each `ground_truth` site has:

| Field | Meaning |
|---|---|
| `file` | Path in the repository |
| `before_lines` | First and last changed line of the old API use, in the base commit |
| `after_lines` | The matching line range in the migration commit, or `null` when the lines were only deleted |
| `old_api`, `new_api` | The API the code used and what replaced it |
| `excerpt_before` | The first changed line, trimmed to 160 characters |
| `is_test` | Whether the file is a test file |

## How cases were chosen

1. Searched the history of about 40 well-known permissive Python projects for commits that mention a dependency upgrade or the removed API.
2. Kept a commit only when its message and diff are clearly about one dependency's breaking change, and the changed lines can be pinned down. Commits that only bump a pin, or mix in unrelated rewrites that can't be separated, were dropped.
3. Labelled each changed hunk by matching the removed lines against the old API for that package (for example `np.float_`, `select([...])`, `openai.ChatCompletion`, `Optional[X]` without a default). Hunks in the same commit that are formatting, refactoring or unrelated fixes are left out of the ground truth.
4. Checked a sample of 98 sites against the base commit to confirm each `before_lines` points at the quoted line.

Only references and one-line excerpts are stored, never copies of the projects.

## Notes on specific cases

- `ground_truth_complete` is `false` for 7 cases: `dispatch-pydantic2` (144 files changed, only rule-matched sites labelled), `aider-openai1` and `llm-openai1` (the client rewrite also reshapes streaming and plumbing code), `redash-sqlalchemy2`, `redash-flask3`, `featuretools-pandas2` and `webargs-marshmallow4`. For these, score only recall on the labelled sites; extra findings are not counted as false alarms.
- Some cases fixed a deprecation before the removal shipped (for example `force_text`, `iteritems`, `contextfunction`). Their `to_version` is the release that removed the API.
- `webargs-pytest-yield-fixture` and `mem0-pydantic2-config` are deprecations that have not been removed yet.

## Scoring plan

For each case:

1. Check out `base_commit` and pin `package` to `to_version` for the scan.
2. Run VersionPilot for that one package upgrade, `from_version` to `to_version`.
3. A finding is a caught break when its file matches a ground-truth site and its line falls inside `before_lines`, allowing 2 lines either side.
4. Report per case: caught breaks (recall), false alarms (findings that match no site), and precision. Report test-file sites separately, since some tools skip tests.
5. Sum across cases, overall and per package and per `change_kind`.

Baseline: run the same cases through a plain coding AI with no VersionPilot, given the same base snapshot and the instruction "find the code that breaks when upgrading `package` from `from_version` to `to_version`". Score it the same way.

Every result row records `PROMPTS_VERSION` from `app/prompts.py`, so a prompt change can be compared against earlier runs on the same cases. The planned API comparison (old vs new package versions) gets its own run tagged the same way, so its effect shows as a before-and-after on the same cases.
