# Sovereign AI Control Plane

A centralized **AI Gateway, Security, Governance, and Bounded-Agent Control Plane** built on **LiteLLM Proxy**, **PostgreSQL**, **Redis**, **self-hosted Langfuse v2**, and **LangGraph**.

It gives engineering teams a single OpenAI-compatible endpoint (`http://localhost:4000/v1`) while enforcing multi-team RBAC, spend budgets, rate/concurrency admission control, pre/post-call PII & prompt-injection guardrails, tenant-isolated caching, non-blocking audit telemetry, and human-gated agent execution—without embedding vendor keys or policy logic inside application code.

---

## Why We Call It a "Control Plane"

In infrastructure engineering, a **control plane** separates *policy, identity, routing, and observability* from the *data/inference plane* that actually runs compute:

| Plane | Responsibility | Implementation in This Repo |
| :--- | :--- | :--- |
| **Control Plane** | Authentication, team virtual keys, model RBAC, USD budgets, RPM/TPM admission control, PII/injection guardrails, tenant-isolated caching, fallback routing, and audit telemetry | LiteLLM Proxy + custom Python hooks ([sovereign_guardrail.py](gateway/sovereign_guardrail.py), [security_redactor.py](gateway/security_redactor.py), [langfuse_v2_callback.py](gateway/langfuse_v2_callback.py)), backed by PostgreSQL & Redis |
| **Inference / Data Plane** | Stateless token generation behind logical tier aliases (`triage-small`, `worker-large`) | External NVIDIA NIM endpoints (`integrate.api.nvidia.com/v1`) today; designed for seamless hybrid cutover to on-prem `vLLM` sovereign GPUs (Storyline B) |
| **Agent Plane** | Bounded multi-step reasoning with hard loop ceilings and Human-in-the-Loop (HITL) approval before state mutation | [agents/triage_agent.py](agents/triage_agent.py) (`LangGraph` + `MemorySaver` + `interrupt_before`) |

Because applications only ever speak to logical aliases (`triage-small`, `worker-large`), upstream model retirements or provider migrations happen **purely in gateway config**. When NVIDIA retired `meta/llama-3.3-70b-instruct` (`HTTP 410 Gone`), cutting `worker-large` over to `nvidia/nemotron-3.5-super-vl-120b-a12b` required **zero changes** to agent or client code.

---

## What Problems This Solves & How

| Enterprise AI Failure Mode | How This Control Plane Solves It |
| :--- | :--- |
| **Vendor lock-in & sudden model EOL (`HTTP 410`)** | Clients target logical tiers (`triage-small`, `worker-large`) with automatic fallback (`worker-large -> triage-small`) in [gateway/litellm_config.yaml](gateway/litellm_config.yaml). |
| **Reasoning-model silent `None` responses** | Reasoning models (`enable_thinking=True` by default) exhaust tight `max_tokens` budgets on hidden thoughts. The gateway injects `chat_template_kwargs: {enable_thinking: false}` transparently. |
| **SDK retry storms & thundering herds** | Enforces per-key `rpm_limit`, `tpm_limit`, and `max_parallel_requests` via Redis, shedding excess burst traffic (`HTTP 429`) in ~287ms with zero `5xx` errors. |
| **Unbounded spend & unauthorized model access** | Virtual keys enforce per-team model allowlists (`400/403`) and hard USD spend cutoffs (`HTTP 422 budget_exceeded`) using explicit `model_info` token pricing in PostgreSQL. |
| **Prompt injection, PII, & secret exfiltration** | Pre-call guardrail scans strings, multipart content arrays, `tool_calls`, and `prompt`/`input` for injections, Indian/US PII (`PAN`, Verhoeff/context `Aadhaar`, `SSN`, `EMAIL`), and credentials (`AKIA...`, `sk-`, `nvapi-`, PEM keys, DB DSNs). Post-call hook redacts accidental leaks in model outputs. |
| **Cross-tenant cache bleed & observability leaks** | Server-side hook overwrites `data["user"]` from the authenticated virtual key (preventing client spoofing of Redis cache buckets), and redacts all PII/secrets before sending traces to Langfuse. |
| **Observability stalling live inference** | `LangfuseV2DirectLogger` buffers traces into a bounded `asyncio.Queue` drained by a background worker over a pooled `httpx.AsyncClient`—a stalled Langfuse server adds `0ms` to caller latency. |
| **Runaway autonomous agents & unsafe mutations** | LangGraph triage agent enforces `max_steps = 5` (`loop_capped = True` graceful halt) and pauses via `interrupt_before=["execute_remediation"]` until a human sets `approved = True`. |

