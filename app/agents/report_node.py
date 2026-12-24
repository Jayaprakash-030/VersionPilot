"""The report node: the last step of the agent pipeline, which writes the final report.

In LangGraph (a library for wiring the steps of an AI workflow into a graph), a
node is one step and the state is the shared dictionary every node reads and
updates. This node runs after the critic passes, or after the retry limit is
reached. It asks an LLM (large language model) to write the report, then keeps
each LLM field only if it is well formed and backed by the evidence in the
state, and fills any other field from the non-LLM template. The numbers (score,
risk label, data quality) always come from the state. It writes final_report.
Main entry point: report_node; _template_report builds the non-LLM version.
"""

from __future__ import annotations

import json
import re

from app.agents.state import VersionPilotState
from app.agents.llm_client import LLMClient, merge_llm_usage

_SYSTEM_PROMPT = """\
You are a dependency health report writer. Generate a structured report based ONLY on
the evidence provided. Never invent findings. Every recommendation must reference a
specific signal from the data.

Return JSON only — no explanation.

Output format:
{
  "summary": "2-3 sentence overall assessment",
  "health_score": <number from state>,
  "risk_level": "<string from state>",
  "key_findings": [
    {"finding": "...", "evidence": "...", "severity": "high|medium|low"}
  ],
  "migration_recommendations": [
    {"action": "...", "priority": "high|medium|low", "reason": "..."}
  ],
  "upstream_breaking_change_hints": [
    {"action": "...", "priority": "high|medium|low", "reason": "..."}
  ],
  "data_quality": {
    "completeness": <float>,
    "confidence": <float>,
    "failed_steps": [...],
    "migration_analysis_completeness": <float>,
    "migration_analysis_failed_steps": [...]
  }
}

Rules:
- key_findings must cite specific values from the data (scores, counts, package names).
- migration_recommendations must include only verified, code-grounded migration steps.
- upstream_breaking_change_hints may include unverified release-note-derived review items.
- If there are no findings, key_findings must be [].
- If there are no migration steps, migration_recommendations must be [].
- If there are no unverified release-note hints, upstream_breaking_change_hints must be [].
- health_score and risk_level must be passed through exactly as given.
"""


_LEVELS = {"high", "medium", "low"}

# Report fields the LLM may write; every other field comes from the state.
LLM_FIELDS = (
    "summary",
    "key_findings",
    "migration_recommendations",
    "upstream_breaking_change_hints",
)


def _norm(text: object) -> str:
    """Lower-case the text and squash its whitespace, for loose matching."""
    return re.sub(r"\s+", " ", str(text or "").casefold()).strip()


def _well_formed(items: object, text_keys: tuple[str, ...], level_key: str) -> bool:
    """Return True if items is a list of dicts whose text_keys are non-empty strings and whose level_key is high, medium or low."""
    if not isinstance(items, list):
        return False
    for item in items:
        if not isinstance(item, dict):
            return False
        for key in text_keys:
            if not isinstance(item.get(key), str) or not item[key].strip():
                return False
        if str(item.get(level_key, "")).lower() not in _LEVELS:
            return False
    return True


def _grounded_findings(items: list[dict], deprecated_findings: list[dict]) -> bool:
    """Check the LLM's key findings against the deprecated-API findings in the state.

    Every LLM finding must name a deprecated symbol or package that the code
    scan found, and every symbol the scan found must appear in some LLM
    finding, so the LLM can reword and regroup findings but cannot invent or
    drop any.
    """
    symbols = {_norm(f.get("symbol")) for f in deprecated_findings if f.get("symbol")}
    packages = {_norm(f.get("package")) for f in deprecated_findings if f.get("package")}
    names = symbols | packages
    blobs = [_norm(f"{item['finding']} {item['evidence']}") for item in items]
    for blob in blobs:
        if not any(name in blob for name in names):
            return False
    return all(any(symbol in blob for blob in blobs) for symbol in symbols)


def _action_matches(candidate: str, allowed: str) -> bool:
    """Return True if two action texts are equal or one contains the other, after _norm."""
    candidate, allowed = _norm(candidate), _norm(allowed)
    return bool(candidate) and bool(allowed) and (
        candidate == allowed or candidate in allowed or allowed in candidate
    )


