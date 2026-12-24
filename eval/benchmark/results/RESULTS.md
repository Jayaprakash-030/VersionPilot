# Benchmark results: no-AI mode

VersionPilot catches **62.8% of the in-scope breaks (265 of 422)**, with **244 false alarms**. Without Netflix dispatch it catches **39.8% (101 of 254)**. That is the API comparison plus name-only "possible" matches, with no AI. About 1 in 3 of its findings points at a real break.

## Latest change: arguments of functions in private files

VersionPilot now also reports changed arguments when a function is written in a private file (`pkg/_impl.py`) but imported from a public place (`pkg.func`). Nothing else differs between these two runs.

| Confirmed + possible | Before | After |
|---|---|---|
| In-scope recall | 62.8% (265/422) | 62.8% (265/422) |
| In-scope recall without dispatch | 39.8% (101/254) | 39.8% (101/254) |
| Signature changes found | 16 of 59 | 16 of 59 |
| False alarms | 197 | **244** |
| Precision | 39.6% | **34.6%** |
| Findings | 873 | 920 |

- **What got better:** nothing in this score. The change catches none of the 43 signature changes that were missed before.
- **What got worse:** 47 more false alarms, all in the two scikit-learn cases, so precision fell by 5 points. No earlier finding was lost.
- **What the 47 are:** real changes in scikit-learn on lines the fix commits left alone, so they count as false alarms here. 45 are `Ridge(...)` calls that rely on `tol`, whose default went from 0.001 to 0.0001 in 1.2. They are low severity and marked `possible`. The other 2 are `load_iris(True)` and a `make_blobs` call, which pass by position an argument that is keyword-only from 0.24. They are marked `confirmed`.
- **Tried and left out:** also reporting methods removed from classes in private files. It added 30 more false alarms, found nothing, and most were matched by name only (`classes_`, `shuffle`).

The sections below describe the earlier round, before this change. "This run" there means the run with 197 false alarms.

## The earlier round: before and after

Confirmed + possible findings (the headline tier):

| | First run | This run |
|---|---|---|
| In-scope recall | 36.5% (154/422) | **62.8% (265/422)** |
| In-scope recall without dispatch | 33.1% (84/254) | **39.8% (101/254)** |
| Overall recall | 27.5% (166/604) | 46.5% (281/604) |
| False alarms | 843 | **197** |
| Precision | 10.3% | 39.6% |
| Findings | 2,698 | 873 |

All three tiers in this run:

| | In-scope recall | Without dispatch | Overall recall | False alarms | Precision |
|---|---|---|---|---|---|
| Confirmed only | 60.4% (255/422) | 35.8% (91/254) | 44.7% (270/604) | 95 | 54.1% |
| Confirmed + possible | **62.8% (265/422)** | **39.8% (101/254)** | 46.5% (281/604) | 197 | 39.6% |
| Plus release-note hints | 62.8% (265/422) | 39.8% (101/254) | 46.7% (282/604) | 421 | 23.9% |