---

## Architecture & Request Flow

### End-to-End Control Plane Data & Telemetry Flow

```mermaid
flowchart TD
    Client["Client Apps / LangGraph Agent (agents/triage_agent.py)"] -->|"OpenAI SDK + Virtual Key (127.0.0.1:4000/v1)"| Gateway

    subgraph CP["Sovereign AI Control Plane (Docker Compose)"]
        Gateway["LiteLLM Proxy (:4000)"]
        PG[("PostgreSQL 16\nKeys, RBAC, Spend Ledger")]
        RD[("Redis 7\nRPM/TPM Limits & Exact Cache")]
        Pre["Pre-Call Guardrail\n1. Overwrite data['user'] from Key\n2. Scan Text, Multipart, Tool Calls"]
        Router["Tier Router & Fallback\ntriage-small / worker-large / mock-echo"]
        Post["Post-Call Guardrail\nRedact PII & Secrets in Response"]
        Queue["Non-Blocking Telemetry\nBounded asyncio.Queue + Pooled httpx"]
        LF["Self-Hosted Langfuse v2 (:3000)\nRedacted Audit & Gen Traces"]

        Gateway <-->|"Verify Key, RBAC, Budget"| PG
        Gateway <-->|"Check Limits & Cache Hit/Miss"| RD
        Gateway -->|"On Cache Miss"| Pre
        Pre -->|"Blocked -> Redact & Enqueue"| Queue
        Pre -->|"Allowed"| Router
        Router -->|"Response"| Post
        Post -->|"Enqueue Redacted Trace"| Queue
        Queue -->|"POST /api/public/ingestion"| LF
    end

    Router -->|"HTTPS + NVIDIA_API_KEY"| NIM["NVIDIA NIM Cloud\nNemotron 30B / 120B"]
    Router -.->|"Storyline B (Planned)"| VLLM["On-Prem Sovereign vLLM\nA40 / H100 GPUs"]
```

### Bounded Agent Flow (`Workstream A4`)

```mermaid
flowchart LR
    S(["START"]) --> Classify["classify_and_plan\n(triage-small)\nstep_count += 1"]
    Classify -->|"step_count >= 5"| Cap["halt_on_loop_cap\n(loop_capped=True)"]
    Classify -->|"step_count < 5"| Probes["run_probes\n(Read-Only SRE Tools)\nstep_count += 1"]
    Probes -->|"step_count >= 5"| Cap
    Probes -->|"needs_more_probes=True"| Classify
    Probes -->|"needs_more_probes=False"| RCA["synthesize_rca\n(worker-large)\nstep_count += 1"]
    RCA -->|"action == none"| Summary["final_summary"]
    RCA -->|"mutating action\n[HITL Interrupt Gate]"| Exec["execute_remediation\n(approved=True -> Execute\napproved=False -> Abort)"]
    Exec --> Summary
    Cap --> Summary
    Summary --> E(["END"])
```

---

## What We Built & Verified (Workstreams A0–A5)

Every capability in this repo is backed by automated offline unit tests and live integration benchmarks documented in [docs/BUILD_LOG.md](docs/BUILD_LOG.md):

