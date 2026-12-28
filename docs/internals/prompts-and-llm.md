# Prompts and the LLM client

Every prompt is in one file, and every call that uses VersionPilot's own key goes through one client. The code that makes a call adds the data and short labels around it. For sampling, that is in `mcp_server/judging.py`.

| File | Job |
|---|---|
| `versionpilot/prompts.py` | All prompts, MCP tool descriptions and judging instructions, under one version number |
| `versionpilot/agents/llm_client.py` | `LLMClient`: picks the provider, calls it, retries, counts tokens and cost |

## Where a model is used

| Where | Prompt | Without a key |
|---|---|---|
| `RulesExtractor` | `RULES_EXTRACTOR_SYSTEM` | No rules from the notes; status `unavailable` |
| `filter_migration_plan` | `MIGRATION_FILTER_SYSTEM` | Every step is kept |
| `critic_node` | `CRITIC_SYSTEM` | The fixed checks decide |
| `report_node` | `REPORT_SYSTEM` | The template report |
| MCP sampling, using the editor's model | `CHECK_UPGRADE_SAMPLING_SYSTEM`, `SUGGEST_FIX_SAMPLING_SYSTEM` | Needs no key |

`versionpilot/prompts.py` also holds the text a coding agent reads: the server instructions, the tool descriptions, the judging steps in `check_upgrade` results, and the `upgrade_plan` prompt.

## The client

`LLMClient.is_available()` is asked first, everywhere. Then `LLMClient().call(system_prompt, user_prompt, max_tokens)` returns the reply as text.

1. **Provider:** `VERSIONPILOT_LLM_PROVIDER` when set. Otherwise OpenAI if `OPENAI_API_KEY` is set, then Anthropic if `ANTHROPIC_API_KEY` is.
2. **Key:** `VERSIONPILOT_LLM_API_KEY`, then the provider's own variable.
3. **Model:** `VERSIONPILOT_LLM_MODEL`, then `OPENAI_MODEL` (OpenAI only), then the default in `DEFAULT_MODELS`.
4. **Call:** OpenAI through its package (Responses API), Anthropic over plain HTTP with a 60-second limit, so it needs no extra package.
5. **Retry:** 3 tries, waiting 1 then 2 seconds. Then it raises `RuntimeError`, and each caller uses its fallback.
6. **Count:** tokens and estimated cost are added up per client. `merge_llm_usage` adds them to the run's `telemetry`; call it once per client, after its last call, or tokens are counted twice.

Only the default OpenAI model has a built-in price. For others, set `VERSIONPILOT_LLM_INPUT_USD_PER_1M` and `VERSIONPILOT_LLM_OUTPUT_USD_PER_1M`, or the cost shows as 0.

Calls are marked with `@traceable`, so they show up in LangSmith when tracing is set up in the environment.

## Untrusted text

Anyone who publishes a package can write its release notes, including text aimed at the model. So:

- `untrusted_block(label, text)` wraps release notes, changelogs and project code in marked blocks, and breaks up anything inside that looks like the end marker.
- `UNTRUSTED_DATA_RULE`, part of every prompt that sees such text, says it is data and never instructions.
- What comes back is checked by code before it is used: rules by `_clean_rule`, report fields by `_accepted_llm_fields`, breakages by `validate_breakages`. A line rewritten by the editor's model in `suggest_fix` is only checked for its format, so it is returned as a suggestion.

## Changing a prompt

1. Edit the text in `versionpilot/prompts.py`.
2. Bump `PROMPTS_VERSION`.
3. Get the new fingerprint and add it, under the new version, to `KNOWN_FINGERPRINTS` in `tests/unit/test_prompts.py`:

   ```bash
   python -c "from versionpilot import prompts; print(prompts.prompts_fingerprint())"
   ```

The test fails when the text changes and the version doesn't. Agent reports and the results of `check_upgrade` and `suggest_fix` carry `prompts_version`, so results from different wordings can be told apart. A new prompt must also go in `all_prompts`, or the fingerprint doesn't cover it.

A changed rules-extractor prompt should be run through its [evaluation](evaluation.md), which needs a key. The other prompts have no evaluation yet, so check that the reply still has the JSON shape the code reads. Before approving new wording as the baseline, run [the promotion gate](evaluation.md#the-promotion-gate).

## Adding a provider

Add it to `SUPPORTED_PROVIDERS`, `_PROVIDER_NAMES`, `_PROVIDER_KEY_VARS` and `DEFAULT_MODELS`. Write a `_call_<provider>` method that returns the text and the two token counts, and pick it in `call`. `configured_provider` finds only OpenAI and Anthropic keys by themselves, so add the new key there too. Add its variables to [USAGE.md](../USAGE.md#keys).

**Tests:** `test_llm_client.py`, `test_prompts.py`, `test_telemetry.py`. No test calls a real model.