- All 43 cases ran. `mem0-pydantic2-config` now runs: its range is pydantic 1.10 to 2.0, the release that deprecated class-based `Config` (3.0 isn't released).
- Release-note hints still catch nothing extra (one site overall) and add 224 false alarms, so they stay out of the headline. In VersionPilot itself they only mark lines for the judge to look at first; they never become findings.
- Test files: 20.2% in-scope recall in tests and 79.5% everywhere else.

## What each fix did

1. **Follow imported names to every use: +120 in-scope sites (+26 without dispatch), +73 false alarms.** After `from django.utils.encoding import force_text`, every later `force_text(...)`, `@validator(...)` and `class X(BaseModel)` line is flagged, not just the import. Measured by rerunning the scan with only this change turned off: 145 of 422 and 124 false alarms without it. Each use line is its own finding, since each one has to be edited.
2. **Moved names that still import aren't "removed": numpy false alarms 290 to 3.** `np.sum`, `np.ones` and `np.linalg.norm` still resolve in numpy 2, so they're no longer flagged. Old paths served by a forwarding `__getattr__` (`numpy.core.*`) and names re-exported from a deprecated module (pydantic 2's `pydantic.validator`) are kept as low-severity deprecations, which keeps the pydantic `validator` imports caught.
3. **Changed defaults only when they can matter: pandas false alarms 291 to 18.** A new default that's a placeholder (`lib.no_default`, `_NoArg.NO_ARG`), a change to or from `None`, or the same value written another way is ignored. What's left is low severity and `possible`.
4. **Lost parent class: SQLAlchemy false alarms 66 to 20, marshmallow 66 to 21, Werkzeug 31 to 4.** Uses of a class that lost a parent class aren't flagged any more. Only members the class got from that parent and no longer has are reported, and the class's argument checks run again.
5. **Release-note hints:** left as their own tier, outside the headline and VersionPilot's findings (see above).

Trade-off: 10 in-scope sites the first run caught are now missed. All 10 were lucky hits: a noisy rule (`pandas.Series` defaults, `pandas.RangeIndex`, `marshmallow.Schema`'s lost parent) fired on a line next to the real break. 7 are in `featuretools-pandas2` and 3 in `webargs-marshmallow4`, both cases with an incomplete answer key.

## By change type (in scope)

| Change type | First run | This run |
|---|---|---|
| Removed API | 93 of 185 (50%) | 164 of 185 (89%) |
| Renamed API | 29 of 61 (48%) | 50 of 61 (82%) |
| Deprecated API | 16 of 117 (14%) | 35 of 117 (30%) |
| Signature change | 16 of 59 (27%) | 16 of 59 (27%) |

## By package (confirmed + possible)

| Package | In scope | All sites | False alarms (before to after) |
|---|---|---|---|
| django | 26 of 31 | 26 of 31 | 17 to 30 |
| flask | 3 of 7 | 3 of 21 | 0 to 0 |
| jinja2 | 12 of 12 | 12 of 12 | 3 to 21 |
| langchain | 1 of 3 | 1 of 3 | 0 to 2 |
| langchain-community | 0 of 1 | 0 of 1 | 5 to 0 |
| marshmallow | 0 of 69 | 0 of 87 | 66 to 21 |
| matplotlib | 0 of 1 | 0 of 1 | 2 to 2 |
| numpy | 3 of 10 | 3 of 10 | 290 to 3 |
| openai | 21 of 28 | 22 of 38 | 3 to 3 |
| pandas | 10 of 23 | 10 of 32 | 291 to 18 |
| pydantic | 166 of 174 | 179 of 277 | 43 to 42 |
| pytest | 0 of 3 | 0 of 3 | 0 to 0 |
| scikit-learn | 5 of 5 | 5 of 5 | 5 to 17 |
| sqlalchemy | 14 of 43 | 16 of 57 | 66 to 20 |
| urllib3 | 0 of 8 | 0 of 18 | 21 to 14 |
| werkzeug | 4 of 4 | 4 of 8 | 31 to 4 |

## The 197 false alarms left

- By marking: 95 confirmed and 102 possible on complete answer keys (70 of the possible ones are name-only method matches, 32 are changed defaults).
- Most common: `jinja2.utils.Markup` (18), `django.conf.urls.url` (13), `pydantic.Field` (13), `marshmallow.ValidationError.fields` (13), `urllib3.HTTPResponse` (13), `GenericForeignKey.column` (10), `Styler.precision` (9), `pydantic.validator` (9), `sklearn.datasets.load_boston` (8).
- Some of these look like real uses of a removed API that the fix commit didn't touch (for example more `url()` and `load_boston` calls). Only the 54 findings in `false_alarm_review.json` were checked by hand, so they still count as false alarms here. Rising counts in django, jinja2 and scikit-learn come from fix 1 finding more uses of the same names.

## What's still missed

- **Only in the release notes (largest group):** marshmallow 4's "don't use `fields.Field()` directly", SQLAlchemy 2.0 call shapes (`select([...])`, `execute("SQL")`), `pytest.warns(None)`, `freq="M"`. The AI rules mode is for these, and it needs a key.
- **Deprecations that only warn at run time:** `np.row_stack`, `GroupBy.grouper`, SQLAlchemy's `Query.get()`, `@pytest.yield_fixture`. The comparison sees no change.
- **Names an old version only served through `__getattr__`:** `np.float`, `np.int`, `pd.Int64Index`.
- **Methods on objects whose class is unknown:** `df.append` on an untyped variable, `ax.stem(use_line_collection=...)`.
- **Signature changes on subclasses:** influxdb's own `WritesRetry(method_whitelist=...)`.

**Not run:** the AI rules-extraction mode (`llm_rules`) and the plain coding AI baseline (`plain_ai`). Both need an AI key, and none was used here.

## How this was run

- Latest run: branch `fix/token-and-private-files` at 66ced1a, griffe 2.5.0, on Dec 24, 2026. `raw_no_key.jsonl` holds this run.
- Earlier round: branch `wave4/scan-fixes` at edafd21. A rerun on main at 452ea28 gave the same findings in all 43 cases. Prompts version 1.4, griffe 2.5.0. Run on Dec 24, 2026.
- `python3 eval/benchmark/run_benchmark.py --mode no_key && python3 eval/benchmark/score_benchmark.py --mode no_key`, with clones and package downloads reused from the cache folder.
- Versions: the newest release of the dataset's `from_version` series and the first release of its `to_version` series (for example numpy 1.26.4 to 2.0.0).
- Matching: a finding matches a site when the file is the same and its line is inside the site's line range, give or take 2 lines.
- GitHub's API was blocked from here (HTTP 403), so most cases only got PyPI's project description as release notes. That only affects the hints tier.
- The fix 1 figure comes from rerunning the scan with imported-name following turned off and everything else the same. The first-run numbers are from main at f405237 (see this file's history).
- Files: `raw_no_key.jsonl` (every finding per case) and `false_alarm_review.json` (the 54 findings checked by hand). `score_benchmark.py` makes `scores_no_key.json` (all numbers, per case and per site) from the raw file.