def _grounded_steps(items: list[dict], expected: list[dict]) -> bool:
    """Check an LLM list of migration steps against the template's list built from the migration plan.

    Each LLM item must match one expected item's action and name that
    item's package in its reason, and every expected item must be matched,
    so the LLM can reorder, reprioritise and explain the steps but cannot
    invent or drop any.
    """
    covered = [False] * len(expected)
    for item in items:
        match = None
        for index, step in enumerate(expected):
            if _action_matches(item["action"], step["action"]):
                match = index
                break
        if match is None:
            return False
        package = _norm(expected[match].get("package"))
        if package and package not in _norm(item["reason"]):
            return False
        covered[match] = True
    return all(covered)


def _accepted_llm_fields(parsed: dict, state: VersionPilotState, deterministic: dict) -> dict:
    """Return the LLM fields that are well formed and grounded, keyed by field name.

    summary needs to be a non-empty string. key_findings must pass
    _grounded_findings. migration_recommendations and
    upstream_breaking_change_hints must pass _grounded_steps against the
    template's lists. A field that fails is left out, so the caller uses the
    template's version of it.
    """
    accepted: dict = {}
    summary = parsed.get("summary")
    if isinstance(summary, str) and summary.strip():
        accepted["summary"] = summary

    findings = parsed.get("key_findings")
    if _well_formed(findings, ("finding", "evidence"), "severity") and _grounded_findings(
        findings, state.get("deprecated_findings") or []
    ):
        accepted["key_findings"] = findings

    plan_steps = (state.get("migration_plan") or {}).get("steps", [])
    for field in ("migration_recommendations", "upstream_breaking_change_hints"):
        items = parsed.get(field)
        expected = [
            {**item, "package": step.get("package", "")}
            for item, step in _steps_with_items(plan_steps, deterministic[field])
        ]
        if _well_formed(items, ("action", "reason"), "priority") and _grounded_steps(
            items, expected
        ):
            accepted[field] = items
    return accepted


def _steps_with_items(steps: list[dict], items: list[dict]) -> list[tuple[dict, dict]]:
    """Pair each template item with the plan step it was built from, matched by action text."""
    pairs = []
    for item in items:
        step = next((s for s in steps if s.get("action", "Review migration step") == item["action"]), {})
        pairs.append((item, step))
    return pairs


def _deprecated_api_rules_source(state: VersionPilotState) -> str:
    """Return where the deprecated-API scan got its rules ("dynamic", "no_rules_extracted" or "unknown").

    Looks through the provenance records from newest to oldest for the
    deprecated_api_scan entry; returns "unknown" if the scan never ran or
    left no rules_source.
    """
    for entry in reversed(state.get("provenance") or []):
        if entry.get("source") == "deprecated_api_scan":
            return entry.get("rules_source", "unknown")
    return "unknown"


def _rules_source_notice(state: VersionPilotState) -> str:
    """Return a sentence for the summary saying no deprecation rules came from release notes, or "" otherwise."""
    if _deprecated_api_rules_source(state) != "no_rules_extracted":
        return ""
    return (
        " No deprecated-API rules were extracted from release notes;"
        " deprecated API scan found nothing from dynamic analysis."
    )


def _deduped_key_findings(deprecated_findings: list[dict]) -> list[dict]:
    """Merge repeated deprecated-API hits into one key finding per package and symbol.

    The code scan (which reads the code's AST, its parsed structure) can
    report the same outdated function many times. This groups the hits by
    (package, symbol), keeps the first one's location as an example and its
    severity, counts the rest, and keeps the order in which each group first
    appeared.

    Returns:
        A list of report findings, each with "finding" (text), "evidence"
        (package and count) and "severity".
    """
    groups: dict[tuple[str, str], dict] = {}
    order: list[tuple[str, str]] = []
    for finding in deprecated_findings:
        package = str(finding.get("package") or "unknown")
        symbol = str(finding.get("symbol") or "unknown")
        key = (package, symbol)
        file_path = finding.get("file_path", "unknown")
        line = finding.get("line", "?")
        if key not in groups:
            groups[key] = {
                "package": package,
                "symbol": symbol,
                "severity": finding.get("severity", "medium"),
                "count": 0,
                "sample": f"{file_path}:{line}",
            }
            order.append(key)
        groups[key]["count"] += 1

    findings: list[dict] = []
    for key in order:
        group = groups[key]
        count = group["count"]
        if count == 1:
            finding_text = (
                f"Deprecated API usage: {group['symbol']} at {group['sample']}"
            )
        else:
            finding_text = (
                f"Deprecated API usage: {group['symbol']} "
                f"({count} occurrences; e.g. {group['sample']})"
            )
        findings.append(
            {
                "finding": finding_text,
                "evidence": f"package={group['package']}, occurrences={count}",
                "severity": group["severity"],
            }
        )
    return findings


