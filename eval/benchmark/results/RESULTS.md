# Benchmark results: no-AI mode

VersionPilot caught **36.5% of the in-scope breaks (154 of 422)**, or **33.1% (84 of 254) without Netflix dispatch**. That is the API comparison plus name-only "possible" matches, with no AI. About 1 in 10 of its findings point at a real break.

| | In-scope recall | Without dispatch | Overall recall | False alarms | Precision |
|---|---|---|---|---|---|
| Confirmed only | 34.1% (144/422) | 29.1% (74/254) | 25.7% (155/604) | 774 | 9.4% |
| Confirmed + possible | **36.5% (154/422)** | **33.1% (84/254)** | 27.5% (166/604) | 843 | 10.3% |
| Plus release-note hints | 36.5% (154/422) | 33.1% (84/254) | 27.7% (167/604) | 1,030 | 9.0% |

- Run on 42 of the 43 cases. `mem0-pydantic2-config` couldn't run, because its target (pydantic 3.0) isn't on PyPI yet. Its 2 sites count as missed.
- The release-note hints caught nothing the API comparison missed and added 187 false alarms. Here, GitHub's API was blocked, so 27 of the 42 cases only got PyPI's project description in place of real release notes. The other 15 got changelog files.
- Test files do worse: 26.9% in-scope recall in tests and 40.3% everywhere else.
- Precision only counts the 35 cases with a complete answer key. 54 findings that matched no labelled site were checked by hand and are real uses of a removed or deprecated API that the fix commit didn't touch (listed in `false_alarm_review.json`), so they don't count as false alarms.

**Not run:** the AI rules-extraction mode (`llm_rules`) and the plain coding AI baseline (`plain_ai`). Both need an AI key, and none was used here. The runner supports both: set a key in the environment and run `--mode llm_rules` or `--mode plain_ai`.

## By change type (in scope)

| Change type | Caught |
|---|---|
| Removed API | 93 of 185 (50%) |
| Renamed API | 29 of 61 (48%) |
| Signature change | 16 of 59 (27%) |
| Deprecated API | 16 of 117 (14%) |

## By package (confirmed + possible)

| Package | In scope | All sites | False alarms |
|---|---|---|---|
| django | 9 of 31 | 9 of 31 | 17 |
| flask | 3 of 7 | 3 of 21 | 0 |
| jinja2 | 8 of 12 | 8 of 12 | 3 |
| langchain | 1 of 3 | 1 of 3 | 0 |
| langchain-community | 0 of 1 | 0 of 1 | 5 |
| marshmallow | 3 of 69 | 10 of 87 | 66 |
| matplotlib | 0 of 1 | 0 of 1 | 2 |
| numpy | 3 of 10 | 3 of 10 | 290 |
| openai | 20 of 28 | 21 of 38 | 3 |
| pandas | 17 of 23 | 17 of 32 | 291 |
| pydantic | 70 of 174 | 71 of 277 | 43 |
| pytest | 0 of 3 | 0 of 3 | 0 |
| scikit-learn | 3 of 5 | 3 of 5 | 5 |
| sqlalchemy | 13 of 43 | 16 of 57 | 66 |
| urllib3 | 0 of 8 | 0 of 18 | 21 |
| werkzeug | 4 of 4 | 4 of 8 | 31 |

## What to fix next, by in-scope misses recovered

