# ADR-001: Central governance and provider abstraction via LiteLLM Proxy

**Status:** Accepted
**Scope:** Storyline A (hosted inference), designed to extend to Storyline B (on-prem vLLM)

## Context

Several teams need LLM access, and each has different model entitlements, budgets and data-handling rules. Without a central layer, every application embeds vendor keys, retry policy, PII handling and cost tracking, and a provider change or model retirement means editing every client. The platform must also be able to route between hosted endpoints (build.nvidia.com) and on-prem sovereign endpoints (vLLM on GPU hardware) without application changes.

## Decision

Run LiteLLM as an OpenAI-compatible proxy that owns policy and routing:

- **Identity and limits:** per-team virtual keys with model allowlists, USD budgets and RPM, TPM and concurrency limits, stored in PostgreSQL and enforced through Redis.
- **Provider abstraction:** applications call logical aliases (`triage-small`, `worker-large`); the gateway maps them to upstream models and defines fallbacks.
- **Guardrails:** custom pre-call and post-call hooks for injection, PII and secrets, with the tenant bound server-side from the authenticated key.
- **Caching:** Redis exact-match response cache, scoped per tenant. Semantic caching is out of scope for now.
- **Telemetry:** a non-blocking logger sends redacted traces to self-hosted Langfuse v2.

## Evidence

Measured results are recorded in [docs/BUILD_LOG.md](../BUILD_LOG.md):

- A model retirement (`HTTP 410`) was absorbed by editing one alias in gateway config, with no agent or client code change (finding #7).
- Per-key limits shed a 25-request burst with 3 admitted, 22 rejected with `429` and no server errors (stress test).
- Binding the tenant server-side closed a cross-tenant cache-probing gap and a PII leak into traces (finding #6).
- A stalled Langfuse server added no caller latency in the offline logger tests.

## Consequences and trade-offs

- **Single choke point.** The gateway is now a critical dependency. The local single-worker setup measured `47.5–80.7 req/s` at 50 concurrent requests and `44.6–58.1 req/s` at 150 concurrent requests across 3 runs (`docs/results/stress_thundering_herd_run1.json`–`run3.json`, varying by run); production needs stateless replicas behind a load balancer and a managed database and cache.
- **Python proxy overhead.** Added latency and throughput limits are acceptable for LLM workloads, where model latency dominates, but must be measured per deployment.
- **Guardrail coverage.** Regex and checksum guardrails are fast and deterministic but miss semantic attacks; a classifier or NER sidecar is the planned next layer.
- **Version coupling.** The proxy's default Langfuse exporter targets Langfuse v3, so a custom v2 ingestion logger was written to avoid heavier infrastructure locally (finding #5).
- **Hybrid routing is not yet exercised.** The on-prem route is a design target until Storyline B provides a vLLM backend and routing-by-sensitivity tests.

## Alternatives considered

- **Per-application SDK integration:** simplest to start, but duplicates policy and keys in every service and cannot enforce limits centrally.
- **Library-level middleware inside each app:** better than raw SDK calls, but still cannot give cross-team budgets or a single audit trail.
