"""Checks for the benchmark runner (eval/benchmark/run_benchmark.py): AI runs with a stand-in for the AI, no network."""
from __future__ import annotations

import json

import pytest

from eval.benchmark import run_benchmark as runner
from eval.benchmark import score_benchmark as scorer

SOURCE = "import lib\n\nlib.old_call(1)\nlib.fine(2)\n"
RULES_REPLY = json.dumps([{"symbol": "lib.old_call", "replacement": "lib.new_call", "severity": "high", "note": "gone"}])
PLAIN_REPLY = json.dumps([{"file": "app.py", "line": 3, "api": "lib.old_call", "reason": "removed"}])


def _case(case_id):
    return {
        "id": case_id,
        "package": "lib",
        "from_version": "1.0",
        "to_version": "2.0",
        "change_kind": "removal",
        "base_commit": {"sha": "0" * 40},
        "repo_url": "https://github.com/x/y",
        "ground_truth": [
            {"file": "app.py", "before_lines": [3, 3], "old_api": "lib.old_call", "change_type": "removed_api",
             "in_scope": True, "is_test": False}
        ],
    }


class Bench:
    """What the fakes did and what they should do next."""

    def __init__(self):
        self.asked = []
        self.reply = lambda n: RULES_REPLY
        self.notes = {"status": "ok", "source": "github_release_span", "notes_text": "## 2.0\nRemoved old_call", "fetch_errors": []}


@pytest.fixture
def bench(monkeypatch, tmp_path):
    state = Bench()

    def call(self, system, user, max_tokens=0):
        if "Reply with the word OK" in system:
            return "OK"
        state.asked.append(user)
        answer = state.reply(len(state.asked))
        if isinstance(answer, Exception):
            raise answer
        self._record_usage(1000, 100)
        return answer

    project = tmp_path / "project"
    project.mkdir()
    (project / "app.py").write_text(SOURCE, encoding="utf-8")
    monkeypatch.setattr(runner.LLMClient, "call", call)
    monkeypatch.setattr(runner, "load_cases", lambda: [_case("one"), _case("two"), _case("three")])
    monkeypatch.setattr(runner, "resolve_versions", lambda *a: ("1.0", "2.0"))
    monkeypatch.setattr(runner, "published_versions", lambda package: [])
    monkeypatch.setattr(runner, "checkout", lambda case, repos_dir: project)
    monkeypatch.setattr(runner, "fetch_release_notes_for_range", lambda *a: state.notes)
    monkeypatch.setattr(runner, "app_version", lambda: "code-1")
    for var in (*runner.KEY_VARS, "VERSIONPILOT_LLM_PROVIDER", "VERSIONPILOT_LLM_MODEL", "OPENAI_MODEL",
                "VERSIONPILOT_LLM_INPUT_USD_PER_1M", "VERSIONPILOT_LLM_OUTPUT_USD_PER_1M"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "not-a-real-key")
    monkeypatch.setenv("GITHUB_TOKEN", "not-a-real-token")
    monkeypatch.setenv("VERSIONPILOT_CACHE_DIR", str(tmp_path / "cache"))
    state.output = tmp_path / "raw.jsonl"
    state.run = lambda mode, *extra: runner.main(
        ["--mode", mode, "--cache-dir", str(tmp_path / "cache"), "--output", str(state.output), *extra]
    )
    state.rows = lambda: {r["case_id"]: r for r in map(json.loads, state.output.read_text().splitlines())}
    return state


@pytest.mark.parametrize("mode, reply", [("llm_rules", RULES_REPLY), ("plain_ai", PLAIN_REPLY)])
def test_ai_modes_record_findings_model_tokens_and_cost(bench, capsys, mode, reply):
    bench.reply = lambda n: reply
    assert bench.run(mode) == 0
    row = bench.rows()["one"]
    assert row["status"] == "ok" and row["ai_status"] == "ok"
    assert [(f["file"], f["line"]) for f in row["findings"]] == [("app.py", 3)]
    assert (row["provider"], row["model"]) == ("openai", "gpt-5.4-nano")
    assert row["ai_usage"]["input_tokens"] == 1000 and row["ai_usage"]["output_tokens"] == 100
    assert row["ai_usage"]["estimated_cost_usd"] == pytest.approx(0.000325)
    assert "3,000 input + 300 output tokens, about $" in capsys.readouterr().out


def test_gemini_run_is_named_first_even_with_an_openai_key_around(bench, monkeypatch, capsys):
    monkeypatch.setenv("VERSIONPILOT_LLM_PROVIDER", "gemini")
    monkeypatch.setenv("VERSIONPILOT_LLM_API_KEY", "not-a-real-key")
    assert bench.run("llm_rules") == 0
    assert capsys.readouterr().out.splitlines()[0] == "AI: gemini, gemini-3.5-flash-lite"
    row = bench.rows()["one"]
    assert (row["provider"], row["model"]) == ("gemini", "gemini-3.5-flash-lite")
    assert row["ai_usage"]["estimated_cost_usd"] == pytest.approx(0.00055)


def test_unknown_price_is_not_shown_as_free(bench, monkeypatch, capsys):
    monkeypatch.setenv("VERSIONPILOT_LLM_MODEL", "some-new-model")
    bench.run("llm_rules")
    assert bench.rows()["one"]["ai_usage"]["estimated_cost_usd"] is None
    assert "cost unknown" in capsys.readouterr().out


def test_second_run_does_only_the_cases_that_failed(bench):
    bench.reply = lambda n: RuntimeError("rate limit") if n == 2 else RULES_REPLY
    assert bench.run("llm_rules") == 1
    assert [bench.rows()[c]["status"] for c in ("one", "two", "three")] == ["ok", "ai_error", "ok"]
    bench.reply = lambda n: RULES_REPLY
    assert bench.run("llm_rules") == 0
    assert len(bench.asked) == 4
    assert list(bench.rows()) == ["one", "two", "three"]


