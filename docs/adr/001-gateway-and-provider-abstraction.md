# ADR-001: Centralizing Governance & Hybrid Routing via LiteLLM Proxy

## Context
Enterprises require unified budget enforcement, PII/injection guardrails, and seamless failover between external APIs (`build.nvidia.com`) and on-prem sovereign endpoints (`vLLM` on A40) without rewriting application code.

## Decision
Deploy LiteLLM as an OpenAI-compatible control-plane proxy backed by Postgres (keys/spend) and Redis (rate limits/semantic cache), exporting traces to self-hosted Langfuse.

## Measured Evidence & Trade-offs
- (To be populated after A0/A1 verification)