1. **Follow imported names to every place they're used: +130 sites (+33 without dispatch), measured.** After `from django.utils.encoding import force_text`, the scanner flags the import line but not the later `force_text(...)` calls, `@validator` decorators or `ErrorWrapper(...)` calls. It only follows names written with a dot (`np.float_`). Re-running the scan with bare names followed too took in-scope recall from 154 to 284 of 422 (67%), and from 84 to 117 of 254 without dispatch. It also adds about 270 false alarms, mostly more uses of the noisy rules listed under false alarms below.
2. **Treat deprecation warnings in the package's own code as findings: up to 14 sites, estimated.** When an API still exists but warns, the comparison sees no change. Examples: `np.row_stack`, `GroupBy.grouper`, SQLAlchemy's `Query.get()` and `declarative_base`, `@pytest.yield_fixture`, marshmallow's `Field.fail()`, `CheckConstraint(check=...)`. Most of these are a `warnings.warn(..., DeprecationWarning)` call or a `@deprecated` decorator that griffe can see.
3. **Read names served by a module's `__getattr__`: up to 10 sites, estimated.** `np.float`, `np.int`, `np.bool` (numpy 1.24), `pd.Int64Index`, `flask._app_ctx_stack` and the old `langchain.*` integration imports all come from a module-level `__getattr__`, which a static read can't list. The removal is real, but the comparison never sees the old name.

The biggest group left after fix 1 (83 sites) is only described in release notes or docs, with no code change the comparison can see. That covers marshmallow 4's "don't use `fields.Field()` directly" (53 sites), SQLAlchemy 2.0 call shapes such as `select([...])`, `execute("SQL")` and `whereclause=` (22 sites), `pytest.warns(None)` and `freq="M"`. That's the job of the AI rules mode, which needs a key.

Smaller groups: 13 sites call a subclass of a package class (influxdb's own `WritesRetry(method_whitelist=...)`, marshmallow `MySchema(context=...)`), 10 call a removed method on an object whose class isn't known (`df.append`, `ax.stem(use_line_collection=...)`, `db.engine.execute`), and 4 name the API only inside a string (`getattr(exc, "model")`).

## False alarms (all three tiers, complete answer keys)

| Cause | False alarms |
|---|---|
| numpy 2.0 moved `numpy.core` to `numpy._core`, so `np.sum`, `np.ones`, `np.linalg.norm` and the like look removed although they still work | 283 |
| A changed default only, such as `pd.Series(copy=...)` or `read_csv` (low severity, every call flagged) | 280 |
| "Lost a parent class" on a class the code only uses normally (`sqlalchemy.Integer`, `marshmallow.Schema`, `urllib3.Retry`) | 188 |
| Release-note hints that only matched the package's name | 187 |
| Possible (name-only) matches on the wrong object | 69 |
| Other | 23 |

Fixes for precision, which recall ranking above doesn't cover:
- Check that a removed path's public name still resolves in the new version before calling it removed (numpy's move alone is 283 false alarms).
- Don't flag every call for a changed default, or show those separately.
- Don't turn "lost a parent class" and "changed kind" into rules that flag every use. These rules also block the argument checks on the same class, which is why `Retry(method_whitelist=...)` is never checked.
- Skip relative imports: `from .pydantic import validator` in powertools is the project's own module but matches the `pydantic.validator` rule.

## Cases that didn't run or got partial results

- `mem0-pydantic2-config`: pydantic 3.0 isn't released, so there's nothing to compare against.
- Partial comparisons (results still used): numpy and scikit-learn have compiled modules with no type stubs, and the SQLAlchemy 1.4 to 2.0 change list was cut at its 3,000-change limit.
- All 42 project checkouts and all 16 package downloads worked.

## How this was run

- VersionPilot code: main at f405237 (its `app/` folder last changed in 8adca14). Prompts version 1.4, griffe 2.5.0. Run on Dec 24, 2026.
- `python3 eval/benchmark/run_benchmark.py --mode no_key`, then `python3 eval/benchmark/score_benchmark.py --mode no_key`.
- Versions: the newest release of the dataset's `from_version` series and the first release of its `to_version` series (for example numpy 1.26.4 to 2.0.0).
- Matching: a finding matches a site when the file is the same and its line is inside the site's line range, give or take 2 lines.
- The fix 1 figure comes from re-running the scan with that change patched in for the run only; VersionPilot's code is unchanged. Fixes 2 and 3 are counts of the missed sites they would cover, not re-runs.
- Files: `raw_no_key.jsonl` (every finding per case), `scores_no_key.json` (all numbers, per case and per site), `false_alarm_review.json` (the 54 findings checked by hand).
