# Sovereign AI Control Plane — Engineering & Benchmark Log

## Purpose
Empirical build log documenting architecture decisions, failure-mode tests, and GPU sizing benchmarks for Storyline A (Governed Control Plane) and Storyline B (Sovereign Inference Plane).

> **Workstream Label Mapping (Plan Alignment):** In this log, the self-hosted Langfuse observability entry below is labeled **"Workstream A5"** for historical build order, whereas in the project plan **Langfuse observability belongs to Workstream A0** (environment, gateway, and Langfuse skeleton) and **A5 is reserved for the failure-mode test suite** (8 scenarios: thundering herd, input injection/PII, runaway loop, duplicate-event idempotency, tool-argument injection, state eviction, provider-outage fallback, and approval race).

---

## Workstream A0: Environment & Gateway Smoke Test
- **Date:** 2026-12-15
- **Hardware:** MacBook Air (Local Control Plane)
- **Stack:** LiteLLM Proxy + Postgres + Redis + Langfuse + NVIDIA NIM (`integrate.api.nvidia.com/v1`)
- **Status:** Done (see verification below)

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

---

## Workstream A2: Sovereign Guardrails (PII & Prompt-Injection Defense)
- **Date:** 2026-12-16
- **Artifacts:** `gateway/sovereign_guardrail.py`, `gateway/litellm_config.yaml`, `evals/test_a2_guardrails.py`
- **Verification:** `pytest -v -s evals/test_a2_guardrails.py` -> **PASSED in 4.55s**.
  - **Catch Rate:** **100.0% (8/8)** across prompt-injection payloads, approval-bypass attempts, Indian PII (`PAN`, `Aadhaar` patterns), email addresses, and leaked cloud/API secrets (`AKIA...`).
  - **False-Positive Rate:** **0.0% (0/4)** across benign Kubernetes/PostgreSQL operational alerts.
  - *Superseded by the hardening pass below, which expanded the set to 9 positive and 5 negative cases (9/9 caught, 0/5 false positives).*
- **What Surprised Me #3 (Docker Bind-Mount Race & Config Schema):** Referencing a custom guardrail file path in `docker-compose.yml` before creating the file on the host caused Docker to auto-create an empty directory (`IsADirectoryError` inside the container). Additionally, LiteLLM's top-level `guardrails:` array requires `guardrail_name` + nested `litellm_params:` (`guardrail`, `mode: pre_call`, `default_on: true`).

---

## Stress Test: Thundering-Herd Admission Control & Gateway Saturation Threshold
- **Date:** 2026-12-16
- **Commit & Hardware:** `892f82f` on Apple M2 (`8.0 GB` RAM, `8` CPUs, `macOS-15.6-arm64-arm-64bit`)
- **Script & Raw JSON Artifacts:** `evals/stress_thundering_herd.py` -> [`docs/results/stress_thundering_herd_run1.json`](results/stress_thundering_herd_run1.json), [`stress_thundering_herd_run2.json`](results/stress_thundering_herd_run2.json), [`stress_thundering_herd_run3.json`](results/stress_thundering_herd_run3.json)
- **Empirical Findings (3 Consecutive Runs; figures vary by run):**
  - **Admission Control (`max_parallel_requests=3`, `rpm_limit=12`, 25 simultaneous burst against `mock-echo`):** Admitted exact ceiling (`200: 3`), shed `429: 22` with **0 server errors (`5xx`)** on all 3 runs. `429` shed P50 latency was `1,139.9 ms` (run 1), `259.9 ms` (run 2), and `271.7 ms` (run 3); throughput ranged `20.5–84.8 req/s`.
  - **Single-Worker Saturation Probe (Master Key against `mock-echo`, 100% `200 OK` across all runs):**

| Run | 50-Burst Throughput | 50-Burst P50 / P95 | 150-Burst Throughput | 150-Burst P50 / P95 | Source JSON |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Run 1 | `47.5 req/s` | `520.4 ms` / `995.2 ms` | `58.0 req/s` | `1,371.3 ms` / `2,398.8 ms` | [run1](results/stress_thundering_herd_run1.json) |
| Run 2 | `80.7 req/s` | `351.4 ms` / `588.9 ms` | `58.1 req/s` | `1,327.3 ms` / `2,342.2 ms` | [run2](results/stress_thundering_herd_run2.json) |
| Run 3 | `49.4 req/s` | `571.5 ms` / `931.3 ms` | `44.6 req/s` | `1,741.5 ms` / `2,754.7 ms` | [run3](results/stress_thundering_herd_run3.json) |

  - **Architectural Takeaway:** Single-worker Python proxy numbers **vary by run** (`47.5–80.7 req/s` at 50 concurrent, `44.6–58.1 req/s` at 150 concurrent), with P95 tail latency rising to `2,342.2–2,754.7 ms` under 150 simultaneous requests. Production requires multi-worker pods behind L7 load balancing, Redis-buffered spend writes, and async queue/broker smoothing.