- **A0 — Gateway & Reasoning-Token Fix:** OpenAI-compatible routing through `http://localhost:4000/v1`, neutralizing silent `None` responses via `enable_thinking: false`.
- **A1 — Multi-Team Governance & Hard Budgets:** Provisioned `team-sre-prod`, `team-sandbox-tight`, and `team-budget-capped` via [gateway/setup_governance.py](gateway/setup_governance.py); verified RBAC blocking (`400/403`), RPM enforcement (`429`), and hard spend cutoffs (`422 budget_exceeded`).
- **A1 (Perf) — Thundering-Herd Admission Control:** [evals/stress_thundering_herd.py](evals/stress_thundering_herd.py) proved exact `max_parallel_requests=3` admission (`3` admitted / `22` shed with `429` in ~`287ms` P50, `0` server `5xx`) and identified the single-worker Python proxy saturation knee at **~75–80 RPS** (`P95 = 630ms` at 50 concurrent vs. `2,075ms` at 150 concurrent).
- **A2 — Pre/Post-Call Guardrails & Zero-Leak Hardening:** Achieved **100.0% (9/9)** catch rate across injections, multipart payloads, PII, and leaked keys with **0.0% (0/5)** false positives on ops logs (including 12-digit trace/span IDs), plus **8/8** offline unit tests verifying post-call redaction and non-blocking logger resilience.
- **A3 — Tenant-Isolated Redis Cache & Smart Routing:** Verified **13.8x–28.2x** cache-hit latency speedup, proved spoofed `"user"` headers cannot read another tenant's cache, and measured **41.0%–42.0%** cost-proxy savings routing routine alerts to `triage-small` vs. complex RCAs to `worker-large`.
- **A4 — Bounded LangGraph Triage Agent:** Implemented [agents/triage_agent.py](agents/triage_agent.py) with read-only SRE probes (`check_pod_health`, `fetch_service_logs`, `query_prometheus_metrics`), `max_steps = 5` loop cap, `MemorySaver` HITL `interrupt_before=["execute_remediation"]`, and Langfuse trace attribution (`3/3` tests passing).
- **A5 — Self-Hosted Langfuse v2 Observability:** Wired lightweight single-container `langfuse:2` backed by a dedicated `langfuse` database in PostgreSQL and a custom async `/api/public/ingestion` logger.

---

## Local POC vs. Production Environment

This repository runs the entire control plane locally on Docker Compose for rapid empirical validation. Below is how each component maps to a hardened production deployment:

| Layer | Local POC (This Repo) | Production Target Topology |
| :--- | :--- | :--- |
| **Gateway Compute** | Single-worker `poc-litellm` container (`~75–80 RPS` knee) | Horizontally scaled stateless LiteLLM pods behind an L7 ingress / Envoy gateway with autoscaling on CPU & event-loop lag |
| **State & Caching** | Single `postgres:16-alpine` + `redis:7-alpine` with local bind mounts | Multi-AZ managed PostgreSQL + Redis Cluster/Sentinel; Redis-buffered spend writes + Pub/Sub/Kafka smoothing to absorb burst telemetry |
| **Observability** | Single-container `langfuse:2` (`POST /api/public/ingestion`) | Langfuse v3 with ClickHouse, S3/MinIO object storage, async worker pools, and OpenTelemetry export |
| **Inference Plane** | NVIDIA NIM cloud (`triage-small`, `worker-large`) + `mock-echo` | Hybrid routing: external APIs for public/low-sensitivity traffic + on-prem `vLLM` / NIM clusters on sovereign GPUs for confidential/PII-bearing workloads (Storyline B, `bench/`) |
| **Secrets & Keys** | `.env` + `gateway/.issued_keys.json` (`0600`) | Vault / Cloud KMS / External Secrets Operator + OIDC/SSO-backed virtual key lifecycle rotation |
| **Guardrails** | Deterministic linear-time regexes + Verhoeff checksum + redactor | Layered defense: fast regex/checksum filter at edge + local classifier/NER sidecar (e.g., Llama Guard / Presidio) for semantic jailbreak & multi-turn detection |

