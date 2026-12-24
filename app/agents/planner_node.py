"""The planner node: the first step of the agent pipeline, which picks the analysis strategy.

In LangGraph (a library for wiring the steps of an AI workflow into a graph), a
node is one step and the state is the shared dictionary every node reads and
updates. This node runs first, reads repo_url and repo_path, asks an LLM (large
language model) for a plan, and writes agent_plan for the evidence node that
runs next. With no LLM, or if the LLM answer cannot be read, it uses a fixed
"full analysis" plan. Main entry point: planner_node.
"""

from __future__ import annotations

import json

from app.agents.state import VersionPilotState
from app.agents.llm_client import LLMClient, merge_llm_usage

_SYSTEM_PROMPT = """\
You are a dependency analysis planner. Given a repository URL and an optional local path,
decide the analysis strategy. Return JSON only — no explanation.

Output format:
{
  "strategy": "full" or "lightweight",
  "skip_steps": []
}

Rules:
- Default to "full" strategy. Auto-clone is supported when no local path is given.
- Use "lightweight" only when explicitly justified (e.g. repo is very large, rate limits critical).
- "skip_steps" lists any tool names to skip (e.g. ["deprecated_api_scan"]).
- For "full" strategy, skip_steps must be [].
"""


def _default_plan(repo_path: str) -> dict:
    """Return the fixed "full analysis, skip nothing" plan used when the LLM is not used or fails.

    The repo_path argument is accepted but not used: the plan is always full,
    because the evidence node clones the repo itself when no path is given.
    """
    # Always full — evidence_node auto-clones when repo_path is absent
    return {"strategy": "full", "skip_steps": []}


def planner_node(state: VersionPilotState) -> dict:
    """Decide the analysis strategy for this run, using the LLM when one is configured.

    Sends the repo URL and local path to the LLM and expects JSON back with a
    "strategy" ("full" or "lightweight") and a "skip_steps" list. If no API
    key is set, the call fails, or the answer is not valid JSON, it uses
    _default_plan instead. The answer is not checked further, so any JSON
    value the LLM returns is stored as the plan. Of this plan, the evidence
    node only looks at skip_steps (to skip "deprecated_api_scan"); the
    strategy value is recorded but nothing acts on it.

    Reads state keys: repo_url, repo_path, agent_trace, telemetry.

    Returns:
        A dict with agent_plan, agent_trace (one "planner" entry marked
        "complete" or "fallback") and telemetry (with LLM token use added).
    """
    trace = list(state.get("agent_trace", []))
    repo_url = state.get("repo_url", "")
    repo_path = state.get("repo_path", "")
    telemetry = dict(state.get("telemetry", {}))

    agent_plan = None

    if LLMClient.is_available():
        try:
            llm = LLMClient()
            user_prompt = f"Repository URL: {repo_url}\nLocal path: {repo_path or '(not provided)'}"
            raw = llm.call(_SYSTEM_PROMPT, user_prompt, max_tokens=256)
            telemetry = merge_llm_usage(telemetry, llm)
            agent_plan = json.loads(raw)
        except Exception:
            agent_plan = None  # fall through to default

    if agent_plan is None:
        agent_plan = _default_plan(repo_path)
        trace.append({"node": "planner", "status": "fallback", "plan": agent_plan})
    else:
        trace.append({"node": "planner", "status": "complete", "plan": agent_plan})

    return {"agent_plan": agent_plan, "agent_trace": trace, "telemetry": telemetry}
