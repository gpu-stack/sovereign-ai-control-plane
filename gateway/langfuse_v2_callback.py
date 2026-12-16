"""Non-blocking, redacted Langfuse v2 ingestion logger for LiteLLM Proxy."""

import asyncio
import os
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

try:
    from litellm.integrations.custom_logger import CustomLogger
except ImportError:  # pragma: no cover - allows standalone unit tests outside container
    class CustomLogger:  # type: ignore[no-redef]
        pass

try:
    from gateway.security_redactor import redact_text, redact_value
except ImportError:
    from security_redactor import redact_text, redact_value


def _to_iso(ts: Any) -> str:
    if isinstance(ts, datetime):
        if ts.tzinfo is None:
            return ts.replace(tzinfo=timezone.utc).isoformat()
        return ts.astimezone(timezone.utc).isoformat()
    if isinstance(ts, (int, float)):
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    return datetime.now(timezone.utc).isoformat()


def _extract_output_text(response_obj: Any) -> str:
    choices = getattr(response_obj, "choices", None)
    if not choices:
        return ""
    first = choices[0]
    message = getattr(first, "message", None)
    if message is not None:
        content = getattr(message, "content", None)
        if isinstance(content, str):
            return content
    text = getattr(first, "text", None)
    return text if isinstance(text, str) else ""