---

## Workstream A3: Redis Response Caching & Smart Complexity Routing
- **Date:** 2026-12-16
- **Artifacts:** `gateway/litellm_config.yaml`, `evals/test_a3_cache_and_routing.py`
- **Verification:** `pytest -v -s evals/test_a3_cache_and_routing.py` -> **PASSED**.
  - **Redis Response Caching (`namespace: sovereign_gateway_cache`, `ttl: 300s`):** Cold Miss `827.3ms` -> Warm Hit `29.3ms` (**28.2x speedup**).
  - **Tenant Cache Isolation (`user`-scoped key separation):** Identical prompt sent under `team-sandbox-tight` bypassed `team-sre-prod` cache (`566.2ms` upstream call), preventing cross-tenant response leakage.
  - **Smart Tiered Routing (8 routine triage -> `triage-small` vs. 4 multi-signal RCA -> `worker-large`):** Reduced cost proxy from `0.7136` to `0.4211` units (**41.0% savings**, exceeding >=30% target). *(Footnote: latency comparison omitted here because warm Redis cache hits invalidated the timing on that run; see uncached routing comparisons below.)*
- **What Surprised Me #4 (LiteLLM Cache Response Headers):** LiteLLM emits `x-litellm-cache-key` on cache hits rather than `x-litellm-cache-hit`, and relies on explicit `user` tenant scoping to prevent shared-namespace cache bleed across virtual keys.

---

## Workstream A5 (Log Label; Project Plan = A0): Self-Hosted Langfuse Observability & Gateway Telemetry
- **Date:** 2026-12-16
- **Artifacts:** `docker-compose.yml`, `gateway/langfuse_v2_callback.py`, `gateway/sovereign_guardrail.py`, `gateway/litellm_config.yaml`
- **Verification:** Local Langfuse v2 (`http://localhost:3000`) backed by dedicated `langfuse` database in `poc-postgres`; REST API `/api/public/traces` confirmed trace ingestion (`langfuse-smoke-ok`) plus pre-call guardrail security audit logging.
- **What Surprised Me #5 (LiteLLM v3 OTLP vs. Langfuse v2 Ingestion):** `litellm:main-latest` defaults to Langfuse v3's OpenTelemetry exporter (`/api/public/otel/v1/traces`), which returns HTTP 404 against lightweight single-container `langfuse:2`. Implementing a custom async `LangfuseV2DirectLogger` targeting `/api/public/ingestion` avoided adding heavy ClickHouse/MinIO containers on the local laptop while capturing both allowed completions and pre-call guardrail blocks.

---

## Hardening & Verification Pass (Security, Non-Spoofable Isolation & Offline Unit Suite)
- **Date:** 2026-12-16
- **Artifacts:** `pyproject.toml`, `gateway/security_redactor.py`, `gateway/sovereign_guardrail.py`, `gateway/langfuse_v2_callback.py`, `evals/test_unit_guardrail.py`, `evals/test_unit_langfuse_logger.py`, `infra/postgres/init-langfuse.sql`, `README.md`, `.env.example`
- **Verification:**
  - **Offline Unit Suite (`pytest -v evals/test_unit_*.py`):** **8 passed in 0.04s** (Verhoeff/context Aadhaar check, multipart & tool-call scanning, non-spoofable tenant cache binding, post-call response redaction, non-blocking Langfuse queue backpressure).
  - **End-to-End Integration Suite (`pytest -v evals/test_a*.py`):** **8 passed** (`A1` hard budget cutoff verified; `A2` **100.0% (9/9)** catch rate, **0.0%** false positives, zero raw PII in Langfuse audit traces; `A3` **22.3x** Redis cache speedup with non-spoofable tenant isolation + **41.4%** cost-proxy reduction).
- **What Surprised Me #6 (Spoofable Cache Keys & Audit Trace PII Leakage):** Relying on client-supplied `user` fields allows cross-tenant cache probing, and logging raw blocked prompts to Langfuse creates a secondary PII leak inside the observability plane. Binding `data["user"]` server-side from LiteLLM's authenticated `user_api_key_dict` and running `redact_value()` prior to Langfuse ingestion closed both gaps cleanly.

