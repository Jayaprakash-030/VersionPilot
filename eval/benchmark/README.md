# Real-upgrade benchmark

`real_upgrades.jsonl` holds 43 real cases where a public Python project fixed its code for a breaking or deprecating dependency upgrade. Each case points at the commit where the developers made the fix, so the lines they changed are a known answer. The benchmark runs VersionPilot on the project as it was just before that commit and checks whether it flags the same lines.

`run_benchmark.py` runs it, `score_benchmark.py` scores it, and the latest numbers are in `results/RESULTS.md`.

## Cases

| Package | Cases | Labelled sites | In scope | Upgrades |
|---|---|---|---|---|
| numpy | 5 | 10 | 10 | 1.23 to 1.24, 1.26 to 2.0 |
| django | 4 | 31 | 31 | 3.2 to 4.0, 4.1 to 5.1, 5.0 to 5.1 |
| werkzeug | 4 | 8 | 4 | 1.0 to 2.1, 2.0 to 2.1, 2.1 to 2.2, 2.3 to 3.0 |
| pandas | 3 | 32 | 23 | 1.5 to 2.0, 2.1 to 2.2 |
| sqlalchemy | 3 | 57 | 43 | 1.4 to 2.0 |
| openai | 3 | 38 | 28 | 0.28 to 1.0 |
| pydantic | 3 | 277 | 174 | 1.10 to 2.0, 2.x to 3.0 |
| pytest | 3 | 3 | 3 | 6.1 to 6.2, 7.2 to 8.0, 7.4 to 8.0 |
| marshmallow | 3 | 87 | 69 | 2.x to 3.0, 3.23 to 4.0 |
| flask | 2 | 21 | 7 | 2.2 to 2.3, 2.3 to 3.1 |
| jinja2 | 2 | 12 | 12 | 2.11 to 3.1, 3.0 to 3.1 |
| langchain | 2 | 3 | 3 | 0.0.350 to 0.1, 0.1 to 0.2 |
| urllib3 | 2 | 18 | 8 | 1.26 to 2.0 |
| scikit-learn | 2 | 5 | 5 | 0.22 to 0.24, 1.1 to 1.2 |
| langchain-community | 1 | 1 | 1 | 0.2 to 0.3 |
| matplotlib | 1 | 1 | 1 | 3.7 to 3.8 |

The projects range from small libraries (dataset, webargs, apispec) to large applications (zulip, redash, Netflix dispatch). 32 cases are removals, 7 are deprecations and 4 are behavior changes. 157 of the 604 labelled sites are in test files. 422 of the 604 sites are in scope (see Change types below).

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
| `change_type` | What kind of change the site is, from the list under Change types |
| `in_scope` | `true` when `change_type` is one VersionPilot is built to catch |
| `scope_reason` | One line on why the site is out of scope; `null` when `in_scope` is `true` |
| `excerpt_before` | The first changed line, trimmed to 160 characters |
| `is_test` | Whether the file is a test file |

## Change types

Every site was tagged by reading the diff at that site in the migration commit, not just the `old_api` text.

In scope (what VersionPilot is built to catch):

| `change_type` | Sites | Meaning |
|---|---|---|
| `removed_api` | 185 | The function, class, module or attribute is gone in `to_version` and the code has to be rewritten (`DataFrame.append`, `openai.ChatCompletion`, `pydantic.error_wrappers`) |
| `renamed_api` | 61 | The old name or import path is gone and the same thing lives under a new one (`force_text` to `force_str`, `np.float_` to `np.float64`, `jinja2.Markup` to `markupsafe.Markup`) |
| `signature_change` | 59 | The API still exists but an argument, or an argument value, it accepted was removed or renamed (`whereclause=`, `method_whitelist=`, `select([...])`, `pytest.warns(None)`) |
| `deprecated_api` | 117 | The API still works in `to_version` but is deprecated there (`@validator`, `class Config`, `CheckConstraint(check=...)`, `np.row_stack`) |

