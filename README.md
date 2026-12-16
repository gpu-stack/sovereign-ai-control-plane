# Sovereign AI Control Plane

Centralized AI gateway and governance control plane built on **LiteLLM Proxy**, **PostgreSQL**, **Redis**, and **self-hosted Langfuse v2**, routing OpenAI-compatible workloads across logical tiers (`triage-small`, `worker-large`) with pre/post-call PII and prompt-injection guardrails.

## Architecture Overview

1. **Gateway (`gateway/litellm_config.yaml`)**: OpenAI-compatible proxy (`127.0.0.1:4000`) with model aliasing, fallback routing (`worker-large` -> `triage-small`), explicit token pricing (`model_info`), and Redis response caching (`ttl: 300s`).
2. **Security & Zero-Leak Guardrail (`gateway/sovereign_guardrail.py`, `gateway/security_redactor.py`)**:
   - Enforces server-side tenant cache isolation by binding `data["user"]` from the authenticated virtual key.
   - Scans string messages, multipart content lists, `tool_calls`, `prompt`, and `input` for prompt injections, leaked secrets, and PII (with Verhoeff-checked Aadhaar detection).
   - Redacts accidental PII/secret leakage in `post_call` responses.
3. **Non-Blocking Observability (`gateway/langfuse_v2_callback.py`)**: Bounded `asyncio.Queue` + background worker + pooled `httpx.AsyncClient` exporting redacted traces to Langfuse v2 (`/api/public/ingestion`) without blocking request latency.
4. **Multi-Team Governance (`gateway/setup_governance.py`)**: Idempotent virtual key provisioning with per-team model RBAC, RPM/TPM limits, and USD budgets.

## Quickstart

```bash
cp .env.example .env
# Populate API keys and secrets in .env

docker compose up -d
.venv/bin/python gateway/smoke_test.py
.venv/bin/python gateway/setup_governance.py
```

## Verification

```bash
# Fast offline unit tests (no Docker / LLM calls)
.venv/bin/pytest -v evals/test_unit_guardrail.py evals/test_unit_langfuse_logger.py

# Live integration & governance evals (requires running stack + .issued_keys.json)
.venv/bin/pytest -v -s evals/test_a1_governance.py evals/test_a2_guardrails.py evals/test_a3_cache_and_routing.py
```