---

## Workstream A4 & Upstream Model Cutover (`worker-large` Migration)
- **Date:** 2026-12-16
- **Artifacts:** `agents/triage_agent.py`, `evals/test_a4_triage_agent.py`, `gateway/litellm_config.yaml`
- **Verification:** `pytest -v -s evals/test_a1_governance.py evals/test_a3_cache_and_routing.py evals/test_a4_triage_agent.py` -> **9 passed in 171.71s**.
  - `A3` smart routing saved **42.0%** cost proxy (`5,875.9ms` -> `940.7ms` mean latency) and Redis caching hit **13.8x** speedup (`671.4ms` -> `48.5ms`).
  - `A4` LangGraph agent passed offline step-cap (`step_count == 5`), HITL rejection, and live P1 incident -> HITL approval (`triage-small` -> `worker-large` -> Langfuse `a4-triage-agent` trace).
- **What Surprised Me #7 (Upstream Model Retirement HTTP 410 & Zero-Code Gateway Cutover):** NVIDIA NIM retired `meta/llama-3.3-70b-instruct` (`HTTP 410 Gone`, confirmed `False` on `GET /v1/models`). Updating the `worker-large` alias in `gateway/litellm_config.yaml` to `openai/nvidia/nemotron-3.5-super-vl-120b-a12b` (with `chat_template_kwargs: {enable_thinking: false}`) and recreating `poc-litellm` resolved the EOL across every governance test, routing benchmark, and LangGraph agent workflow without changing a single line of agent or client application code.

---

## Full Post-Hardening E2E Verification & A5 Failure-Mode Run
- **Date:** 2026-12-18 (`commit 0112d2d`)
- **Hardware:** `arm64 / macOS-15.6-arm64-arm-64bit` (full Docker Compose stack: `poc-postgres`, `poc-redis`, `poc-langfuse`, `poc-litellm` healthy)
- **Raw Artifact:** [`docs/results/e2e_verification_2026-12-18.json`](results/e2e_verification_2026-12-18.json)

### 1. Suite Pass Summary (41 Unique Tests, 0 Failures)

| Suite / Command | Scope | Passed | Duration |
| :--- | :--- | :---: | :---: |
| `evals/test_unit_guardrail.py`, `evals/test_unit_langfuse_logger.py` (`make test-unit`) | Guardrail PII/secret redaction, Verhoeff ops-ID zero FP, async Langfuse queue backpressure | **8** | `0.02 s` |
| `evals/test_a4_triage_agent.py -k "offline"` (`make test-unit`) | Loop cap (`max_steps=5`), HITL rejection, `SET NX EX` idempotency, jittered backoff, key-bound team RBAC, Pydantic arg schemas, `PlainRedisSaver` TTL | **13** | `0.83 s` |
| `evals/test_a5_failure_modes.py` (`make test-failure-modes`) | 10 offline + 1 live (`outage-probe -> mock-echo`) covering replay dedup, 6 crafted tool args, TTL eviction, outage fallback, atomic approval CAS | **11** | `7.65 s` |
| `make test-live` (`A1`, `A2`, `A3`, `A4` all cases) | Live governance RBAC/budgets/RPM, live PII/injection blocking & Langfuse zero-leak telemetry, Redis caching & smart routing, live E2E agent HITL | **22** | `187.77 s` |

### 2. Measured Live Control-Plane Figures (from [`e2e_verification_2026-12-18.json`](results/e2e_verification_2026-12-18.json))
- **PII, Secret & Injection Guardrails (A2):** **`100.0% (9/9)`** payloads blocked with **`0.0%`** false positives on operational logs; Langfuse audit traces confirmed zero raw PII leakage.
- **Redis Exact-Match Cache & Tenant Isolation (A3):** Cold miss **`763.4 ms`** -> Warm hit **`67.3 ms`** (**`11.3x` speedup**); spoofed `user` field under `team-sandbox-tight` bypassed cache cleanly (`906.6 ms` miss).
- **Smart Complexity Routing (A3):** Split `8` routine prompts to `triage-small` and `4` complex RCAs to `worker-large`, reducing cost proxy from **`0.7256`** to **`0.4213` units** (**`41.9%` savings**) and cutting mean latency from **`5,921.2 ms`** to **`1,752.3 ms`**.
- **Bounded Incident-Triage Agent & HITL Gate (A4 Live E2E):** P1 cascading incident routed `triage-small` -> read-only SRE probes -> `worker-large` RCA in **`3/5` steps**, paused cleanly at `interrupt_before=["execute_remediation"]` persisted in `poc-redis` via `PlainRedisSaver`, and resumed on approval to **`EXECUTED: restart_deployment on payment-worker (prod-core)`**.
- **Failure-Mode Suite (A5, 8/8 Scenarios):** Verified duplicate alert suppression (`SET NX EX`), **6/6** shell/SQL/path-traversal tool-argument rejections, Redis TTL session eviction, live `outage-probe -> mock-echo` fallback, and single-use atomic Redis CAS concurrent approval race (`CONFLICT` emitted for loser).

