import os
import uuid
from datetime import datetime, timezone
import httpx
from litellm.integrations.custom_logger import CustomLogger

class LangfuseV2DirectLogger(CustomLogger):
    def __init__(self):
        self.host = os.getenv("LANGFUSE_HOST", "http://langfuse:3000").rstrip("/")
        self.public_key = os.getenv("LANGFUSE_PUBLIC_KEY", "")
        self.secret_key = os.getenv("LANGFUSE_SECRET_KEY", "")

    def _now_iso(self) -> str:
        return datetime.now(timezone.utc).isoformat()

    async def _send_batch(self, batch: list):
        if not self.public_key or not self.secret_key:
            return
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.post(
                f"{self.host}/api/public/ingestion",
                auth=(self.public_key, self.secret_key),
                json={"batch": batch},
            )

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        try:
            trace_id = str(uuid.uuid4())
            gen_id = str(uuid.uuid4())
            litellm_params = kwargs.get("litellm_params", {})
            meta = litellm_params.get("metadata", {}) or {}
            trace_name = meta.get("trace_name") or f"gateway-{kwargs.get('model', 'unknown')}"
            tags = meta.get("tags", ["sovereign-gateway"])
            user_id = kwargs.get("user") or meta.get("user_api_key_alias") or "gateway-client"

            usage = getattr(response_obj, "usage", None)
            output_text = ""
            if getattr(response_obj, "choices", None):
                output_text = response_obj.choices[0].message.content or ""

            batch = [
                {
                    "id": str(uuid.uuid4()),
                    "type": "trace-create",
                    "timestamp": self._now_iso(),
                    "body": {
                        "id": trace_id,
                        "name": trace_name,
                        "userId": str(user_id),
                        "tags": tags,
                        "input": kwargs.get("messages", []),
                        "output": output_text,
                        "metadata": {"model": kwargs.get("model"), "cache_hit": kwargs.get("cache_hit", False)},
                    },
                },
                {
                    "id": str(uuid.uuid4()),
                    "type": "generation-create",
                    "timestamp": self._now_iso(),
                    "body": {
                        "id": gen_id,
                        "traceId": trace_id,
                        "name": "llm-completion",
                        "model": kwargs.get("model", "unknown"),
                        "input": kwargs.get("messages", []),
                        "output": output_text,
                        "usage": {
                            "promptTokens": getattr(usage, "prompt_tokens", 0) if usage else 0,
                            "completionTokens": getattr(usage, "completion_tokens", 0) if usage else 0,
                            "totalTokens": getattr(usage, "total_tokens", 0) if usage else 0,
                        },
                    },
                },
            ]
            await self._send_batch(batch)
        except Exception as e:
            print(f"[LangfuseV2DirectLogger] success log error: {e}")

    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
        try:
            trace_id = str(uuid.uuid4())
            exc = kwargs.get("exception", "")
            batch = [
                {
                    "id": str(uuid.uuid4()),
                    "type": "trace-create",
                    "timestamp": self._now_iso(),
                    "body": {
                        "id": trace_id,
                        "name": f"blocked-or-failed-{kwargs.get('model', 'gateway')}",
                        "tags": ["sovereign-gateway", "failure-or-guardrail"],
                        "input": kwargs.get("messages", []),
                        "output": str(exc),
                        "metadata": {"status": "blocked_or_error"},
                    },
                }
            ]
            await self._send_batch(batch)
        except Exception as e:
            print(f"[LangfuseV2DirectLogger] failure log error: {e}")

langfuse_v2_logger = LangfuseV2DirectLogger()