---

## Repository Map

```text
sovereign-ai-control-plane/
├── docker-compose.yml               # Pinned stack: Postgres, Redis, Langfuse v2, LiteLLM, pgAdmin, RedisInsight
├── .env.example                     # Template for required gateway, DB, Redis, and Langfuse secrets
├── requirements.txt                 # Python client, LangGraph, OpenAI SDK, and pytest dependencies
├── docs/
│   ├── adr/001-gateway-and-provider-abstraction.md
│   └── BUILD_LOG.md                 # Chronological empirical log & architectural findings (#1–#7)
├── infra/postgres/
│   └── init-langfuse.sql            # Auto-provisions the `langfuse` DB on clean Postgres volumes
├── gateway/
│   ├── litellm_config.yaml          # Model tiers, fallbacks, token pricing, Redis cache, guardrails, callbacks
│   ├── security_redactor.py         # Shared PII/secret/injection scanner & non-mutating redactor
│   ├── sovereign_guardrail.py       # Pre-call blocker, server-side tenant cache binding, post-call redactor
│   ├── langfuse_v2_callback.py      # Non-blocking queued async Langfuse v2 `/api/public/ingestion` logger
│   ├── setup_governance.py          # Idempotent virtual-key provisioning (`--rotate` supported)
│   └── smoke_test.py                # Basic readiness check across `triage-small` & `worker-large`
├── agents/
│   └── triage_agent.py              # Bounded LangGraph SRE triage agent (`max_steps=5` + HITL interrupt)
└── evals/
    ├── test_unit_guardrail.py       # Offline tests: bypass vectors, Verhoeff/ops-ID FP, tenant binding, post-call redaction
    ├── test_unit_langfuse_logger.py # Offline tests: zero-leak payloads, non-freezing hung upstream, 207/backpressure
    ├── test_a1_governance.py        # Live RBAC, 429 RPM, and 422 budget-cutoff checks
    ├── test_a2_guardrails.py        # Live guardrail catch/FP eval + Langfuse zero-PII audit check
    ├── test_a3_cache_and_routing.py # Live Redis hit/miss, spoofed-user cache isolation, cost-proxy savings
    ├── test_a4_triage_agent.py      # Offline loop-cap & HITL rejection + live gateway/Langfuse E2E
    └── stress_thundering_herd.py    # Concurrent burst admission control & saturation knee profiler
```

---

## Quickstart & Verification

### 1. Boot the Control Plane
```bash
cp .env.example .env
# Fill in NVIDIA_API_KEY, LITELLM_MASTER_KEY, LITELLM_SALT_KEY, POSTGRES_PASSWORD,
# REDIS_PASSWORD, and LANGFUSE_* keys in .env

docker compose up -d --wait
.venv/bin/python gateway/smoke_test.py
.venv/bin/python gateway/setup_governance.py
```

Local UIs (bound strictly to `127.0.0.1`):
- **LiteLLM Proxy:** `http://127.0.0.1:4000`
- **Langfuse v2:** `http://127.0.0.1:3000`
- **pgAdmin 4:** `http://127.0.0.1:5050`
- **RedisInsight:** `http://127.0.0.1:5540`

### 2. Run Offline Unit Tests (Zero Docker / LLM Calls, `<2s`)
```bash
.venv/bin/python -m pytest -v evals/test_unit_guardrail.py evals/test_unit_langfuse_logger.py
.venv/bin/python -m pytest -v evals/test_a4_triage_agent.py -k "offline"
```

### 3. Run Full Live Integration & Stress Suite
```bash
.venv/bin/python -m pytest -v -s \
  evals/test_a1_governance.py \
  evals/test_a2_guardrails.py \
  evals/test_a3_cache_and_routing.py \
  evals/test_a4_triage_agent.py

.venv/bin/python evals/stress_thundering_herd.py
```