### 3. Live Langfuse v2 Telemetry Snapshot (`sample_size = 50` Recent Traces)
Queried directly from `http://127.0.0.1:3000/api/public/traces?limit=50`:
- **By Trace Name:** `gateway-nvidia/nemotron-3.5-lightning-30b-a3b` (`16`), `gateway-nvidia/nemotron-3.5-super-vl-120b-a12b` (`16`), `blocked-or-failed-triage-small` (`11`), `blocked-or-failed-outage-probe` (`2`), `a5-outage-fallback` (`2`), `a4-triage-agent` (`2`), `blocked-or-failed-worker-large` (`1`).
- **By Tag:** `sovereign-gateway` (`46`), `guardrail-blocked` (`10`), `failure-or-guardrail` (`4`), `a4-agent` (`2`), `langgraph` (`2`), `a5-failure-mode` (`2`), `fallback` (`2`).

### 4. Visual Verification Evidence (LiteLLM & Langfuse Screenshots)

| Workstream / Test Case | What the Screenshot Shows | Capture |
| :--- | :--- | :--- |
| **A0 / A3: Model Aliases & Zero-Code Cutover** | LiteLLM Model Management displaying `triage-small` (`nemotron-3.5-light...`, `$0.15/$0.60`) and migrated `worker-large` (`nemotron-3.5-super...`, `$0.80/$1.60`) | ![LiteLLM Model Management](images/01-litellm-model-tiers.png) |
| **A1: Multi-Team Virtual Keys & Budget Cutoff** | LiteLLM Virtual Keys table showing masked keys (`sk-...`) across all 4 teams and the hard `$0` spend cutoff bar triggered on `team-budget-capped` (`< $0.0001 of $0`) | ![LiteLLM Virtual Keys](images/02-litellm-virtual-keys-budgets.png) |
| **A2: Pre-Call Blocking & Zero-Leak Telemetry** | Langfuse trace `1c3e4243` (`blocked-or-failed-triage-small`): pre-call guardrail blocked `AWS_OR_API_SECRET` while `redact_value()` scrubbed both `[REDACTED:INDIA_PAN]` and `[REDACTED:AWS_OR_API_SECRET]` before trace ingestion | ![Langfuse Guardrail Redaction](images/03-langfuse-guardrail-pii-redaction.png) |
| **A3: Tenant-Bound Redis Cache Hit** | Langfuse trace `25697a39`: repeat triage alert served with `cache_hit: true` under server-bound `User ID: team-sre-prod` | ![Langfuse Cache Hit](images/04-langfuse-redis-cache-hit.png) |
| **A3: Smart Complexity Routing (`triage-small`)** | Langfuse trace `e7b79fb5` (`gateway-nvidia/nemotron-3.5-lightning-30b-a3b`): routine P2 Kafka consumer lag alert classified in `0.43s` (`cache_hit: false`) | ![Langfuse Smart Routing](images/05-langfuse-smart-routing-small.png) |
| **A4: Bounded Triage Agent (`a4-triage-agent`)** | Langfuse trace tagged `a4-agent` + `langgraph`: P1 `CrashLoopBackOff` alert classified into strict JSON (`planned_probes`, `needs_more_probes: false`) in `0.77s` | ![Langfuse A4 Triage Agent](images/06-langfuse-a4-triage-agent.jpg) |
| **A0 / A3 / A5: Request Logs & `mock-echo` Fallback** | LiteLLM Request Logs timeline showing live `team-sre-prod` inference (`0.40s`–`1.51s`), cache hits (`0.00s`), and `openai/mock-echo` outage-fallback requests (`0.01s`–`0.02s`) | ![LiteLLM Request Logs](images/07-litellm-request-logs-fallback.jpg) |