Out of scope:

| `change_type` | Sites | Meaning |
|---|---|---|
| `behavior_change` | 153 | Same name and arguments, different behavior (`Optional[X]` without a default is required in pydantic 2, SQLAlchemy 2 rows are tuples, openai 1.0 responses are objects) |
| `unrelated_cleanup` | 12 | Changed in the same commit but not needed for the upgrade (a dead import branch, a stdlib `json.JSONEncoder`, a helper that still exists) |
| `other` | 17 | A knock-on edit with no call to the upgraded package on the line, such as the project's own class being renamed, or an import of a module that still exists |

102 of the 153 `behavior_change` sites are pydantic 2's `Optional[X]` fields without a default (56 in Netflix dispatch, 46 in Powertools).

## How cases were chosen

1. Searched the history of about 40 well-known permissive Python projects for commits that mention a dependency upgrade or the removed API.
2. Kept a commit only when its message and diff are clearly about one dependency's breaking change, and the changed lines can be pinned down. Commits that only bump a pin, or mix in unrelated rewrites that can't be separated, were dropped.
3. Labelled each changed hunk by matching the removed lines against the old API for that package (for example `np.float_`, `select([...])`, `openai.ChatCompletion`, `Optional[X]` without a default). Hunks in the same commit that are formatting, refactoring or unrelated fixes are left out of the ground truth.
4. Checked a sample of 98 sites against the base commit to confirm each `before_lines` points at the quoted line.

Only references and one-line excerpts are stored, never copies of the projects.

## Notes on specific cases

- `ground_truth_complete` is `false` for 7 cases: `dispatch-pydantic2` (144 files changed, only rule-matched sites labelled), `aider-openai1` and `llm-openai1` (the client rewrite also reshapes streaming and plumbing code), `redash-sqlalchemy2`, `redash-flask3`, `featuretools-pandas2` and `webargs-marshmallow4`. For these, score only recall on the labelled sites; extra findings are not counted as false alarms.
- Some cases fixed a deprecation before the removal shipped (for example `force_text`, `iteritems`, `contextfunction`). Their `to_version` is the release that removed the API.
- `webargs-pytest-yield-fixture` and `mem0-pydantic2-config` are deprecations that have not been removed yet. For `mem0-pydantic2-config` the range is 1.10 to 2.0, the release that deprecated class-based `Config`, since pydantic 3.0 isn't released.
- `flask-restx-werkzeug21-get-json` and `docker-py-urllib3-2` have no in-scope sites, so they only count toward overall recall.
- `dispatch-pydantic2` holds 168 of the 422 in-scope sites. Report in-scope recall with and without it, so one large case doesn't decide the headline.
- `redash-flask3` labels `werkzeug.utils.safe_join`, a Werkzeug API, because the same commit moved Werkzeug to 3.1. A scan of the Flask upgrade alone may not see it.

## Running it

To rerun the whole benchmark and score it:

```
pip install -e ".[api-diff]"
python3 eval/benchmark/run_benchmark.py --mode no_key && python3 eval/benchmark/score_benchmark.py --mode no_key
```

- `--mode no_key` (default) uses no AI: the old-vs-new API comparison plus release-note hints. Findings are tagged `confirmed`, `possible` (matched by method name only) or `notes_hint`, and each is scored on its own and added together.
- `--cases id1 id2` runs only those cases.
- `--output file.jsonl` writes the raw results somewhere else; give the same file to the scorer with `--raw`.
- Reruns are cheap: shallow clones of each case (at its before-fix commit) and the downloaded package versions are kept in `~/.cache/versionpilot-bench` (set `VERSIONPILOT_BENCH_CACHE` or `--cache-dir` to move it) and reused. `--clear-cache` deletes it first. The clones are only read, never run.
- Version labels become exact releases: the newest release in the `from_version` series and the first release in the `to_version` series (numpy `1.26` to `2.0` is 1.26.4 to 2.0.0).
- Results go to `results/raw_<mode>.jsonl` and `results/scores_<mode>.json`, each tagged with `PROMPTS_VERSION`, the VersionPilot commit and the griffe version. The scores file is made from the raw one, so git ignores it.
- `results/false_alarm_review.json` lists findings checked by hand that match no labelled site but are real uses of a removed or deprecated API; the scorer doesn't count those as false alarms.