def test_trying_one_case_first_keeps_it_for_the_full_run(bench):
    bench.run("llm_rules", "--cases", "two")
    assert list(bench.rows()) == ["two"]
    bench.run("llm_rules")
    assert len(bench.asked) == 3
    bench.run("llm_rules", "--fresh")
    assert len(bench.asked) == 6


def test_run_stops_when_the_ai_keeps_failing(bench):
    bench.reply = lambda n: RuntimeError("no credit left")
    assert bench.run("plain_ai") == 1
    assert list(bench.rows()) == ["one", "two"]
    assert "no credit left" in bench.rows()["one"]["errors"][0]


def test_crash_in_one_case_is_saved_and_the_others_still_run(bench, monkeypatch):
    real = runner.find_import_sites
    calls = []

    def flaky(root, package):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("disk trouble")
        return real(root, package)

    monkeypatch.setattr(runner, "find_import_sites", flaky)
    bench.reply = lambda n: PLAIN_REPLY
    assert bench.run("plain_ai") == 1
    assert [r["status"] for r in bench.rows().values()] == ["error", "ok", "ok"]


def test_results_of_another_model_or_code_version_are_not_mixed(bench, monkeypatch):
    bench.run("llm_rules")
    monkeypatch.setattr(runner, "app_version", lambda: "code-2")
    with pytest.raises(SystemExit, match="--fresh"):
        bench.run("llm_rules")
    monkeypatch.setattr(runner, "app_version", lambda: "code-1")
    monkeypatch.setenv("VERSIONPILOT_LLM_MODEL", "other")
    with pytest.raises(SystemExit, match="--fresh"):
        bench.run("llm_rules")


def test_plain_ai_results_survive_a_change_to_versionpilot(bench, monkeypatch):
    bench.reply = lambda n: PLAIN_REPLY
    bench.run("plain_ai")
    monkeypatch.setattr(runner, "app_version", lambda: "code-2")
    assert bench.run("plain_ai") == 0
    assert len(bench.asked) == 3


def test_refused_release_notes_fail_the_case_without_asking_the_ai(bench):
    bench.notes = {**bench.notes, "source": "pypi_description", "fetch_errors": ["github releases page 1: HTTP 403"]}
    assert bench.run("llm_rules") == 1
    assert bench.asked == []
    assert bench.rows()["one"]["status"] == "notes_failed"
    assert "HTTP 403" in bench.rows()["one"]["errors"][0]


def test_project_without_github_releases_still_runs(bench):
    bench.notes = {**bench.notes, "fetch_errors": ["github releases page 1: HTTP 404", "changelog NEWS.md: HTTP 403"]}
    assert bench.run("llm_rules") == 0


def test_no_key_mode_still_scores_when_notes_are_refused(bench):
    bench.notes = {**bench.notes, "fetch_errors": ["github releases page 1: HTTP 403"]}
    assert bench.run("no_key") == 0
    assert bench.asked == [] and "ai_usage" not in bench.rows()["one"]


def test_missing_key_or_token_stops_before_any_case(bench, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN")
    with pytest.raises(SystemExit, match="GITHUB_TOKEN"):
        bench.run("llm_rules")
    monkeypatch.delenv("OPENAI_API_KEY")
    with pytest.raises(SystemExit, match="AI key"):
        bench.run("plain_ai")
    assert not bench.output.exists()


def test_bad_key_stops_before_any_case(bench, monkeypatch, capsys):
    def refuse(self, *a, **k):
        raise RuntimeError("OpenAI call failed after 3 attempts: 401")

    monkeypatch.setattr(runner.LLMClient, "call", refuse)
    with pytest.raises(SystemExit, match="401"):
        bench.run("plain_ai")
    assert capsys.readouterr().out == "AI: openai, gpt-5.4-nano\n"


def test_cut_off_plain_ai_answer_keeps_what_was_complete(bench):
    bench.reply = lambda n: PLAIN_REPLY[:-1] + ', {"file": "app.py", "li'
    assert bench.run("plain_ai") == 0
    row = bench.rows()["one"]
    assert row["ai_status"] == "partial" and len(row["findings"]) == 1


def test_long_file_is_split_and_no_line_is_lost(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "PLAIN_AI_CHUNK_CHARS", 200)
    (tmp_path / "big.py").write_text("\n".join(f"value_{i} = {i}" for i in range(60)), encoding="utf-8")
    (tmp_path / "small.py").write_text("x = 1", encoding="utf-8")
    chunks = runner.plain_ai_chunks(tmp_path, ["big.py", "small.py"])
    text = "".join(chunks)
    assert len(chunks) > 1 and all(chunk.startswith("### ") for chunk in chunks)
    assert all(f"{i + 1}: value_{i} = {i}\n" in text for i in range(60))
    assert "### small.py\n1: x = 1\n" in text


def test_scorer_reports_the_model_cost_and_cases_left_out(bench):
    bench.reply = lambda n: RuntimeError("down") if n == 2 else RULES_REPLY
    bench.run("llm_rules")
    raw = scorer.load_raw(bench.output)
    report = scorer.build_report([_case("one"), _case("two"), _case("three"), _case("four")], raw, {})
    assert report["meta"]["model"] == "gpt-5.4-nano"
    assert report["ai_usage"]["input_tokens"] == 2000
    assert [c["case_id"] for c in report["cases_failed"]] == ["two"]
    assert report["cases_missing"] == ["four"]
    assert report["tiers"]["confirmed"]["with_dispatch"]["overall"]["in_scope_caught"] == 2
