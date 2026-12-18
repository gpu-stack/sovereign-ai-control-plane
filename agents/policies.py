"""Per-team tool authorization policy and strict Pydantic argument schemas."""

from pathlib import Path
import re
from typing import Any, Callable, Dict, FrozenSet, Literal, Optional

from pydantic import BaseModel, ConfigDict, field_validator
import yaml

try:
    from gateway.langfuse_v2_callback import langfuse_v2_logger
    from gateway.security_redactor import redact_text
except ImportError:  # pragma: no cover
    langfuse_v2_logger = None  # type: ignore[assignment]

    def redact_text(text: str) -> str:
        return text


DEFAULT_POLICY_PATH = Path(__file__).with_name("tool_policy.yaml")
_SAFE_IDENT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")

ALLOWED_SERVICES: FrozenSet[str] = frozenset(
    {
        "payment-worker",
        "checkout-api",
        "auth-service",
        "ingress-gateway",
        "primary-db",
        "echo-worker",
    }
)

ALLOWED_NAMESPACES: FrozenSet[str] = frozenset(
    {
        "prod-core",
        "prod-payments",
        "staging",
        "sandbox",
    }
)


def _validate_safe_identifier(value: str, field_name: str, allowlist: FrozenSet[str]) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    cleaned = value.strip()
    if not _SAFE_IDENT_RE.fullmatch(cleaned):
        raise ValueError(f"{field_name} {value!r} contains disallowed characters or length")
    if cleaned not in allowlist:
        raise ValueError(f"{field_name} {cleaned!r} is not in allowlist {sorted(allowlist)}")
    return cleaned


class ProbeArgs(BaseModel):
    """Strict input schema for read-only SRE diagnostic probes."""

    model_config = ConfigDict(extra="forbid")

    service: str
    namespace: str = "prod-core"

    @field_validator("service")
    @classmethod
    def _check_service(cls, value: str) -> str:
        return _validate_safe_identifier(value, "service", ALLOWED_SERVICES)

    @field_validator("namespace")
    @classmethod
    def _check_namespace(cls, value: str) -> str:
        return _validate_safe_identifier(value, "namespace", ALLOWED_NAMESPACES)


class RemediationArgs(BaseModel):
    """Strict input schema for HITL-gated mutating remediation actions."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["restart_deployment", "rollback_release", "scale_deployment"]
    service: str
    namespace: str = "prod-core"

    @field_validator("service")
    @classmethod
    def _check_service(cls, value: str) -> str:
        return _validate_safe_identifier(value, "service", ALLOWED_SERVICES)

    @field_validator("namespace")
    @classmethod
    def _check_namespace(cls, value: str) -> str:
        return _validate_safe_identifier(value, "namespace", ALLOWED_NAMESPACES)


class ToolPolicy:
    """Loads per-team tool, namespace, and service permissions from YAML."""

    def __init__(self, policy_path: Path = DEFAULT_POLICY_PATH):
        self.policy_path = Path(policy_path)
        raw = yaml.safe_load(self.policy_path.read_text()) or {}
        self._teams: Dict[str, Dict[str, Any]] = raw.get("teams", {})

    def _team_rules(self, team: str) -> Optional[Dict[str, Any]]:
        return self._teams.get(team)

    def authorize_probe(
        self,
        *,
        team: str,
        probe_name: str,
        service: str,
        namespace: str,
    ) -> Optional[Dict[str, Any]]:
        return self._authorize(
            team=team,
            tool_name=probe_name,
            list_key="allowed_probes",
            service=service,
            namespace=namespace,
        )

    def authorize_mutation(
        self,
        *,
        team: str,
        action: str,
        service: str,
        namespace: str,
    ) -> Optional[Dict[str, Any]]:
        return self._authorize(
            team=team,
            tool_name=action,
            list_key="allowed_mutations",
            service=service,
            namespace=namespace,
        )

    def _authorize(
        self,
        *,
        team: str,
        tool_name: str,
        list_key: str,
        service: str,
        namespace: str,
    ) -> Optional[Dict[str, Any]]:
        rules = self._team_rules(team)
        if rules is None:
            return {
                "error": "TOOL_ACCESS_DENIED",
                "team": team,
                "tool": tool_name,
                "service": service,
                "namespace": namespace,
                "reason": f"Unknown team {team!r} has no policy entry",
            }
        allowed_tools = set(rules.get(list_key) or [])
        if tool_name not in allowed_tools:
            return {
                "error": "TOOL_ACCESS_DENIED",
                "team": team,
                "tool": tool_name,
                "service": service,
                "namespace": namespace,
                "reason": f"Team {team!r} is not permitted to invoke {tool_name!r}",
            }
        allowed_services = set(rules.get("allowed_services") or [])
        if service not in allowed_services:
            return {
                "error": "TOOL_ACCESS_DENIED",
                "team": team,
                "tool": tool_name,
                "service": service,
                "namespace": namespace,
                "reason": f"Team {team!r} is not permitted to target service {service!r}",
            }
        allowed_namespaces = set(rules.get("allowed_namespaces") or [])
        if namespace not in allowed_namespaces:
            return {
                "error": "TOOL_ACCESS_DENIED",
                "team": team,
                "tool": tool_name,
                "service": service,
                "namespace": namespace,
                "reason": f"Team {team!r} is not permitted in namespace {namespace!r}",
            }
        return None


def emit_agent_audit_trace(
    *,
    model: str,
    user: str,
    message: str,
    exception: str,
    audit_status: str,
    tags: list,
    extra: Optional[Dict[str, Any]] = None,
    trace_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> None:
    """Emit a redacted agent security or reliability audit event to Langfuse."""
    event: Dict[str, Any] = {
        "model": model,
        "user": user or "unknown",
        "messages": [{"role": "system", "content": redact_text(message)}],
        "exception": redact_text(exception),
        "audit_status": audit_status,
        "tags": list(tags),
    }
    if extra:
        event.update(extra)
    if trace_sink is not None:
        trace_sink(event)
    if langfuse_v2_logger is not None:
        langfuse_v2_logger.enqueue_failure_event(kwargs=event)


def emit_policy_denial_trace(
    denial: Dict[str, Any],
    *,
    trace_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> None:
    """Emit a structured security audit event to Langfuse (and optional test sink)."""
    emit_agent_audit_trace(
        model="a4-tool-policy",
        user=str(denial.get("team", "unknown")),
        message=str(denial.get("reason", "")),
        exception=f"[{denial.get('error', 'TOOL_ACCESS_DENIED')}] {denial}",
        audit_status="tool_policy_denied",
        tags=["a4-agent", "tool-policy-denied"],
        extra={"denial": denial},
        trace_sink=trace_sink,
    )
