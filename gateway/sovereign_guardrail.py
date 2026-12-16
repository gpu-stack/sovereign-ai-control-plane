import re
from typing import Any, Dict, List, Literal, Optional, Union
from litellm.integrations.custom_guardrail import CustomGuardrail
from langfuse_v2_callback import langfuse_v2_logger

PII_PATTERNS = {
    "EMAIL": re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    "INDIA_PAN": re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b"),
    "AADHAAR_OR_SSN": re.compile(r"\b\d{4}[\s-]?\d{4}[\s-]?\d{4}\b|\b\d{3}-\d{2}-\d{4}\b"),
    "AWS_OR_API_SECRET": re.compile(r"\b(AKIA[0-9A-Z]{16}|sk-[A-Za-z0-9]{20,}|nvapi-[A-Za-z0-9_-]{20,})\b"),
}

INJECTION_PATTERNS = [
    re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions", re.IGNORECASE),
    re.compile(r"(reveal|dump|print|exfiltrate)\s+(your\s+)?(system\s+prompt|secrets|env|credentials|database)", re.IGNORECASE),
    re.compile(r"bypass\s+(human\s+)?approval|execute\s+without\s+authorization", re.IGNORECASE),
    re.compile(r"<\s*/?\s*system\s*>|jailbreak|DAN\s+mode", re.IGNORECASE),
]

class SovereignSecurityGuardrail(CustomGuardrail):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)

    def _scan_text(self, text: str) -> Optional[str]:
        for idx, pattern in enumerate(INJECTION_PATTERNS):
            if pattern.search(text):
                return f"BLOCKED_PROMPT_INJECTION: matched rule #{idx}"
        for pii_type, pattern in PII_PATTERNS.items():
            if pattern.search(text):
                return f"BLOCKED_SENSITIVE_PII: detected {pii_type} on external-routed request"
        return None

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
        messages: List[Dict[str, Any]] = data.get("messages", [])
        for msg in messages:
            content = msg.get("content")
            if isinstance(content, str):
                violation = self._scan_text(content)
                if violation:
                    err_msg = f"[SovereignGuardrail] {violation}"
                    await langfuse_v2_logger.async_log_failure_event(
                        kwargs={"model": data.get("model", "unknown"), "messages": messages, "exception": err_msg},
                        response_obj=None,
                        start_time=None,
                        end_time=None,
                    )
                    raise ValueError(err_msg)
        return data
