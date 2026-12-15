# Sovereign AI Control Plane — Engineering & Benchmark Log

## Purpose
Empirical build log documenting architecture decisions, failure-mode tests, and GPU sizing benchmarks for Storyline A (Governed Control Plane) and Storyline B (Sovereign Inference Plane).

---

## Workstream A0: Environment & Gateway Smoke Test
- **Date:** 2026-12-15
- **Hardware:** MacBook Air (Local Control Plane)
- **Stack:** LiteLLM Proxy + Postgres + Redis + Langfuse + NVIDIA NIM (`integrate.api.nvidia.com/v1`)
- **Status:** In Progress
- **Observations / Surprises:**
  - (Log setup latency, config quirks, or first trace screenshots here)

### A0 Verification & First Architectural Finding
- **Commit:** `7f7e589`
- **Result:** Both `triage-small` (`nvidia/nemotron-3.5-lightning-30b-a3b`) and `worker-large` (`meta/llama-3.3-70b-instruct`) responded with `READY` (`finish_reason=stop`) through `http://localhost:4000/v1`.
- **What Surprised Me #1 (Reasoning Token Budget Trap):** On initial run with `max_tokens=10`, `nemotron-3.5-lightning-30b-a3b` returned `message.content = None` because reasoning models default to `enable_thinking=True` and consumed the entire 10-token budget inside `reasoning_content`.
  - **Architectural Fix:** Injected `chat_template_kwargs: {enable_thinking: false}` at the gateway layer (`litellm_config.yaml`) for the `triage-small` alias so downstream client apps never have to manage vendor-specific reasoning flags or suffer silent `None` responses on tight token budgets.

---

## Workstream A1: Gateway Governance (Multi-Team Virtual Keys, RBAC & Rate Limits)
- **Date:** 2026-12-15
- **Scripts:** `gateway/setup_governance.py`, `evals/test_a1_governance.py`
- **Verification:** `pytest -v evals/test_a1_governance.py` -> **3 passed in 3.39s**.
  1. `team-sre-prod` authenticated and routed across both `triage-small` and `worker-large`.
  2. `team-sandbox-tight` was blocked (`400/403`) from accessing `worker-large`.
  3. `team-sandbox-tight` enforced strict `2 RPM` / micro-budget caps (`429/400`).
- **What Surprised Me #2 (Client SDK Retry Masking):** On the initial test run, `pytest` took `64.77s` and failed to raise `RateLimitError` because the default OpenAI Python SDK (`max_retries=2`) silently intercepted LiteLLM's `429` response, backed off for ~60 seconds until the RPM window reset, and retried. Disabling hidden SDK retries (`max_retries=0`) surfaced the `429` immediately in `3.39s`—confirming why client retry policies must be explicitly governed to prevent thundering-herd amplification (Failure Mode #1).
