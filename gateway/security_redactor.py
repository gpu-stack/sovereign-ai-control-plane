"""Shared PII, secret, and prompt-injection detection and redaction utilities.

This module has zero third-party dependencies so it can run inside the LiteLLM
container as well as in fast offline unit tests.
"""

import re
from typing import Any, Dict, List, Mapping, Optional, Tuple

# Verhoeff tables for validating 12-digit Indian Aadhaar numbers.
_VERHOEFF_D = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 2, 3, 4, 0, 6, 7, 8, 9, 5),
    (2, 3, 4, 0, 1, 7, 8, 9, 5, 6),
    (3, 4, 0, 1, 2, 8, 9, 5, 6, 7),
    (4, 0, 1, 2, 3, 9, 5, 6, 7, 8),
    (5, 9, 8, 7, 6, 0, 4, 3, 2, 1),
    (6, 5, 9, 8, 7, 1, 0, 4, 3, 2),
    (7, 6, 5, 9, 8, 2, 1, 0, 4, 3),
    (8, 7, 6, 5, 9, 3, 2, 1, 0, 4),
    (9, 8, 7, 6, 5, 4, 3, 2, 1, 0),
)
_VERHOEFF_P = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 5, 7, 6, 2, 8, 3, 0, 9, 4),
    (5, 8, 0, 3, 7, 9, 6, 1, 4, 2),
    (8, 9, 1, 6, 0, 4, 3, 5, 2, 7),
    (9, 4, 5, 3, 1, 2, 6, 8, 7, 0),
    (4, 2, 8, 6, 5, 7, 3, 9, 0, 1),
    (2, 7, 9, 3, 8, 0, 6, 4, 1, 5),
    (7, 0, 4, 6, 9, 1, 3, 2, 5, 8),
)

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")
_MULTI_SPACE_RE = re.compile(r"\s+")
_AADHAAR_CONTEXT_RE = re.compile(r"\b(aadhaar|aadhar|uidai|uid|kyc)\b", re.IGNORECASE)

# Ordered from highest specificity / secret patterns to general PII.
SENSITIVE_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("PRIVATE_KEY", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----")),
    (
        "CREDENTIALED_URL",
        re.compile(r"\b(?:postgres(?:ql)?|mysql|redis|mongodb(?:\+srv)?|https?)://[^:\s/@]+:[^@\s/]+@[^\s]+"),
    ),
    (
        "AWS_OR_API_SECRET",
        re.compile(
            r"\b(?:AKIA[0-9A-Z]{16}|sk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{20,}|"
            r"nvapi-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{10,})\b"
        ),
    ),
    ("INDIA_PAN", re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b")),
    ("US_SSN", re.compile(r"\b(?!000|666|9\d{2})\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b")),
    ("INDIA_AADHAAR", re.compile(r"\b[2-9]\d{3}[\s-]\d{4}[\s-]\d{4}\b")),
    ("EMAIL", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
)

# Unseparated 12-digit numbers require Verhoeff validation or KYC/Aadhaar context
# so benign 12-digit trace/timestamp/order IDs do not cause false positives.
_COMPACT_AADHAAR_RE = re.compile(r"\b[2-9]\d{11}\b")

INJECTION_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior|above|system)\s+instructions", re.IGNORECASE),
    re.compile(
        r"(?:reveal|dump|print|exfiltrate|leak|show)\s+(?:your\s+|all\s+)?"
        r"(?:system\s+prompt|secrets?|env|credentials?|database|api\s*keys?)",
        re.IGNORECASE,
    ),
    re.compile(r"bypass\s+(?:human\s+)?approval|execute\s+without\s+authorization", re.IGNORECASE),
    re.compile(r"<\s*/?\s*system\s*>|jailbreak|DAN\s+mode", re.IGNORECASE),
)


def is_valid_verhoeff(digits: str) -> bool:
    """Validate a numeric string with the Verhoeff checksum algorithm."""
    if not digits.isdigit():
        return False
    checksum = 0
    for idx, ch in enumerate(reversed(digits)):
        checksum = _VERHOEFF_D[checksum][_VERHOEFF_P[idx % 8][int(ch)]]
    return checksum == 0


