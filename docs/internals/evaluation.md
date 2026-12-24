# Evaluation and the benchmark

There are three levels: unit tests check the code, fixture evaluations check quality on small made-up cases, and the benchmark uses real upgrades from open-source projects. The reasons behind the evaluations are in [EVALUATION_PLAN.md](../EVALUATION_PLAN.md), and the results in [EVAL_REPORT.md](../../eval/EVAL_REPORT.md).

## Unit tests

```bash
python -m pytest                    # everything; no network and no keys
python -m pytest tests/unit/test_api_diff.py
```

- `tests/unit/` has a file for nearly every module, `tests/integration/` runs the basic pipeline with fakes, and `tests/behavioral/` checks scoring rules such as "a worse signal never raises the score".
- Every network and LLM call is faked. `tests/conftest.py` turns the version comparison off and points its cache at a temporary folder.
- CI runs the whole suite on Python 3.12 for every pull request into `main`.

## Fixture evaluations

Most scripts run the real code on the cases in `eval/fixtures/`, compare the result with what is expected and print JSON. Scoring runs the tests in `tests/behavioral/`, reliability uses scenarios written in the script, and `run_eval` only records results.

| Command | Checks | LLM key |
|---|---|---|
| `python -m eval.evaluate_scanner eval/fixtures/deprecated_api` | The [code scan](code-scan.md): right name on the right line, with hand-written rules | No |
| `python -m eval.evaluate_scoring` | [Scoring](dependencies-and-scoring.md) behaves consistently | No |
| `python -m eval.evaluate_reliability` | Simulated failures never give a healthy-looking report | No |
| `python -m eval.evaluate_groundedness eval/fixtures/groundedness` | Every claim in an agent report is backed by its evidence | No |
| `python -m eval.evaluate_rules_extractor eval/fixtures/rules_extractor` | The LLM pulls the right [rules](release-notes.md#turning-notes-into-rules-with-the-llm) out of the notes | Yes |
| `python -m eval.evaluate_migrations eval/fixtures/migration_cases` | Notes to rules to scan to plan, on three small projects with a tested fix | Yes |
| `python -m eval.run_eval --repos-file my_repos.txt --output eval/eval_report.json` | Basic mode on a list of GitHub links, one per line | No |

The scanner passes all its fixtures except `wildcard_import_usage`, which is a known limit. The scripts exit normally even when a fixture fails, so read the output: `failed_fixtures`, or the passed count for scoring and reliability.

### Adding a scanner fixture

1. Make a folder under `eval/fixtures/deprecated_api/` with `source.py`, `rules.json` ([the rules shape](code-scan.md#rules-what-the-scan-looks-for)) and `expected.json` (a list of `symbol` and `line`).
2. Run the scanner evaluation.
3. Update the totals in `tests/unit/test_evaluate_scanner.py`, and where they are quoted: `README.md`, `MODEL_CARD.md`, `eval/EVAL_REPORT.md`, `docs/EVALUATION_PLAN.md` and `config/model_registry.json`.

Fixtures don't record `certainty`, so test `confirmed` and `possible` in the unit tests instead.

## The benchmark

`eval/benchmark/real_upgrades.jsonl` holds 43 real upgrades. Each points at the commit where a project fixed its code for a breaking upgrade, so the lines that commit changed are the known answer: 604 places in all. The README's score counts the 422 that VersionPilot is built to catch. A run checks out the code from just before the fix, asks VersionPilot what would break, and compares.

- The fields, how the cases were chosen and how they are scored are in [the benchmark's README](../../eval/benchmark/README.md).
- `test_benchmark_dataset.py` checks the file's format.
- Only the dataset is in the repo so far, not the script that runs it.

## The promotion gate

`config/model_registry.json` records the approved baseline: scoring config, default model and evaluation results. [MODEL_CARD.md](../../MODEL_CARD.md) describes it. Before approving a change to prompts, scoring weights, the default model or an evaluation, run:

```bash
python -m pipelines.promote_model
```

It checks the registry, checks the saved reports for rules extraction, migrations and reliability against fixed thresholds, and runs the evaluation unit tests.

- It fails in a fresh clone, because the saved reports (`eval/*_report.json`) are git-ignored. Create them first with the `--output` commands in [EVAL_REPORT.md](../../eval/EVAL_REPORT.md). Two of the three need an LLM key. For rules extraction add `--runs-per-fixture 3`, since the gate expects 48 runs.
- It doesn't check the weights themselves. After changing them, also run `python -m eval.evaluate_scoring`.
- The expected values are written into `pipelines/promote_model.py`, so approving a new baseline means updating them there, in the registry and in the model card.

## Not built yet

- Evaluations of the prompts themselves ([the plan](../EVALUATION_PLAN.md#prompt-evaluations-planned)).
- A benchmark run with an LLM key, and one with a plain coding AI to compare against.