def _split_migration_outputs(steps: list[dict]) -> tuple[list[dict], list[dict]]:
    """Split migration-plan steps into verified recommendations and unverified upstream hints.

    A step counts as verified when its type is "deprecated_api_replacement"
    or its confidence is "ast_scan", meaning it was found in the project's
    own code. Everything else (for example, guesses from release notes)
    becomes an upstream hint. Each item gets the step's action, a priority
    ("high" if the step's severity is high, else "medium") and a reason
    string listing type, package, confidence, version span and count.

    Returns:
        A pair (migration_recommendations, upstream_breaking_change_hints).
    """
    migration_recommendations: list[dict] = []
    upstream_breaking_change_hints: list[dict] = []
    for step in steps:
        package = step.get("package", "unknown")
        confidence = step.get("confidence", "unknown")
        version_span = step.get("version_span")
        reason = (
            f"type={step.get('type', 'unknown')}, package={package}, "
            f"confidence={confidence}"
        )
        if version_span:
            reason = f"{reason}, span={version_span}"
        occurrence_count = step.get("occurrence_count")
        if isinstance(occurrence_count, int) and occurrence_count > 1:
            reason = f"{reason}, occurrences={occurrence_count}"
        item = {
            "action": step.get("action", "Review migration step"),
            "priority": "high" if step.get("severity") == "high" else "medium",
            "reason": reason,
        }
        if step.get("type") == "deprecated_api_replacement" or confidence == "ast_scan":
            migration_recommendations.append(item)
        else:
            upstream_breaking_change_hints.append(item)
    return migration_recommendations, upstream_breaking_change_hints


def _template_report(state: VersionPilotState, effective_risk: str | None = None) -> dict:
    """Build the full report from state alone, with no LLM.

    Used as the whole report when the LLM is missing or fails, and also by
    report_node every time to supply the factual fields. The summary is a
    fixed sentence with the score, risk, finding counts and data
    completeness.

    Args:
        state: The shared run state.
        effective_risk: Risk label to show; when None or "", the state's
            risk_level is used.

    Returns:
        A report dict with summary, health_score, risk_level, key_findings,
        migration_recommendations, upstream_breaking_change_hints and
        data_quality.
    """
    published_risk = effective_risk or state.get("risk_level", "unknown")
    migration_plan = state.get("migration_plan") or {}
    steps = migration_plan.get("steps", [])
    deprecated_findings = state.get("deprecated_findings") or []
    failed_steps = state.get("failed_steps") or []

    key_findings = _deduped_key_findings(deprecated_findings)
    migration_recommendations, upstream_breaking_change_hints = _split_migration_outputs(
        steps
    )

    return {
        "summary": (
            f"Health score: {state.get('health_score', 0.0):.1f} ({published_risk} risk). "
            f"{len(deprecated_findings)} deprecated API finding(s), "
            f"{len(migration_recommendations)} verified migration recommendation(s), "
            f"{len(upstream_breaking_change_hints)} upstream review hint(s). "
            f"Data completeness: {state.get('data_completeness', 0.0):.0%}."
            f"{_rules_source_notice(state)}"
        ),
        "health_score": state.get("health_score", 0.0),
        "risk_level": published_risk,
        "key_findings": key_findings,
        "migration_recommendations": migration_recommendations,
        "upstream_breaking_change_hints": upstream_breaking_change_hints,
        "data_quality": {
            "completeness": state.get("data_completeness", 0.0),
            "confidence": state.get("confidence_score", 0.0),
            "failed_steps": failed_steps,
            "migration_analysis_completeness": state.get("migration_analysis_completeness", 0.0),
            "migration_analysis_failed_steps": state.get("migration_analysis_failed_steps") or [],
            "deprecated_api_rules_source": _deprecated_api_rules_source(state),
        },
    }


