"""Scorer checks for the real-upgrade benchmark (eval/benchmark/scoring.py), on tiny made-up cases."""
from __future__ import annotations

import json

from eval.benchmark.scoring import (
    DISPATCH_CASE,
    finding_key,
    finding_matches_site,
    load_review,
    score_case,
    score_run,
    select_tier,
    summarize,
)


def _site(file="pkg/a.py", lines=(10, 12), in_scope=True, change_type="removed_api", is_test=False):
    return {
        "file": file,
        "before_lines": list(lines),
        "old_api": "np.float",
        "change_type": change_type,
        "in_scope": in_scope,
        "is_test": is_test,
    }


def _case(case_id="c1", sites=None, complete=True, package="numpy", kind="removal"):
    return {
        "id": case_id,
        "package": package,
        "change_kind": kind,
        "ground_truth_complete": complete,
        "ground_truth": sites if sites is not None else [_site()],
    }


def _finding(file="pkg/a.py", line=10, certainty="confirmed", symbol="numpy.float"):
    return {"file": file, "line": line, "certainty": certainty, "symbol": symbol}


# ---------------------------------------------------------------- matching


def test_line_inside_range_matches():
    assert finding_matches_site(_finding(line=11), _site())


def test_tolerance_of_two_lines_each_side():
    site = _site(lines=(10, 12))
    assert finding_matches_site(_finding(line=8), site)
    assert finding_matches_site(_finding(line=14), site)
    assert not finding_matches_site(_finding(line=7), site)
    assert not finding_matches_site(_finding(line=15), site)


def test_custom_tolerance():
    assert not finding_matches_site(_finding(line=9), _site(lines=(10, 10)), tolerance=0)


def test_other_file_never_matches():
    assert not finding_matches_site(_finding(file="pkg/b.py"), _site())


def test_path_forms_are_normalised():
    assert finding_matches_site(_finding(file="./pkg/a.py"), _site())
    assert finding_matches_site(_finding(file="pkg\\a.py"), _site())


def test_bad_line_does_not_match():
    assert not finding_matches_site({"file": "pkg/a.py", "line": None}, _site())


# ---------------------------------------------------------------- one case


def test_score_case_counts_caught_and_false_alarms():
    case = _case(sites=[_site(lines=(10, 10)), _site(lines=(40, 41), in_scope=False)])
    result = score_case(case, [_finding(line=10), _finding(line=100)])
    assert result["caught_count"] == 1
    assert result["in_scope_count"] == 1 and result["in_scope_caught"] == 1
    assert result["matched_findings"] == 1
    assert result["false_alarms"] == 1


def test_finding_on_out_of_scope_site_is_not_a_false_alarm():
    case = _case(sites=[_site(lines=(40, 40), in_scope=False)])
    result = score_case(case, [_finding(line=40)])
    assert result["false_alarms"] == 0
    assert result["caught_count"] == 1 and result["in_scope_count"] == 0


def test_incomplete_answer_key_counts_no_false_alarms():
    result = score_case(_case(complete=False), [_finding(line=500)])
    assert result["false_alarms"] == 0
    assert len(result["unmatched_findings"]) == 1


def test_review_marks_real_use():
    case = _case()
    stray = _finding(line=500)
    review = {finding_key("c1", stray): "real_use"}
    result = score_case(case, [stray], review)
    assert result["false_alarms"] == 0 and result["real_unlabelled_uses"] == 1


def test_one_finding_can_catch_two_overlapping_sites():
    case = _case(sites=[_site(lines=(10, 10)), _site(lines=(11, 11))])
    result = score_case(case, [_finding(line=10)])
    assert result["caught_count"] == 2 and result["matched_findings"] == 1


# ---------------------------------------------------------------- tiers and totals


def test_select_tier():
    found = [_finding(certainty="confirmed"), _finding(certainty="possible"), _finding(certainty="notes_hint")]
    assert len(select_tier(found, "confirmed")) == 1
    assert len(select_tier(found, "confirmed+possible")) == 2
    assert len(select_tier(found, "all_hints")) == 3


def test_summarize_recall_precision_and_groups():
    a = score_case(_case("a", [_site(lines=(10, 10)), _site(lines=(20, 20), change_type="renamed_api")]), [_finding(line=10), _finding(line=90)])
    b = score_case(_case("b", [_site(lines=(5, 5), in_scope=False, is_test=True)], package="django"), [])
    summary = summarize([a, b])
    overall = summary["overall"]
    assert overall["in_scope_sites"] == 2 and overall["in_scope_caught"] == 1
    assert overall["in_scope_recall"] == 0.5
    assert overall["sites"] == 3 and overall["overall_recall"] == round(1 / 3, 4)
    assert overall["false_alarms"] == 1
    assert overall["precision"] == 0.5
    assert summary["by_package"]["numpy"]["in_scope_recall"] == 0.5
    assert summary["by_change_type"]["renamed_api"]["in_scope_caught"] == 0
    assert summary["test_sites"]["sites"] == 1


def test_summary_without_cases_has_no_ratios():
    overall = summarize([])["overall"]
    assert overall["in_scope_recall"] is None and overall["precision"] is None


def test_score_run_excludes_dispatch_and_counts_failed_cases_as_missed():
    cases = [_case("ok"), _case(DISPATCH_CASE), _case("failed")]
    results = {"ok": [_finding(line=10)], DISPATCH_CASE: [_finding(line=10)]}
    scored, with_d, without_d = score_run(cases, results, "confirmed")
    assert len(scored) == 3
    assert with_d["overall"]["in_scope_caught"] == 2 and with_d["overall"]["in_scope_sites"] == 3
    assert without_d["overall"]["in_scope_caught"] == 1 and without_d["overall"]["in_scope_sites"] == 2


def test_load_review(tmp_path):
    assert load_review(tmp_path / "missing.json") == {}
    path = tmp_path / "review.json"
    path.write_text(json.dumps({"k1": "real_use", "k2": {"verdict": "false_alarm", "why": "x"}}))
    assert load_review(path) == {"k1": "real_use", "k2": "false_alarm"}


# ---------------------------------------------------------------- version labels (runner)


def test_resolve_versions_picks_last_old_and_first_new():
    from packaging.version import Version

    from eval.benchmark.run_benchmark import resolve_versions

    versions = [Version(v) for v in ("1.25.0", "1.26.0", "1.26.4", "2.0.0", "2.0.1", "2.1.0")]
    assert resolve_versions("1.26", "2.0", versions) == ("1.26.4", "2.0.0")
    assert resolve_versions("1.x", "2.1", versions) == ("1.26.4", "2.1.0")


def test_resolve_versions_unreleased_target_raises():
    import pytest
    from packaging.version import Version

    from eval.benchmark.run_benchmark import resolve_versions

    with pytest.raises(ValueError, match="no release"):
        resolve_versions("2.x", "3.0", [Version("2.0.0"), Version("2.9.1")])
