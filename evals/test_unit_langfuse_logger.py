"""Offline async unit tests for LangfuseV2DirectLogger (zero leaks & non-freezing)."""

import asyncio
import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx

from gateway.langfuse_v2_callback import LangfuseV2DirectLogger


def _make_logger(handler, *, max_queue_size: int = 100) -> LangfuseV2DirectLogger:
    logger = LangfuseV2DirectLogger(
        max_queue_size=max_queue_size,
        timeout_seconds=1.0,
        connect_timeout_seconds=0.5,
        transport=httpx.MockTransport(handler),
    )
    logger.host = "http://mock-langfuse"
    logger.public_key = "pk-test"
    logger.secret_key = "sk-test"
    return logger


def test_langfuse_logger_redacts_pii_and_secrets_in_payload():
    captured_batches = []

    async def handler(request: httpx.Request) -> httpx.Response:
        captured_batches.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"successes": [], "errors": []})

    async def run():
        logger = _make_logger(handler)
        try:
            logger.enqueue_failure_event(
                kwargs={
                    "model": "triage-small",
                    "user": "team-sre-prod",
                    "messages": [
                        {
                            "role": "user",
                            "content": "PAN ABCDE1234F leaked key AKIAIOSFODNN7EXAMPLE email ops@corp.in",
                        }
                    ],
                    "exception": "[SovereignGuardrail] BLOCKED_SENSITIVE_PII: AKIAIOSFODNN7EXAMPLE",
                    "audit_status": "guardrail_blocked",
                }
            )
            await logger.async_log_success_event(
                kwargs={
                    "model": "triage-small",
                    "user": "team-sre-prod",
                    "messages": [{"role": "user", "content": "Hello"}],
                },
                response_obj=SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(content="Use key " + "sk-proj-" + "1234567890abcdefghijkl")
                        )
                    ],
                    usage=SimpleNamespace(prompt_tokens=4, completion_tokens=6, total_tokens=10),
                ),
                start_time=datetime.now(timezone.utc),
                end_time=datetime.now(timezone.utc),
            )
            await logger.flush(timeout=2.0)
        finally:
            await logger.aclose()

    asyncio.run(run())
    assert len(captured_batches) == 2

    serialized = json.dumps(captured_batches)
    for raw_secret in ("ABCDE1234F", "AKIAIOSFODNN7EXAMPLE", "ops@corp.in", "sk-proj-" + "1234567890abcdefghijkl"):
        assert raw_secret not in serialized
    assert "[REDACTED:INDIA_PAN]" in serialized
    assert "[REDACTED:AWS_OR_API_SECRET]" in serialized
    assert "[REDACTED:EMAIL]" in serialized

    fail_trace = captured_batches[0]["batch"][0]["body"]
    assert fail_trace["userId"] == "team-sre-prod"
    gen_body = captured_batches[1]["batch"][1]["body"]
    assert "startTime" in gen_body and "endTime" in gen_body


def test_langfuse_logger_is_non_blocking_when_upstream_hangs():
    async def slow_handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(3.0)
        return httpx.Response(200, json={})

    async def run():
        logger = _make_logger(slow_handler)
        t0 = time.perf_counter()
        try:
            await logger.async_log_success_event(
                kwargs={
                    "model": "triage-small",
                    "user": "team-sre-prod",
                    "messages": [{"role": "user", "content": "Ping"}],
                },
                response_obj=SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="OK"))],
                    usage=None,
                ),
                start_time=time.time(),
                end_time=time.time(),
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert elapsed_ms < 50.0, f"Logger blocked caller for {elapsed_ms:.1f}ms!"
        finally:
            await logger.aclose()

    asyncio.run(run())


def test_langfuse_logger_handles_backpressure_and_207_errors():
    async def partial_error_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(207, json={"successes": [], "errors": [{"id": "1", "message": "bad schema"}]})

    async def run():
        logger = _make_logger(partial_error_handler, max_queue_size=2)
        try:
            for i in range(5):
                ok = logger.enqueue_failure_event(
                    kwargs={"model": "triage-small", "messages": [{"role": "user", "content": f"msg-{i}"}]}
                )
                assert ok is True
            assert logger.dropped_count == 3
            await logger.flush(timeout=2.0)
            assert logger.error_count == 2
        finally:
            await logger.aclose()

    asyncio.run(run())