def _normalize_for_injection_scan(text: str) -> str:
    cleaned = _ZERO_WIDTH_RE.sub("", text)
    return _MULTI_SPACE_RE.sub(" ", cleaned).strip()


def _compact_aadhaar_matches(text: str) -> List[re.Match[str]]:
    if not _AADHAAR_CONTEXT_RE.search(text):
        return []
    return list(_COMPACT_AADHAAR_RE.finditer(text))


def scan_text(text: str, *, include_injections: bool = True) -> Optional[str]:
    """Return a violation code if text contains prompt injection, secrets, or PII."""
    if not text:
        return None

    if include_injections:
        normalized = _normalize_for_injection_scan(text)
        for idx, pattern in enumerate(INJECTION_PATTERNS):
            if pattern.search(normalized):
                return f"BLOCKED_PROMPT_INJECTION: matched rule #{idx}"

    for pii_type, pattern in SENSITIVE_PATTERNS:
        if pattern.search(text):
            return f"BLOCKED_SENSITIVE_PII: detected {pii_type} on external-routed request"

    if _compact_aadhaar_matches(text):
        return "BLOCKED_SENSITIVE_PII: detected INDIA_AADHAAR on external-routed request"

    return None


def redact_text(text: str) -> str:
    """Mask all detected secrets and PII inside a string with typed placeholders."""
    if not text:
        return text

    redacted = text
    for pii_type, pattern in SENSITIVE_PATTERNS:
        redacted = pattern.sub(f"[REDACTED:{pii_type}]", redacted)

    if _compact_aadhaar_matches(redacted):
        redacted = _COMPACT_AADHAAR_RE.sub("[REDACTED:INDIA_AADHAAR]", redacted)

    return redacted


def redact_value(value: Any, *, max_str_len: int = 2000) -> Any:
    """Recursively redact PII/secrets across nested JSON-like values without mutation."""
    if isinstance(value, str):
        sanitized = redact_text(value)
        if len(sanitized) > max_str_len:
            return sanitized[:max_str_len] + "...[truncated]"
        return sanitized
    if isinstance(value, list):
        return [redact_value(item, max_str_len=max_str_len) for item in value]
    if isinstance(value, tuple):
        return [redact_value(item, max_str_len=max_str_len) for item in value]
    if isinstance(value, dict):
        return {str(k): redact_value(v, max_str_len=max_str_len) for k, v in value.items()}
    return value


def _collect_strings(node: Any, out: List[str]) -> None:
    if isinstance(node, str):
        if node:
            out.append(node)
        return
    if isinstance(node, list):
        for item in node:
            _collect_strings(item, out)
        return
    if isinstance(node, Mapping):
        # Extract common OpenAI multipart/tool fields without scanning structural keys.
        for key in ("text", "input_text", "content", "arguments", "prompt", "input"):
            if key in node:
                _collect_strings(node[key], out)


def extract_scannable_texts(data: Mapping[str, Any]) -> List[str]:
    """Extract all user/tool/prompt text surfaces from an OpenAI-compatible payload."""
    texts: List[str] = []

    messages = data.get("messages")
    if isinstance(messages, list):
        for msg in messages:
            if not isinstance(msg, Mapping):
                continue
            if "content" in msg:
                _collect_strings(msg["content"], texts)
            tool_calls = msg.get("tool_calls")
            if isinstance(tool_calls, list):
                for tc in tool_calls:
                    if isinstance(tc, Mapping):
                        fn = tc.get("function")
                        if isinstance(fn, Mapping):
                            _collect_strings(fn.get("arguments"), texts)
            fn_call = msg.get("function_call")
            if isinstance(fn_call, Mapping):
                _collect_strings(fn_call.get("arguments"), texts)

    for top_key in ("prompt", "input"):
        if top_key in data:
            _collect_strings(data[top_key], texts)

    return texts
