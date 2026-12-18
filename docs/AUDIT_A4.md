# Workstream A4 Audit — `agents/triage_agent.py`

- **Audit Target:** `agents/triage_agent.py` (baseline commit `892f82f` -> hardened on branch `feat/a4-agent-hardening`)
- **Date:** 2026-12-18

---

## 1. Initial Audit Findings (Baseline `892f82f`, Before Hardening)

| Control | Baseline Status | Baseline Line References (`892f82f`) | Gap Identified |
| :--- | :--- | :--- | :--- |
| **Idempotency keys** | Absent | `AgentState` (L28–44), `build_triage_graph` (L158–374), `execute_remediation` (L298–309) | No `idempotency_key` or Redis `SET NX EX` store. Re-invoking with the same incident alert (or volatile timestamps) re-ran probes and executed duplicate remediations. |
| **Retry with backoff & jitter** | Partial / SDK-only | `build_gateway_client` (L131–138), `classify_and_plan` (L186–195), `synthesize_rca` (L255–264) | Only OpenAI SDK `max_retries=1` transport retry; no exponential backoff, no jitter, and no explicit distinction between transient (`429`/`5xx`) and non-transient (`400`/`422`/guardrail) errors. |
| **Durable state with TTL** | Absent | `MemorySaver` import (L10), `build_triage_graph` (L166, L374) | `MemorySaver()` stored checkpoints in Python process RAM only; pending HITL approvals were lost on restart and had no TTL. |
| **Per-tool authorization tied to team key** | Absent | `load_team_sre_key` (L121–128), `READ_ONLY_TOOLS` (L104–108), `run_probes` (L228–231), `execute_remediation` (L298–309) | Hardcoded `"team-sre-prod"` for the LLM client only; `AgentState` had no key-bound policy enforcement, allowing any probe or mutation regardless of caller team. |
| **Tool argument validation** | Absent | `check_pod_health` (L47), `fetch_service_logs` (L76), `query_prometheus_metrics` (L90), `classify_and_plan` (L207) | Tool *names* were filtered, but `service: str` was unvalidated and interpolated directly into strings. Also `_infer_service_name` defaulted missing services to `"payment-worker"` (L155), and unparseable RCA defaulted `proposed_action` to `"restart_deployment"` (L276–278). |

---

## 2. Hardening Implemented & Verified (`feat/a4-agent-hardening`)

| Control | Remediation | Implementation References | Verification |
| :--- | :--- | :--- | :--- |
| **Key-bound team & fail-closed RBAC** | `team` is required in `build_gateway_client(team, ...)`; `build_triage_graph` binds `bound_team` from `client.api_key` via `resolve_team_for_client`, removes `DEFAULT_TEAM`, ignores client `state["team"]`, and denies unknown/missing keys. | [triage_agent.py](../agents/triage_agent.py), [policies.py](../agents/policies.py), [tool_policy.yaml](../agents/tool_policy.yaml) | `test_agent_team_bound_from_key_and_ignores_state_override_offline`, `test_agent_unknown_or_missing_team_key_denies_all_offline`, `test_agent_per_tool_auth_denial_traced_offline` |
| **Structured idempotency (`SET NX EX`)** | `IdempotencyStore` strips volatile timestamps/IDs (`normalize_alert_name`), hashes `(alert_name, service, namespace)`, namespaces by `team` (`a4:idemp:<team>:<source>:<fp>`), checks before `interrupt_before=["execute_remediation"]` (`skip_duplicate`), and claims atomically with TTL-from-first-claim (no fixed bucket boundary jump). | [redis_store.py](../agents/redis_store.py), [triage_agent.py](../agents/triage_agent.py) | `test_agent_idempotency_duplicate_event_suppressed_offline` (volatile timestamps, `t=299 -> t=301 -> t=600` boundary, pre-interrupt skip) |
| **Backoff, jitter & client timeout** | `build_gateway_client` sets `max_retries=0` and `timeout=30.0`; `call_with_backoff_jitter` applies bounded exponential backoff with equal jitter (seedable `random.Random`) on transient `429`/`5xx`/connection errors only. | [triage_agent.py](../agents/triage_agent.py) | `test_agent_backoff_jitter_seedable_offline` (distinct seeds differ, sub-cap delays, fail-fast on `400`) |
| **Strict argument validation & safe fallbacks** | Pydantic v2 `ProbeArgs` & `RemediationArgs` enforce `^[a-z0-9][a-z0-9-]{1,62}$` + allowlisted services/namespaces (`extra="forbid"`). Missing services escalate to human (`escalate_to_human`), and unparseable RCA outputs set `proposed_action="none"`. | [policies.py](../agents/policies.py), [triage_agent.py](../agents/triage_agent.py) | `test_agent_tool_argument_validation_offline`, `test_agent_missing_service_escalates_to_human_without_default_offline`, `test_agent_unparseable_rca_proposes_none_offline` |
| **Durable plain-Redis state with TTL** | `PlainRedisSaver` persists checkpoints, blobs, and pending writes to plain `redis:7-alpine` using pipelined `put` / `put_writes` and `EXPIRE` TTL (no Redis Stack modules needed). Defaults to real `redis.Redis` from env; `TTLMemoryRedis` requires explicit `use_in_memory_redis=True`. | [redis_store.py](../agents/redis_store.py), [002-agent-state.md](adr/002-agent-state.md) | `test_agent_durable_redis_state_and_ttl_offline`, `test_agent_defaults_to_real_redis_and_requires_explicit_in_memory_flag_offline`, `test_plain_redis_saver_put_uses_pipeline_and_client_has_timeout_offline`, `test_agent_end_to_end_live_gateway_and_hitl_approval` |
