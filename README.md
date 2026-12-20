# Sovereign AI Control Plane

[![CI](https://github.com/gpu-stack/sovereign-ai-control-plane/actions/workflows/ci.yml/badge.svg)](https://github.com/gpu-stack/sovereign-ai-control-plane/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Reference implementation on synthetic data, not a compliance certification.

A governed LLM gateway and bounded-agent platform built on **LiteLLM Proxy**, **PostgreSQL**, **Redis**, **self-hosted Langfuse v2** and **LangGraph**. Applications talk to one OpenAI-compatible endpoint; the platform enforces team identity, model access, spend budgets, rate and concurrency limits, PII and prompt-injection guardrails, tenant-isolated caching, audit telemetry and human approval for agent actions. No vendor keys or policy logic live in application code.

Today the inference plane is hosted NVIDIA NIM endpoints (build.nvidia.com). The design target is hybrid routing to on-prem vLLM on sovereign GPUs, so sensitive traffic stays in-country and overflow goes to hosted models (Storyline B, see [Roadmap](#project-status-and-roadmap)).

**The problem it addresses:** enterprises want to ship LLM agents but cannot control cost, security or reliability once many teams and models are involved. This repository is a working, tested reference for the governance layer that makes that safe, with the failure modes it found along the way written up in [docs/BUILD_LOG.md](docs/BUILD_LOG.md).

---

## Results at a glance

Measured on an Apple M2 MacBook Air (8.0 GB RAM, macOS-15.6-arm64) running the full stack in Docker Compose. Figures **vary by run** (for example, cold-start vs. warm worker state); stress-test rows below quote the exact 3-run ranges from [docs/results/](docs/results/) (`stress_thundering_herd_run1.json` through `run3.json`, commit `892f82f`). Sample sizes are small and listed honestly in [Known limitations](#known-limitations).

| Area | Result | Evidence |
| :--- | :--- | :--- |
| Admission control | 25-request burst against `max_parallel_requests=3` (`mock-echo`): **3 admitted (`200`), 22 shed (`429`), 0 server `5xx`** across all 3 runs; shed P50 latency `259.9–1,139.9 ms` (varies by run) | [run1](docs/results/stress_thundering_herd_run1.json), [run2](docs/results/stress_thundering_herd_run2.json), [run3](docs/results/stress_thundering_herd_run3.json) |
| Gateway burst throughput (mock model) | Single Python worker (`mock-echo`): at 50 concurrent, `47.5–80.7 req/s` (`P95 = 588.9–995.2 ms`); at 150 concurrent, `44.6–58.1 req/s` (`P95 = 2,342.2–2,754.7 ms`); 100% `200 OK`, figures vary by run | [run1](docs/results/stress_thundering_herd_run1.json), [run2](docs/results/stress_thundering_herd_run2.json), [run3](docs/results/stress_thundering_herd_run3.json) |
| Guardrails | **9/9** injection, PII and secret payloads blocked; **0/5** false positives on operational logs (including 12-digit trace IDs) | [evals/test_a2_guardrails.py](evals/test_a2_guardrails.py) |
| Caching | Repeat-request speedup of **about 11x-28x across four recorded runs**; a spoofed `user` field cannot read another tenant's cache | [evals/test_a3_cache_and_routing.py](evals/test_a3_cache_and_routing.py), [BUILD_LOG](docs/BUILD_LOG.md), [e2e JSON](docs/results/e2e_verification_2026-12-18.json) |
| Routing | About **41-42% lower cost proxy** routing routine alerts to `triage-small` and complex RCAs to `worker-large` (12 prompts; quality not yet scored) | [evals/test_a3_cache_and_routing.py](evals/test_a3_cache_and_routing.py) |
| Agent safety | Loop ceiling of 5 steps, single-use Redis CAS approval tokens and a human approval gate before any mutating action | [evals/test_a4_triage_agent.py](evals/test_a4_triage_agent.py), [evals/test_a5_failure_modes.py](evals/test_a5_failure_modes.py) |
| Failure modes | **8 of 8** scenarios verified with mitigations and Langfuse/metric detection signals | [docs/FAILURE_MODES.md](docs/FAILURE_MODES.md) |
| Offline test suite | **31 offline tests** (21 unit/agent via `make test-unit` + 10 offline failure-mode tests) run with no Docker and no LLM calls in under 2 seconds | `make test-unit`, `pytest -m "not live" evals/test_a5_failure_modes.py` |

---

## Evidence

![Langfuse Guardrail Redaction](docs/images/03-langfuse-guardrail-pii-redaction.png)
*Pre-call guardrail blocking `AWS_OR_API_SECRET` while redacting PAN and API keys (`[REDACTED:INDIA_PAN]`, `[REDACTED:AWS_OR_API_SECRET]`) before Langfuse ingestion.*

![LiteLLM Virtual Keys](docs/images/02-litellm-virtual-keys-budgets.png)
*LiteLLM Virtual Keys enforcing masked credentials (`sk-...`), spend tracking, and the hard `$0` budget cutoff on `team-budget-capped`.*

![Langfuse A4 Triage Agent](docs/images/06-langfuse-a4-triage-agent.jpg)
*Langfuse `a4-triage-agent` trace capturing structured P1 JSON classification and probe planning on `triage-small`.*

---

## Architecture

A control plane separates policy, identity, routing and observability from the data plane that runs the models.

| Plane | Responsibility | Implementation |
| :--- | :--- | :--- |
| **Control plane** | Authentication, team virtual keys, model RBAC, USD budgets, RPM/TPM admission control, guardrails, tenant-isolated caching, fallback routing, audit telemetry | LiteLLM Proxy plus custom hooks ([sovereign_guardrail.py](gateway/sovereign_guardrail.py), [security_redactor.py](gateway/security_redactor.py), [langfuse_v2_callback.py](gateway/langfuse_v2_callback.py)), backed by PostgreSQL and Redis |
| **Inference plane** | Stateless token generation behind logical tier aliases (`triage-small`, `worker-large`) | Hosted NVIDIA NIM today; on-prem vLLM planned (Storyline B) |
| **Agent plane** | Bounded multi-step reasoning with a hard loop ceiling, team policy, idempotency, single-use CAS tokens and human approval before state changes | [agents/triage_agent.py](agents/triage_agent.py): LangGraph with `PlainRedisSaver` (TTL), `SET NX EX` idempotency, `ApprovalTokenStore` CAS, [tool_policy.yaml](agents/tool_policy.yaml), and `interrupt_before` |

Because applications only use logical aliases, a model retirement or provider change is a gateway config change. When NVIDIA retired `meta/llama-3.3-70b-instruct` (`HTTP 410 Gone`), moving `worker-large` to a different model needed no change to agent or client code ([build log finding #7](docs/BUILD_LOG.md)).

### Request and telemetry flow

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

### Bounded agent flow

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

## Quickstart

**Prerequisites:** Docker with Compose v2, Python 3.11 or newer (tested with 3.12), and a free API key from [build.nvidia.com](https://build.nvidia.com).

```bash
cp .env.example .env        # fill in NVIDIA_API_KEY and the secrets listed inside
make setup                  # creates .venv and installs requirements.txt
make up                     # starts Postgres, Redis, Langfuse, LiteLLM (waits for health)
make smoke                  # checks both model tiers answer through the gateway
make governance             # provisions the team virtual keys (idempotent)
```

Local UIs, bound to `127.0.0.1` only: LiteLLM `:4000`, Langfuse `:3000`, pgAdmin `:5050`, RedisInsight `:5540`.

### Run the tests

```bash
make test-unit                                                              # 21 offline unit/agent tests (< 1s, no Docker/LLM)
.venv/bin/python -m pytest -v evals/test_a5_failure_modes.py -m "not live"  # 10 offline failure-mode tests (< 1s, no Docker/LLM)
make test-failure-modes                                                     # all 11 A5 tests (10 offline + 1 live outage fallback)
make test-live                                                              # live governance, guardrail, cache/routing and agent tests
make stress                                                                 # thundering-herd burst and saturation profile
```

The free hosted tier is rate limited, so the live suite takes a few minutes and consumes a small number of requests.

---

## Failure modes covered

See [docs/FAILURE_MODES.md](docs/FAILURE_MODES.md) for the full **8 of 8** failure-mode matrix linking each scenario to its mitigation, detection signal, and fail-first regression test.

| Failure mode | Control | Evidence |
| :--- | :--- | :--- |
| Vendor lock-in, model retirement and provider outages | Logical aliases with fallbacks (`worker-large -> triage-small`, `outage-probe -> mock-echo` in [litellm_config.yaml](gateway/litellm_config.yaml)) | Build log #7, [A5 tests](evals/test_a5_failure_modes.py) |
| Reasoning models returning empty `content` on small token budgets | Gateway injects `enable_thinking: false` per alias | Build log #1 |
| Retry storms and thundering herds | Per-key `rpm_limit`, `tpm_limit`, `max_parallel_requests` via Redis; excess load shed with `429` | [stress test](evals/stress_thundering_herd.py), [A1 tests](evals/test_a1_governance.py) |
| Unbounded spend and unauthorized model access | Virtual keys with model allowlists and hard USD budgets (`422 budget_exceeded`) | [A1 tests](evals/test_a1_governance.py) |
| Prompt injection, PII and secret leakage | Pre-call scan of text, multipart content, `tool_calls` and `prompt`/`input`; post-call redaction of responses | [A2 eval](evals/test_a2_guardrails.py), [unit tests](evals/test_unit_guardrail.py) |
| Cross-tenant cache bleed and PII in traces | Tenant bound server-side from the authenticated key; redaction before Langfuse ingestion | [A3 tests](evals/test_a3_cache_and_routing.py), build log #6 |
| Observability stalling live inference | Bounded `asyncio.Queue` drained by a background worker; a hung Langfuse adds no caller latency | [unit tests](evals/test_unit_langfuse_logger.py) |
| Runaway agents, duplicate alerts, crafted tool args, state bloat and approval races | `max_steps = 5` halt, `SET NX EX` idempotency, strict Pydantic arg schemas, `PlainRedisSaver` TTL eviction, `ApprovalTokenStore` single-use Redis CAS and `interrupt_before` | [A4 tests](evals/test_a4_triage_agent.py), [A5 tests](evals/test_a5_failure_modes.py), [FAILURE_MODES.md](docs/FAILURE_MODES.md) |

---

## Project status and roadmap

The project pairs **Storyline A** (this repo: gateway governance, guardrails, observability, bounded triage agent and failure modes) with **Storyline B** (planned `bench/`: on-prem sovereign GPU vLLM benchmarks integrated for hybrid routing).

| ID | Workstream | Status |
| :--- | :--- | :--- |
| A0 | Environment, gateway and Langfuse skeleton | Done |
| A1 | Gateway governance: virtual keys, budgets, rate limits | Done |
| A2 | Guardrails (pre and post call) | Done; larger evaluation set planned |
| A3 | Tiered routing and tenant-isolated exact-match cache | Done; quality scoring planned |
| A4 | Bounded LangGraph triage agent with human approval | Done (`PlainRedisSaver` with TTL, `SET NX EX` idempotency, backoff+jitter retry, `tool_policy.yaml`, strict Pydantic arg schemas, and `interrupt_before`; see [AUDIT_A4.md](docs/AUDIT_A4.md)) |
| A5 | Failure-mode suite (8 scenarios, each with test, mitigation, detection) | Done (**8 of 8** scenarios covered — see [docs/FAILURE_MODES.md](docs/FAILURE_MODES.md) and [evals/test_a5_failure_modes.py](evals/test_a5_failure_modes.py)) |
| A6 | Evaluation harness and CI regression gate | In progress. CI runs all 31 offline tests (21 unit/agent + 10 failure-mode); threshold-based quality gate planned |
| A7 | Packaging: README, diagrams, results report, demo script | In progress |
| B0-B7 | On-prem A40 audit, vLLM baseline, benchmark matrix, cost per million tokens, sizing calculator, optional rented-GPU run, fine-tune to serve pipeline, NIM comparison | Planned (`bench/`) |
| I1-I3 | Register on-prem backend in the gateway, hybrid demo, unified write-up | Planned |

Note: [docs/BUILD_LOG.md](docs/BUILD_LOG.md) labels the Langfuse observability work "A5"; in the project plan that work belongs to the A0 skeleton and the A5 label is reserved for the failure-mode suite.

---

## Local proof of concept vs production

| Layer | This repository | Production target |
| :--- | :--- | :--- |
| Gateway compute | One LiteLLM worker (`47.5–80.7 req/s` at 50 concurrent; `44.6–58.1 req/s` at 150 concurrent; varies by run) | Stateless pods behind an L7 ingress, autoscaled on CPU and event-loop lag |
| State and cache | Single Postgres 16 and Redis 7 with local volumes | Managed multi-AZ Postgres, Redis Cluster or Sentinel, buffered spend writes |
| Observability | Single-container Langfuse v2 | Langfuse v3 with ClickHouse and object storage, OpenTelemetry export |
| Inference | Hosted NVIDIA NIM plus a `mock-echo` model | Hybrid: hosted APIs for low-sensitivity traffic, on-prem vLLM or NIM on sovereign GPUs for confidential workloads |
| Secrets | `.env` and a git-ignored `gateway/.issued_keys.json` | Vault or cloud KMS, OIDC/SSO-backed key rotation |
| Guardrails | Linear-time regexes, Verhoeff checksum, redactor | Edge regex filter plus a classifier or NER sidecar (for example Llama Guard or Presidio) for semantic and multi-turn attacks |

---

## Known limitations

- **Guardrails are pattern-based.** Regexes and checksums catch known formats and phrasings; they are not a semantic defense against novel jailbreaks.
- **Small evaluation sets.** The guardrail eval uses 9 positive and 5 negative cases; the routing result uses 12 prompts and measures cost, not answer quality. Treat percentages as indicative.
- **Cost figures are a proxy.** Prices in `model_info` are assumed reference values; the free hosted tier has no per-token billing.
- **Cache is exact-match.** Semantic caching is not implemented.
- **Agent state uses plain Redis hashes with TTL.** `PlainRedisSaver` persists checkpoints on `redis:7-alpine` with a 3600s default TTL (`TTLMemoryRedis` is allowed only via `use_in_memory_redis=True` for tests); it supports exact `thread_id` resume rather than RediSearch cross-thread queries (see [ADR-002](docs/adr/002-agent-state.md)).
- **Single-machine performance.** Burst figures on a laptop; not production capacity.
- **Hosted endpoints are for prototyping.** Free-tier limits and terms can change; load tests use the gateway's own admission control rather than sustained upstream traffic.

---

## Repository map

```text
sovereign-ai-control-plane/
├── LICENSE                           # MIT License
├── Makefile                          # setup, up, smoke, governance, test-unit, test-live, test-failure-modes, stress, lint
├── docker-compose.yml                # Postgres, Redis, Langfuse v2, LiteLLM, pgAdmin, RedisInsight (image digests pinned)
├── .env.example                      # required secrets template
├── requirements.txt                  # pinned Python dependencies
├── .github/workflows/ci.yml          # lint, 31 offline tests (unit + failure-mode), compose config check
├── docs/
│   ├── AUDIT_A4.md                   # Workstream A4 security/reliability audit and remediation record
│   ├── BUILD_LOG.md                  # dated findings, measurements and "what surprised me" notes
│   ├── FAILURE_MODES.md              # 8/8 failure-mode matrix, detection signals and offline test scope
│   ├── adr/
│   │   ├── 001-gateway-and-provider-abstraction.md
│   │   └── 002-agent-state.md        # plain-Redis TTL checkpointer vs Redis Stack modules
│   ├── images/                       # verified LiteLLM & Langfuse UI captures (01–07)
│   └── results/
│       ├── e2e_verification_2026-12-18.json
│       └── stress_thundering_herd_run{1,2,3}.json
├── infra/postgres/init-langfuse.sql  # creates the langfuse database on a clean volume
├── gateway/
│   ├── litellm_config.yaml           # tiers, fallbacks, pricing, cache, guardrails, callbacks
│   ├── security_redactor.py          # shared PII, secret and injection scanner and redactor
│   ├── sovereign_guardrail.py        # pre-call blocker, tenant binding, post-call redaction
│   ├── langfuse_v2_callback.py       # non-blocking Langfuse v2 ingestion logger
│   ├── setup_governance.py           # idempotent virtual-key provisioning (--rotate supported)
│   └── smoke_test.py                 # readiness check for both model tiers
├── agents/
│   ├── policies.py                   # YAML team authorization + strict Pydantic arg schemas
│   ├── redis_store.py                # SET NX EX idempotency, ApprovalTokenStore (CAS) + PlainRedisSaver (TTL)
│   ├── tool_policy.yaml              # per-team allowed probes, mutations, namespaces, services
│   └── triage_agent.py               # bounded LangGraph SRE triage agent (key-bound team, backoff+jitter)
└── evals/
    ├── test_unit_guardrail.py        # 5 offline guardrail, redaction and tenant-binding tests
    ├── test_unit_langfuse_logger.py  # 3 offline non-blocking logger and zero-leak tests
    ├── test_a1_governance.py         # live RBAC, rate-limit and budget tests
    ├── test_a2_guardrails.py         # live guardrail catch and false-positive eval
    ├── test_a3_cache_and_routing.py  # live cache, isolation and routing tests
    ├── test_a4_triage_agent.py       # 13 offline hardening/safety tests + 1 live end-to-end
    ├── test_a5_failure_modes.py      # 10 offline failure-mode tests + 1 live outage-fallback test
    └── stress_thundering_herd.py     # burst admission and saturation profile (--json-out)
```

## Further reading

- [docs/BUILD_LOG.md](docs/BUILD_LOG.md): chronological findings with measurements
- [docs/AUDIT_A4.md](docs/AUDIT_A4.md): Workstream A4 security/reliability audit and remediation record
- [docs/FAILURE_MODES.md](docs/FAILURE_MODES.md): 8/8 failure-mode coverage matrix, mitigations and detection signals
- [docs/adr/001-gateway-and-provider-abstraction.md](docs/adr/001-gateway-and-provider-abstraction.md): why a central gateway, with evidence and trade-offs
- [docs/adr/002-agent-state.md](docs/adr/002-agent-state.md): plain-Redis TTL checkpointing (`PlainRedisSaver`) vs Redis Stack modules
