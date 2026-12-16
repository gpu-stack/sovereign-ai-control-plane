"""Pre-call and post-call sovereign security guardrail for LiteLLM Proxy."""

import hashlib
from typing import Any, Dict, List, Literal, Mapping, Optional, Union

try:
    from litellm.integrations.custom_guardrail import CustomGuardrail
except ImportError:  # pragma: no cover - allows standalone unit tests outside container
    class CustomGuardrail:  # type: ignore[no-redef]
        def __init__(self, **kwargs):
            pass

try:
    from gateway.langfuse_v2_callback import langfuse_v2_logger
    from gateway.security_redactor import (
        extract_scannable_texts,
        redact_text,
        redact_value,
        scan_text,
    )
except ImportError:
    from langfuse_v2_callback import langfuse_v2_logger
    from security_redactor import (
        extract_scannable_texts,
        redact_text,
        redact_value,
        scan_text,
    )


def _attr_or_key(obj: Any, name: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, Mapping):
        return obj.get(name)
    return getattr(obj, name, None)


def resolve_tenant_id(user_api_key_dict: Any) -> Optional[str]:
    """Derive a non-spoofable tenant identifier from LiteLLM's authenticated key object."""
    if user_api_key_dict is None:
        return None

    for field in ("key_alias", "team_alias", "team_id", "user_id", "end_user_id"):
        value = _attr_or_key(user_api_key_dict, field)
        if isinstance(value, str) and value.strip():
            return value.strip()

    raw_token = _attr_or_key(user_api_key_dict, "token") or _attr_or_key(user_api_key_dict, "api_key")
    if isinstance(raw_token, str) and raw_token:
        digest = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()[:12]
        return f"key-{digest}"

    return None


class SovereignSecurityGuardrail(CustomGuardrail):
    """Enforces tenant cache isolation, pre-call PII/injection blocking, and post-call output redaction."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)

    async def async_pre_call_hook(
        self,
        user_api_key_dict: Any,
        cache: Any,
        data: dict,
        call_type: Literal[
            "completion",
            "text_completion",
            "embeddings",
            "image_generation",
            "moderation",
            "audio_transcription",
        ],
    ) -> Optional[Union[Exception, str, dict]]:
        tenant_id = resolve_tenant_id(user_api_key_dict)
        if tenant_id:
            # Always bind `user` to the authenticated key/team so clients cannot spoof
            # another tenant's Redis cache bucket or telemetry attribution.
            data["user"] = tenant_id

        for text in extract_scannable_texts(data):
            violation = scan_text(text, include_injections=True)
            if violation:
                err_msg = f"[SovereignGuardrail] {violation}"
                messages: List[Dict[str, Any]] = data.get("messages", [])
                langfuse_v2_logger.enqueue_failure_event(
                    kwargs={
                        "model": data.get("model", "unknown"),
                        "user": tenant_id or "gateway-client",
                        "messages": redact_value(messages),
                        "exception": err_msg,
                        "audit_status": "guardrail_blocked",
                        "tags": ["sovereign-gateway", "guardrail-blocked"],
                    }
                )
                raise ValueError(err_msg)

        return data

    async def async_post_call_success_hook(
        self,
        data: Dict[str, Any],
        user_api_key_dict: Any,
        response: Any,
    ) -> Any:
        choices = getattr(response, "choices", None)
        if not choices:
            return response

        tenant_id = resolve_tenant_id(user_api_key_dict) or data.get("user") or "gateway-client"
        redacted_findings: List[str] = []

        for choice in choices:
            message = getattr(choice, "message", None)
            if message is not None:
                content = getattr(message, "content", None)
                if isinstance(content, str):
                    finding = scan_text(content, include_injections=False)
                    if finding:
                        redacted_findings.append(finding)
                        message.content = redact_text(content)

                tool_calls = getattr(message, "tool_calls", None)
                if isinstance(tool_calls, list):
                    for tc in tool_calls:
                        fn = getattr(tc, "function", None)
                        args = getattr(fn, "arguments", None) if fn is not None else None
                        if isinstance(args, str):
                            finding = scan_text(args, include_injections=False)
                            if finding:
                                redacted_findings.append(finding)
                                fn.arguments = redact_text(args)

            text = getattr(choice, "text", None)
            if isinstance(text, str):
                finding = scan_text(text, include_injections=False)
                if finding:
                    redacted_findings.append(finding)
                    choice.text = redact_text(text)

        if redacted_findings:
            langfuse_v2_logger.enqueue_failure_event(
                kwargs={
                    "model": data.get("model", "unknown"),
                    "user": tenant_id,
                    "messages": redact_value(data.get("messages", [])),
                    "exception": f"[SovereignGuardrail] POST_CALL_REDACTED: {', '.join(redacted_findings)}",
                    "audit_status": "post_call_redacted",
                    "tags": ["sovereign-gateway", "post-call-redaction"],
                }
            )

        return response