### The AI modes

| Mode | What it does | Needs |
|---|---|---|
| `llm_rules` | The no-AI findings plus the rules VersionPilot's AI reads from the release notes | An AI key and `GITHUB_TOKEN` |
| `plain_ai` | The baseline to beat: a plain AI model reads the project's files that import the package and says which lines break. No VersionPilot | An AI key |

The key comes from the environment: `VERSIONPILOT_LLM_API_KEY` with `VERSIONPILOT_LLM_PROVIDER` (`openai`, `anthropic` or `gemini`), or `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` / `GEMINI_API_KEY`. `VERSIONPILOT_LLM_MODEL` picks the model. The first line of a run shows the provider and model. Use the same model for both modes, or the comparison says more about the models than about VersionPilot.

These runs cost money, so they are built to be stopped and continued:

- One tiny test question goes out first. A bad key or model name stops the run there.
- Each finished case is saved right away. Running the same command again does only the cases that are left.
- `--fresh` drops the saved results and pays for every case again. Results from another model or another version of the code are refused, not mixed in.
- The run stops after two cases in a row with no answer from the AI.
- `llm_rules` marks a case `notes_failed` and doesn't ask the AI when GitHub refuses the release notes. Without the notes there is nothing for it to read. Run the command again later to retry those cases.
- Each row records the model, the tokens and an estimated cost. The prices are a small table in `versionpilot/agents/llm_client.py`; for a model that isn't in it the cost shows as unknown, unless you set `VERSIONPILOT_LLM_INPUT_USD_PER_1M` and `VERSIONPILOT_LLM_OUTPUT_USD_PER_1M`.

`plain_ai` is by far the larger run: about 700 questions holding 35 million characters of code. `llm_rules` sends at most 8 questions of 6,500 characters per case.

To run on Gemini, even with another provider's key on the machine or in `.env`:

```
export VERSIONPILOT_LLM_PROVIDER=gemini
export VERSIONPILOT_LLM_MODEL=gemini-3.5-flash-lite
read -rs VERSIONPILOT_LLM_API_KEY && export VERSIONPILOT_LLM_API_KEY   # paste the key, press Enter
python3 eval/benchmark/run_benchmark.py --mode llm_rules --cases dataset-sqlalchemy2
```

## Scoring

For each case:

1. Check out `base_commit`.
2. Run VersionPilot for that one package upgrade, `from_version` to `to_version`.
3. A finding is a caught break when its file matches a ground-truth site and its line falls inside `before_lines`, allowing 2 lines either side.
4. **In-scope recall** (the headline number): caught sites divided by sites with `in_scope: true`.
5. **Overall recall**, reported separately: caught sites divided by all sites. This shows what VersionPilot doesn't cover, such as behavior changes.
6. **False alarms**: findings that match no ground-truth site at all, in or out of scope, and that don't point at a real use of a deprecated or removed API of `package` that is still in the code. A finding on an out-of-scope site is not a false alarm. Cases with `ground_truth_complete: false` count no false alarms.
7. Precision: matched findings divided by all findings.
8. Report test-file sites separately, since some tools skip tests.
9. Sum across cases, overall and per package, per `change_kind` and per `change_type`.

The `plain_ai` baseline is scored exactly the same way.

Every result row records `PROMPTS_VERSION` and the last commit that changed `versionpilot/`, so a change to the prompts or the code can be compared with earlier runs on the same cases. Update `results/RESULTS.md` when a change moves the score, and say what got worse as well as what got better.