def report_node(state: VersionPilotState) -> dict:
    """Write the final report, keeping the LLM's wording and lists wherever the evidence backs them.

    If the critic never passed, the risk label is replaced by "Unverified".
    When an API key is set, the LLM gets all the evidence and must return a
    JSON object. Each of its fields in LLM_FIELDS is then kept only if it
    is well formed and grounded (see _accepted_llm_fields); any field that
    is missing or fails falls back to the template's version, one field at
    a time. With no key, an error or an answer that is not a JSON object,
    the whole report comes from _template_report. In every case run_id,
    health_score, risk_level, data_quality and a "critic" section (passed,
    feedback, retry_count) come from the state, so the LLM cannot change
    the numbers. If the critic never passed, the template summary is used,
    so the text cannot contradict the "Unverified" label. If no deprecation
    rules were extracted, a notice is added to the summary when missing.
    The telemetry is copied into the report.

    The agent_trace entry's status is "complete" when every LLM field was
    kept, "partial" when some were, and "fallback" when none were; its
    llm_fields lists the fields that came from the LLM.

    Reads state keys: risk_level, critic_passed, critic_feedback,
    retry_count, run_id, repo_url, health_score, breakdown,
    deprecated_findings, breaking_change_analysis, migration_plan,
    security_metrics, failed_steps, data_completeness, confidence_score,
    migration_analysis_completeness, migration_analysis_failed_steps,
    provenance, agent_trace, telemetry.

    Returns:
        A dict with final_report, agent_trace (one "report" entry added) and
        telemetry.
    """
    trace = list(state.get("agent_trace", []))
    telemetry = dict(state.get("telemetry") or {})
    critic_passed = state.get("critic_passed", True)
    effective_risk = state.get("risk_level", "unknown") if critic_passed else "Unverified"
    deterministic = _template_report(state, effective_risk)
    accepted: dict = {}
    fallback_reason = "llm_unavailable"

    if LLMClient.is_available():
        try:
            llm = LLMClient()
            migration_plan = state.get("migration_plan") or {}
            user_prompt = (
                f"repo_url: {state.get('repo_url', '')}\n"
                f"health_score: {state.get('health_score', 0.0)}\n"
                f"risk_level: {effective_risk}\n"
                f"breakdown: {json.dumps(state.get('breakdown', {}))}\n"
                f"deprecated_findings: {json.dumps(state.get('deprecated_findings', []))}\n"
                f"breaking_change_analysis: {json.dumps(state.get('breaking_change_analysis', {}))}\n"
                f"migration_steps: {json.dumps(migration_plan.get('steps', []))}\n"
                f"security_metrics: {json.dumps(state.get('security_metrics', {}))}\n"
                f"failed_steps: {json.dumps(state.get('failed_steps', []))}\n"
                f"data_completeness: {state.get('data_completeness', 0.0)}\n"
                f"confidence_score: {state.get('confidence_score', 0.0)}\n"
                f"migration_analysis_completeness: {state.get('migration_analysis_completeness', 0.0)}\n"
                f"migration_analysis_failed_steps: {json.dumps(state.get('migration_analysis_failed_steps', []))}\n"
                f"deprecated_api_rules_source: {_deprecated_api_rules_source(state)}\n"
                f"critic_feedback: {state.get('critic_feedback', '')}"
            )
            raw = llm.call(_SYSTEM_PROMPT, user_prompt, max_tokens=1024)
            telemetry = merge_llm_usage(telemetry, llm)
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError(f"LLM returned non-object JSON: {type(parsed).__name__}")
            accepted = _accepted_llm_fields(parsed, state, deterministic)
            fallback_reason = "no_valid_llm_fields"
        except Exception:
            accepted = {}
            fallback_reason = "llm_error"

    if not critic_passed:
        accepted.pop("summary", None)

    final_report = dict(deterministic)
    final_report.update(accepted)
    llm_fields = [field for field in LLM_FIELDS if field in accepted]
    if len(llm_fields) == len(LLM_FIELDS):
        trace.append({"node": "report", "status": "complete", "llm_fields": llm_fields})
    elif llm_fields:
        trace.append({"node": "report", "status": "partial", "llm_fields": llm_fields})
    else:
        trace.append({"node": "report", "status": "fallback", "reason": fallback_reason})

    # Numbers and data quality always come from the state
    final_report["run_id"] = state.get("run_id", "")
    final_report["health_score"] = state.get("health_score", 0.0)
    final_report["risk_level"] = effective_risk
    final_report["data_quality"] = deterministic["data_quality"]
    final_report["critic"] = {
        "passed": critic_passed,
        "feedback": state.get("critic_feedback", ""),
        "retry_count": state.get("retry_count", 0),
    }
    if "summary" in accepted:
        notice = _rules_source_notice(state)
        if notice and notice.strip() not in final_report["summary"]:
            final_report["summary"] += notice

    final_report["telemetry"] = telemetry

    return {
        "final_report": final_report,
        "agent_trace": trace,
        "telemetry": telemetry,
    }