class LangfuseV2DirectLogger(CustomLogger):
    """Async buffered logger targeting Langfuse v2 `/api/public/ingestion`.

    Uses a bounded `asyncio.Queue`, a single background drain task, and a
    reusable `httpx.AsyncClient` connection pool so Langfuse slowness or
    outages never block or freeze gateway requests.
    """

    def __init__(
        self,
        *,
        max_queue_size: int = 1000,
        timeout_seconds: float = 5.0,
        connect_timeout_seconds: float = 2.0,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ):
        self.host = os.getenv("LANGFUSE_HOST", "http://langfuse:3000").rstrip("/")
        self.public_key = os.getenv("LANGFUSE_PUBLIC_KEY", "")
        self.secret_key = os.getenv("LANGFUSE_SECRET_KEY", "")
        self.max_queue_size = max_queue_size
        self.timeout_seconds = timeout_seconds
        self.connect_timeout_seconds = connect_timeout_seconds
        self._transport = transport

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._queue: Optional[asyncio.Queue] = None
        self._worker_task: Optional[asyncio.Task] = None
        self._client: Optional[httpx.AsyncClient] = None

        self.dropped_count: int = 0
        self.error_count: int = 0
        self.sent_count: int = 0

    def _ensure_worker(self) -> Optional[asyncio.Queue]:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None

        if self._loop is not loop:
            # New event loop (e.g. across test functions): reset loop-bound primitives.
            self._loop = loop
            self._queue = asyncio.Queue(maxsize=self.max_queue_size)
            self._worker_task = None
            self._client = None

        if self._queue is None:
            self._queue = asyncio.Queue(maxsize=self.max_queue_size)

        if self._worker_task is None or self._worker_task.done():
            self._worker_task = loop.create_task(self._drain_loop())

        return self._queue

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            timeout = httpx.Timeout(self.timeout_seconds, connect=self.connect_timeout_seconds)
            limits = httpx.Limits(max_connections=20, max_keepalive_connections=10)
            kwargs: Dict[str, Any] = {"timeout": timeout, "limits": limits}
            if self._transport is not None:
                kwargs["transport"] = self._transport
            self._client = httpx.AsyncClient(**kwargs)
        return self._client

    async def _send_batch(self, batch: List[Dict[str, Any]]) -> None:
        if not self.public_key or not self.secret_key:
            return
        client = self._get_client()
        resp = await client.post(
            f"{self.host}/api/public/ingestion",
            auth=(self.public_key, self.secret_key),
            json={"batch": batch},
        )
        if resp.status_code >= 400:
            self.error_count += 1
            print(f"[LangfuseV2DirectLogger] HTTP {resp.status_code} from ingestion")
            return
        if resp.status_code == 207:
            try:
                body = resp.json()
                errors = body.get("errors") or []
                if errors:
                    self.error_count += len(errors)
                    print(f"[LangfuseV2DirectLogger] Partial ingestion errors: {errors[:2]}")
                    return
            except Exception:
                pass
        self.sent_count += 1

    async def _drain_loop(self) -> None:
        assert self._queue is not None
        while True:
            batch = await self._queue.get()
            try:
                await self._send_batch(batch)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.error_count += 1
                print(f"[LangfuseV2DirectLogger] background send error: {exc}")
            finally:
                self._queue.task_done()

    def enqueue_batch(self, batch: List[Dict[str, Any]]) -> bool:
        """Queue a telemetry batch without awaiting network I/O.

        If the queue is full, drops the oldest item to prevent unbounded memory growth.
        """
        if not self.public_key or not self.secret_key:
            return False
        queue = self._ensure_worker()
        if queue is None:
            return False

        if queue.full():
            try:
                queue.get_nowait()
                queue.task_done()
                self.dropped_count += 1
            except asyncio.QueueEmpty:
                pass

        try:
            queue.put_nowait(batch)
            return True
        except asyncio.QueueFull:
            self.dropped_count += 1
            return False

    async def flush(self, timeout: float = 2.0) -> None:
        """Wait up to `timeout` seconds for queued telemetry batches to drain."""
        if self._queue is None:
            return
        try:
            await asyncio.wait_for(self._queue.join(), timeout=timeout)
        except asyncio.TimeoutError:
            pass

    async def aclose(self) -> None:
        """Cancel background worker and close the pooled HTTP client."""
        if self._worker_task is not None and not self._worker_task.done():
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()

    def build_success_batch(self, kwargs: Dict[str, Any], response_obj: Any, start_time: Any, end_time: Any) -> List[Dict[str, Any]]:
        trace_id = str(uuid.uuid4())
        gen_id = str(uuid.uuid4())
        litellm_params = kwargs.get("litellm_params", {}) or {}
        meta = litellm_params.get("metadata", {}) or {}
        trace_name = meta.get("trace_name") or f"gateway-{kwargs.get('model', 'unknown')}"
        tags = meta.get("tags", ["sovereign-gateway"])
        user_id = kwargs.get("user") or meta.get("user_api_key_alias") or "gateway-client"

        usage = getattr(response_obj, "usage", None)
        sanitized_input = redact_value(kwargs.get("messages", []))
        sanitized_output = redact_text(_extract_output_text(response_obj))
        start_iso = _to_iso(start_time)
        end_iso = _to_iso(end_time)

        return [
            {
                "id": str(uuid.uuid4()),
                "type": "trace-create",
                "timestamp": end_iso,
                "body": {
                    "id": trace_id,
                    "name": trace_name,
                    "userId": str(user_id),
                    "tags": tags,
                    "input": sanitized_input,
                    "output": sanitized_output,
                    "metadata": {
                        "model": kwargs.get("model"),
                        "cache_hit": bool(kwargs.get("cache_hit", False)),
                    },
                },
            },
            {
                "id": str(uuid.uuid4()),
                "type": "generation-create",
                "timestamp": end_iso,
                "body": {
                    "id": gen_id,
                    "traceId": trace_id,
                    "name": "llm-completion",
                    "model": kwargs.get("model", "unknown"),
                    "startTime": start_iso,
                    "endTime": end_iso,
                    "input": sanitized_input,
                    "output": sanitized_output,
                    "usage": {
                        "promptTokens": getattr(usage, "prompt_tokens", 0) if usage else 0,
                        "completionTokens": getattr(usage, "completion_tokens", 0) if usage else 0,
                        "totalTokens": getattr(usage, "total_tokens", 0) if usage else 0,
                    },
                },
            },
        ]

    def build_failure_batch(self, kwargs: Dict[str, Any], start_time: Any, end_time: Any) -> List[Dict[str, Any]]:
        trace_id = str(uuid.uuid4())
        litellm_params = kwargs.get("litellm_params", {}) or {}
        meta = litellm_params.get("metadata", {}) or {}
        user_id = kwargs.get("user") or meta.get("user_api_key_alias") or "gateway-client"
        tags = list(kwargs.get("tags") or ["sovereign-gateway", "failure-or-guardrail"])
        model = kwargs.get("model", "gateway")
        sanitized_input = redact_value(kwargs.get("messages", []))
        sanitized_exc = redact_text(str(kwargs.get("exception", "")))

        return [
            {
                "id": str(uuid.uuid4()),
                "type": "trace-create",
                "timestamp": _to_iso(end_time or start_time),
                "body": {
                    "id": trace_id,
                    "name": f"blocked-or-failed-{model}",
                    "userId": str(user_id),
                    "tags": tags,
                    "input": sanitized_input,
                    "output": sanitized_exc,
                    "metadata": {
                        "status": kwargs.get("audit_status", "blocked_or_error"),
                        "model": model,
                    },
                },
            }
        ]

    def enqueue_failure_event(self, kwargs: Dict[str, Any], start_time: Any = None, end_time: Any = None) -> bool:
        try:
            batch = self.build_failure_batch(kwargs, start_time, end_time)
            return self.enqueue_batch(batch)
        except Exception as exc:
            print(f"[LangfuseV2DirectLogger] failure enqueue error: {exc}")
            return False

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        try:
            batch = self.build_success_batch(kwargs, response_obj, start_time, end_time)
            self.enqueue_batch(batch)
        except Exception as exc:
            print(f"[LangfuseV2DirectLogger] success log error: {exc}")

    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
        self.enqueue_failure_event(kwargs, start_time, end_time)


langfuse_v2_logger = LangfuseV2DirectLogger()
