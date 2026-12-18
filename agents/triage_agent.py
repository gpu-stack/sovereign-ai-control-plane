"""Bounded LangGraph Incident-Triage Agent routed 100% through LiteLLM Gateway."""

import json
import os
import random
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Mapping, Optional, TypedDict
from urllib.parse import urlparse

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from openai import APIConnectionError, APITimeoutError, InternalServerError, OpenAI, RateLimitError
from pydantic import ValidationError

from agents.policies import (
    ProbeArgs,
    RemediationArgs,
    ToolPolicy,
    emit_agent_audit_trace,
    emit_policy_denial_trace,
)
from agents.redis_store import (
    ApprovalTokenStore,
    IdempotencyStore,
    PlainRedisSaver,
    TTLMemoryRedis,
    build_redis_client,
)

DEFAULT_GATEWAY_URL = os.getenv("LITELLM_GATEWAY_URL", "http://localhost:4000/v1")
DEFAULT_GATEWAY_TIMEOUT = 30.0
KEYS_FILE = Path("gateway/.issued_keys.json")
TRIAGE_MODEL = "triage-small"
RCA_MODEL = "worker-large"
DEFAULT_MAX_STEPS = 5
DEFAULT_NAMESPACE = "prod-core"

LANGFUSE_TRACE_METADATA: Dict[str, Any] = {
    "trace_name": "a4-triage-agent",
    "tags": ["a4-agent", "langgraph"],
}

MUTATING_ACTIONS = frozenset({"restart_deployment", "rollback_release", "scale_deployment"})


class AgentState(TypedDict, total=False):
    incident_alert: str
    alert_name: str
    alert_source: str
    fingerprint: str
    idempotency_key: str
    duplicate_suppressed: bool
    team: str
    service: str
    namespace: str
    needs_human_escalation: bool
    severity: str
    planned_probes: List[str]
    needs_more_probes: bool
    probe_results: Dict[str, Any]
    policy_denials: List[Dict[str, Any]]
    rca_summary: str
    proposed_action: str
    approved: Optional[bool]
    approval_token: str
    approval_verified: bool
    approval_conflict: bool
    remediation_executed: bool
    remediation_status: str
    final_summary: str
    step_count: int
    max_steps: int
    loop_capped: bool
    models_called: List[str]


def check_pod_health(service: str, namespace: str = DEFAULT_NAMESPACE) -> Dict[str, Any]:
    """Read-only diagnostic probe returning pod restarts, OOMKilled status, and node placement."""
    args = ProbeArgs(service=service, namespace=namespace)
    return {
        "tool": "check_pod_health",
        "service": args.service,
        "namespace": args.namespace,
        "pods": [
            {
                "name": f"{args.service}-7d9f8c-x4k2p",
                "status": "CrashLoopBackOff",
                "restarts": 6,
                "last_termination_reason": "OOMKilled",
                "exit_code": 137,
                "node": "k8s-worker-07",
                "memory_usage": "2048Mi / 2048Mi",
            },
            {
                "name": f"{args.service}-7d9f8c-m9n1q",
                "status": "Running",
                "restarts": 2,
                "last_termination_reason": "OOMKilled",
                "exit_code": 137,
                "node": "k8s-worker-12",
                "memory_usage": "1960Mi / 2048Mi",
            },
        ],
    }


def fetch_service_logs(service: str, namespace: str = DEFAULT_NAMESPACE) -> Dict[str, Any]:
    """Read-only diagnostic probe returning recent error and timeout log snippets."""
    args = ProbeArgs(service=service, namespace=namespace)
    return {
        "tool": "fetch_service_logs",
        "service": args.service,
        "namespace": args.namespace,
        "window": "last_10m",
        "entries": [
            f"ERROR {args.service}: PgBouncer pool exhausted (waiting_clients=48, active=50)",
            f"ERROR {args.service}: Redis cache GET timed out after 1500ms on redis-prod-01",
            f"FATAL {args.service}: OutOfMemoryError allocating response buffer during retry storm",
        ],
    }


def query_prometheus_metrics(service: str, namespace: str = DEFAULT_NAMESPACE) -> Dict[str, Any]:
    """Read-only diagnostic probe returning P95 latency, error rate, and saturation metrics."""
    args = ProbeArgs(service=service, namespace=namespace)
    return {
        "tool": "query_prometheus_metrics",
        "service": args.service,
        "namespace": args.namespace,
        "window": "5m",
        "p95_latency_ms": 2450.0,
        "error_rate_pct": 18.4,
        "http_5xx_rps": 42.7,
        "db_pool_saturation_pct": 98.5,
        "redis_saturation_pct": 89.2,
    }


READ_ONLY_TOOLS = {
    "check_pod_health": check_pod_health,
    "fetch_service_logs": fetch_service_logs,
    "query_prometheus_metrics": query_prometheus_metrics,
}


def validate_gateway_url(base_url: str) -> str:
    """Reject any non-local provider URL so 100% of calls traverse LiteLLM Gateway."""
    parsed = urlparse(base_url)
    if parsed.hostname not in {"localhost", "127.0.0.1"} or parsed.port != 4000:
        raise ValueError(
            f"Direct provider calls are forbidden; expected local LiteLLM gateway on port 4000, got {base_url!r}"
        )
    return base_url


def load_team_key(team: str, keys_path: Path = KEYS_FILE) -> str:
    if not keys_path.exists():
        raise FileNotFoundError(f"Virtual keys file missing at {keys_path}; run gateway/setup_governance.py")
    keys = json.loads(keys_path.read_text())
    token = keys.get(team)
    if not token:
        raise KeyError(f"{team} virtual key not found in {keys_path}")
    return token


def load_team_sre_key(keys_path: Path = KEYS_FILE) -> str:
    return load_team_key("team-sre-prod", keys_path=keys_path)


def build_gateway_client(
    team: str,
    base_url: str = DEFAULT_GATEWAY_URL,
    api_key: Optional[str] = None,
    keys_path: Path = KEYS_FILE,
    timeout: float = DEFAULT_GATEWAY_TIMEOUT,
) -> OpenAI:
    if not isinstance(team, str) or not team.strip():
        raise ValueError("team must be a non-empty string")
    validated_url = validate_gateway_url(base_url)
    token = api_key or load_team_key(team=team, keys_path=keys_path)
    # Disable hidden SDK retries so gateway 429/5xx are governed by our explicit backoff+jitter loop.
    return OpenAI(base_url=validated_url, api_key=token, max_retries=0, timeout=timeout)


def resolve_team_for_client(
    client: Any,
    *,
    keys_path: Path = KEYS_FILE,
    key_team_map: Optional[Mapping[str, str]] = None,
) -> str:
    """Resolve the authorized team strictly from the client's virtual key; empty means deny."""
    api_key = getattr(client, "api_key", None)
    if not isinstance(api_key, str) or not api_key:
        return ""
    if key_team_map is not None:
        return str(key_team_map.get(api_key, ""))
    if keys_path.exists():
        keys = json.loads(keys_path.read_text())
        reverse = {str(token): str(alias) for alias, token in keys.items()}
        return reverse.get(api_key, "")
    return ""


def _is_transient_gateway_error(exc: Exception) -> bool:
    msg = str(exc)
    if "SovereignGuardrail" in msg:
        return False
    status_code = getattr(exc, "status_code", None)
    if status_code in {400, 401, 403, 422}:
        return False
    if status_code in {429, 500, 502, 503, 504}:
        return True
    return isinstance(exc, (APIConnectionError, APITimeoutError, RateLimitError, InternalServerError))


def call_with_backoff_jitter(
    fn: Callable[[], Any],
    *,
    max_attempts: int = 3,
    base_delay: float = 0.25,
    max_delay: float = 4.0,
    rng: Optional[random.Random] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Any:
    """Invoke `fn` with bounded exponential backoff and equal jitter on transient errors."""
    prng = rng or random.Random()
    for attempt in range(max_attempts):
        try:
            return fn()
        except Exception as exc:
            is_last = attempt >= (max_attempts - 1)
            if is_last or not _is_transient_gateway_error(exc):
                raise
            cap = min(max_delay, base_delay * (2**attempt))
            delay = (cap * 0.5) + prng.uniform(0.0, cap * 0.5)
            sleep_fn(delay)


def _extract_json_object(raw_text: str) -> Dict[str, Any]:
    text = raw_text.strip()
    fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fence_match:
        text = fence_match.group(1)
    else:
        brace_match = re.search(r"\{.*\}", text, re.DOTALL)
        if brace_match:
            text = brace_match.group(0)
    return json.loads(text)


def _infer_service_name(alert: str) -> Optional[str]:
    match = re.search(r"\b([a-z0-9-]+-(?:worker|api|service|gateway|db))\b", alert, re.IGNORECASE)
    return match.group(1).lower() if match else None


def build_triage_graph(
    client: Optional[Any] = None,
    *,
    team: Optional[str] = None,
    keys_path: Path = KEYS_FILE,
    key_team_map: Optional[Mapping[str, str]] = None,
    checkpointer: Optional[Any] = None,
    redis_client: Optional[Any] = None,
    use_in_memory_redis: bool = False,
    checkpoint_ttl_seconds: int = 3600,
    idempotency_store: Optional[IdempotencyStore] = None,
    idempotency_ttl_seconds: int = 600,
    policy: Optional[ToolPolicy] = None,
    max_steps: int = DEFAULT_MAX_STEPS,
    max_retries: int = 3,
    base_retry_delay: float = 0.25,
    max_retry_delay: float = 4.0,
    rng: Optional[random.Random] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    trace_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
):
    """Build and compile the hardened, bounded LangGraph incident-triage state machine."""
    if client is not None:
        llm = client
    else:
        if not team:
            raise ValueError("Either client or team must be provided to build_triage_graph")
        llm = build_gateway_client(team=team, keys_path=keys_path)
    bound_team = resolve_team_for_client(llm, keys_path=keys_path, key_team_map=key_team_map)
    if redis_client is not None:
        shared_redis = redis_client
    elif use_in_memory_redis:
        shared_redis = TTLMemoryRedis()
    else:
        shared_redis = build_redis_client()
    saver = checkpointer if checkpointer is not None else PlainRedisSaver(
        shared_redis, ttl_seconds=checkpoint_ttl_seconds
    )
    idemp = idempotency_store or IdempotencyStore(
        shared_redis,
        default_ttl_seconds=idempotency_ttl_seconds,
    )
    approval_store = ApprovalTokenStore(shared_redis, default_ttl_seconds=checkpoint_ttl_seconds)
    tool_policy = policy or ToolPolicy()
    retry_rng = rng or random.Random()

    def _llm_create(kwargs: Dict[str, Any]) -> Any:
        return call_with_backoff_jitter(
            lambda: llm.chat.completions.create(**kwargs),
            max_attempts=max_retries,
            base_delay=base_retry_delay,
            max_delay=max_retry_delay,
            rng=retry_rng,
            sleep_fn=sleep_fn,
        )

    def _record_denial(denials: List[Dict[str, Any]], denial: Dict[str, Any]) -> None:
        denials.append(denial)
        emit_policy_denial_trace(denial, trace_sink=trace_sink)

    def classify_and_plan(state: AgentState) -> Dict[str, Any]:
        step = state.get("step_count", 0) + 1
        alert = state["incident_alert"]
        team = bound_team
        namespace = state.get("namespace", DEFAULT_NAMESPACE)
        prior_probes = state.get("probe_results") or {}
        models_called = list(state.get("models_called") or [])
        models_called.append(TRIAGE_MODEL)

        system_prompt = (
            "You are an SRE incident classifier. Output STRICT JSON only with keys: "
            "severity (one of P1, P2, P3, P4), service (short kebab-case service name), "
            "planned_probes (non-empty subset of [\"check_pod_health\", \"fetch_service_logs\", \"query_prometheus_metrics\"]), "
            "and needs_more_probes (boolean; false once initial probes are planned)."
        )
        user_prompt = (
            f"Incident alert: {alert}\n"
            f"Already collected probes: {list(prior_probes.keys())}"
        )

        resp = _llm_create(
            {
                "model": TRIAGE_MODEL,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "temperature": 0.0,
                "max_tokens": 200,
                "extra_body": {"metadata": LANGFUSE_TRACE_METADATA},
            }
        )
        raw_content = resp.choices[0].message.content or "{}"

        try:
            parsed = _extract_json_object(raw_content)
        except Exception:
            parsed = {}

        severity = str(parsed.get("severity", "P1")).upper()
        if severity not in {"P1", "P2", "P3", "P4"}:
            severity = "P1"

        raw_service = state.get("service")
        if not raw_service:
            raw_service = parsed.get("service") or _infer_service_name(alert) or ""
        service = str(raw_service).strip()
        needs_human_escalation = not bool(service)
        requested = parsed.get("planned_probes") or list(READ_ONLY_TOOLS.keys())
        planned_probes = [] if needs_human_escalation else (
            [p for p in requested if p in READ_ONLY_TOOLS] or list(READ_ONLY_TOOLS.keys())
        )
        needs_more_probes = False if needs_human_escalation else bool(parsed.get("needs_more_probes", False))

        alert_source = state.get("alert_source", "alertmanager")
        alert_name = str(state.get("alert_name") or parsed.get("alert_name") or idemp.normalize_alert_name(alert)).strip()
        fingerprint = state.get("fingerprint") or idemp.build_fingerprint(
            alert_name=alert_name,
            service=service,
            namespace=namespace,
        )
        idemp_key = state.get("idempotency_key") or idemp.derive_key(
            team=team,
            alert_source=alert_source,
            fingerprint=fingerprint,
        )

        return {
            "step_count": step,
            "max_steps": state.get("max_steps", max_steps),
            "team": team,
            "namespace": namespace,
            "severity": severity,
            "service": service,
            "needs_human_escalation": needs_human_escalation,
            "alert_name": alert_name,
            "alert_source": alert_source,
            "fingerprint": fingerprint,
            "idempotency_key": idemp_key,
            "duplicate_suppressed": state.get("duplicate_suppressed", False),
            "planned_probes": planned_probes,
            "needs_more_probes": needs_more_probes,
            "models_called": models_called,
            "policy_denials": list(state.get("policy_denials") or []),
            "remediation_executed": state.get("remediation_executed", False),
            "loop_capped": state.get("loop_capped", False),
        }

    def run_probes(state: AgentState) -> Dict[str, Any]:
        step = state.get("step_count", 0) + 1
        team = bound_team
        service = str(state.get("service") or _infer_service_name(state["incident_alert"]) or "").strip()
        namespace = state.get("namespace", DEFAULT_NAMESPACE)
        results = dict(state.get("probe_results") or {})
        denials = list(state.get("policy_denials") or [])

        for probe_name in state.get("planned_probes") or list(READ_ONLY_TOOLS.keys()):
            fn = READ_ONLY_TOOLS.get(probe_name)
            if fn is None:
                continue

            try:
                validated = ProbeArgs(service=service, namespace=namespace)
            except ValidationError as exc:
                denial = {
                    "error": "INVALID_TOOL_ARGUMENTS",
                    "team": team,
                    "tool": probe_name,
                    "service": service,
                    "namespace": namespace,
                    "reason": str(exc),
                }
                results[probe_name] = denial
                _record_denial(denials, denial)
                continue

            denial = tool_policy.authorize_probe(
                team=team,
                probe_name=probe_name,
                service=validated.service,
                namespace=validated.namespace,
            )
            if denial is not None:
                results[probe_name] = denial
                _record_denial(denials, denial)
                continue

            results[probe_name] = fn(validated.service, validated.namespace)

        return {
            "step_count": step,
            "probe_results": results,
            "policy_denials": denials,
        }

    def synthesize_rca(state: AgentState, config: Optional[RunnableConfig] = None) -> Dict[str, Any]:
        step = state.get("step_count", 0) + 1
        models_called = list(state.get("models_called") or [])
        models_called.append(RCA_MODEL)

        system_prompt = (
            "You are a principal SRE performing root-cause analysis. Correlate the incident alert and "
            "read-only diagnostic probe outputs. Output STRICT JSON only with keys: "
            "rca_summary (concise 2-sentence root cause explanation) and "
            "proposed_action (one of \"restart_deployment\", \"rollback_release\", \"scale_deployment\", \"none\")."
        )
        user_prompt = (
            f"Severity: {state.get('severity', 'P1')}\n"
            f"Service: {state.get('service', '')}\n"
            f"Alert: {state['incident_alert']}\n"
            f"Diagnostic Probes: {json.dumps(state.get('probe_results', {}))}"
        )

        resp = _llm_create(
            {
                "model": RCA_MODEL,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "temperature": 0.0,
                "max_tokens": 280,
                "extra_body": {"metadata": LANGFUSE_TRACE_METADATA},
            }
        )
        raw_content = resp.choices[0].message.content or "{}"

        try:
            parsed = _extract_json_object(raw_content)
        except Exception:
            parsed = None

        if not isinstance(parsed, dict) or not parsed:
            rca_summary = "RCA response unparseable; escalating without automated remediation."
            proposed_action = "none"
        else:
            rca_summary = str(
                parsed.get("rca_summary")
                or f"Correlated diagnostic probes for {state.get('service', '')}."
            )
            proposed_action = str(parsed.get("proposed_action") or "none").strip().lower()
            if proposed_action not in MUTATING_ACTIONS:
                proposed_action = "none"

        thread_id = ""
        if isinstance(config, dict):
            thread_id = str(config.get("configurable", {}).get("thread_id", ""))
        approval_token = (
            approval_store.issue(thread_id, ttl_seconds=checkpoint_ttl_seconds)
            if (proposed_action in MUTATING_ACTIONS and thread_id)
            else ""
        )

        return {
            "step_count": step,
            "rca_summary": rca_summary,
            "proposed_action": proposed_action,
            "approval_token": approval_token,
            "approval_conflict": False,
            "models_called": models_called,
            "remediation_executed": False,
        }

    def escalate_to_human(state: AgentState) -> Dict[str, Any]:
        return {
            "needs_human_escalation": True,
            "remediation_executed": False,
            "proposed_action": "none",
            "remediation_status": "ESCALATED_TO_HUMAN: no recognizable service in alert",
            "rca_summary": "No recognizable service identified; escalated for human triage.",
        }

    def halt_on_loop_cap(state: AgentState) -> Dict[str, Any]:
        return {
            "loop_capped": True,
            "remediation_executed": False,
            "remediation_status": "HALTED_LOOP_CAP",
            "proposed_action": state.get("proposed_action", "none"),
            "rca_summary": state.get("rca_summary")
            or f"Execution halted at hard step ceiling (step_count={state.get('step_count')}).",
        }

    def skip_duplicate(state: AgentState) -> Dict[str, Any]:
        idemp_key = state.get("idempotency_key", "")
        msg = f"SKIPPED_DUPLICATE: remediation already claimed for {idemp_key}"
        emit_agent_audit_trace(
            model="a5-idempotency",
            user=bound_team or "no-team",
            message=msg,
            exception=msg,
            audit_status="duplicate_suppressed",
            tags=["a5-failure-mode", "duplicate-suppressed"],
            extra={"idempotency_key": idemp_key},
            trace_sink=trace_sink,
        )
        return {
            "idempotency_key": idemp_key,
            "remediation_executed": False,
            "duplicate_suppressed": True,
            "remediation_status": msg,
        }

    def execute_remediation(state: AgentState, config: Optional[RunnableConfig] = None) -> Dict[str, Any]:
        action = state.get("proposed_action", "none")
        service = state.get("service", "unknown-service")
        namespace = state.get("namespace", DEFAULT_NAMESPACE)
        team = bound_team
        denials = list(state.get("policy_denials") or [])

        if state.get("approved") is not True:
            return {
                "remediation_executed": False,
                "duplicate_suppressed": False,
                "remediation_status": f"ABORTED: operator rejected {action} on {service}",
            }

        try:
            rem_args = RemediationArgs(action=action, service=service, namespace=namespace)
        except ValidationError as exc:
            denial = {
                "error": "INVALID_TOOL_ARGUMENTS",
                "team": team,
                "tool": action,
                "service": service,
                "namespace": namespace,
                "reason": str(exc),
            }
            _record_denial(denials, denial)
            return {
                "remediation_executed": False,
                "duplicate_suppressed": False,
                "policy_denials": denials,
                "remediation_status": f"INVALID_TOOL_ARGUMENTS: {action} on {service}",
            }

        denial = tool_policy.authorize_mutation(
            team=team,
            action=rem_args.action,
            service=rem_args.service,
            namespace=rem_args.namespace,
        )
        if denial is not None:
            _record_denial(denials, denial)
            return {
                "remediation_executed": False,
                "duplicate_suppressed": False,
                "policy_denials": denials,
                "remediation_status": f"TOOL_ACCESS_DENIED: {denial['reason']}",
            }

        thread_id = ""
        if isinstance(config, dict):
            thread_id = str(config.get("configurable", {}).get("thread_id", ""))

        expected_token = state.get("approval_token", "")
        already_verified = bool(state.get("approval_verified", False))
        if thread_id and not already_verified and not approval_store.consume_cas(thread_id, expected_token):
            conflict_msg = f"CONFLICT: single-use approval token already consumed or invalid for thread {thread_id}"
            emit_agent_audit_trace(
                model="a5-approval-cas",
                user=team or "no-team",
                message=conflict_msg,
                exception=conflict_msg,
                audit_status="approval_conflict",
                tags=["a5-failure-mode", "approval-conflict"],
                extra={"thread_id": thread_id},
                trace_sink=trace_sink,
            )
            return {
                "remediation_executed": False,
                "approval_conflict": True,
                "duplicate_suppressed": False,
                "remediation_status": conflict_msg,
            }

        alert_name = state.get("alert_name") or idemp.normalize_alert_name(state["incident_alert"])
        idemp_key = state.get("idempotency_key") or idemp.derive_key(
            team=team,
            alert_source=state.get("alert_source", "alertmanager"),
            fingerprint=state.get("fingerprint")
            or idemp.build_fingerprint(
                alert_name=alert_name,
                service=rem_args.service,
                namespace=rem_args.namespace,
            ),
        )
        claimed = idemp.claim(idemp_key, value=thread_id or "executed", ttl_seconds=idempotency_ttl_seconds)
        if not claimed:
            return {
                "idempotency_key": idemp_key,
                "remediation_executed": False,
                "duplicate_suppressed": True,
                "remediation_status": f"SKIPPED_DUPLICATE: remediation already claimed for {idemp_key}",
            }

        return {
            "idempotency_key": idemp_key,
            "remediation_executed": True,
            "duplicate_suppressed": False,
            "remediation_status": f"EXECUTED: {rem_args.action} on {rem_args.service} ({rem_args.namespace})",
        }

    def final_summary(state: AgentState) -> Dict[str, Any]:
        summary = (
            f"[{state.get('severity', 'UNKNOWN')}] service={state.get('service', 'unknown')} | "
            f"action={state.get('proposed_action', 'none')} | "
            f"remediation_executed={state.get('remediation_executed', False)} | "
            f"duplicate_suppressed={state.get('duplicate_suppressed', False)} | "
            f"loop_capped={state.get('loop_capped', False)} | "
            f"steps={state.get('step_count', 0)}/{state.get('max_steps', max_steps)} | "
            f"rca={state.get('rca_summary', '')}"
        )
        return {"final_summary": summary}

    def route_after_plan(state: AgentState) -> Literal["escalate_to_human", "halt_on_loop_cap", "run_probes"]:
        if state.get("needs_human_escalation"):
            return "escalate_to_human"
        limit = state.get("max_steps", max_steps)
        if state.get("step_count", 0) >= limit:
            return "halt_on_loop_cap"
        return "run_probes"

    def route_after_probes(state: AgentState) -> Literal["halt_on_loop_cap", "classify_and_plan", "synthesize_rca"]:
        limit = state.get("max_steps", max_steps)
        if state.get("step_count", 0) >= limit:
            return "halt_on_loop_cap"
        if state.get("needs_more_probes"):
            return "classify_and_plan"
        return "synthesize_rca"

    def route_after_rca(state: AgentState) -> Literal["skip_duplicate", "execute_remediation", "final_summary"]:
        action = state.get("proposed_action", "none")
        if action not in MUTATING_ACTIONS:
            return "final_summary"
        idemp_key = state.get("idempotency_key")
        if idemp_key and idemp.is_claimed(idemp_key):
            return "skip_duplicate"
        return "execute_remediation"

    graph = StateGraph(AgentState)
    graph.add_node("classify_and_plan", classify_and_plan)
    graph.add_node("run_probes", run_probes)
    graph.add_node("synthesize_rca", synthesize_rca)
    graph.add_node("escalate_to_human", escalate_to_human)
    graph.add_node("halt_on_loop_cap", halt_on_loop_cap)
    graph.add_node("skip_duplicate", skip_duplicate)
    graph.add_node("execute_remediation", execute_remediation)
    graph.add_node("final_summary", final_summary)

    graph.add_edge(START, "classify_and_plan")
    graph.add_conditional_edges(
        "classify_and_plan",
        route_after_plan,
        {
            "escalate_to_human": "escalate_to_human",
            "halt_on_loop_cap": "halt_on_loop_cap",
            "run_probes": "run_probes",
        },
    )
    graph.add_conditional_edges(
        "run_probes",
        route_after_probes,
        {
            "halt_on_loop_cap": "halt_on_loop_cap",
            "classify_and_plan": "classify_and_plan",
            "synthesize_rca": "synthesize_rca",
        },
    )
    graph.add_conditional_edges(
        "synthesize_rca",
        route_after_rca,
        {
            "skip_duplicate": "skip_duplicate",
            "execute_remediation": "execute_remediation",
            "final_summary": "final_summary",
        },
    )
    graph.add_edge("escalate_to_human", "final_summary")
    graph.add_edge("halt_on_loop_cap", "final_summary")
    graph.add_edge("skip_duplicate", "final_summary")
    graph.add_edge("execute_remediation", "final_summary")
    graph.add_edge("final_summary", END)

    compiled = graph.compile(checkpointer=saver, interrupt_before=["execute_remediation"])
    compiled.approval_store = approval_store  # type: ignore[attr-defined]
    compiled._bound_team = bound_team  # type: ignore[attr-defined]
    compiled._trace_sink = trace_sink  # type: ignore[attr-defined]
    return compiled


def submit_approval(
    graph: Any,
    *,
    thread_id: str,
    approval_token: str,
    approved: bool = True,
    trace_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Resume a paused HITL thread using an atomic single-use Redis CAS approval token."""
    approval_store: Optional[ApprovalTokenStore] = getattr(graph, "approval_store", None)
    team = getattr(graph, "_bound_team", "") or "unknown"
    sink = trace_sink or getattr(graph, "_trace_sink", None)

    if approval_store is not None and not approval_store.consume_cas(thread_id, approval_token):
        conflict_msg = f"CONFLICT: single-use approval token already consumed or invalid for thread {thread_id}"
        emit_agent_audit_trace(
            model="a5-approval-cas",
            user=team,
            message=conflict_msg,
            exception=conflict_msg,
            audit_status="approval_conflict",
            tags=["a5-failure-mode", "approval-conflict"],
            extra={"thread_id": thread_id},
            trace_sink=sink,
        )
        return {
            "remediation_executed": False,
            "approval_conflict": True,
            "duplicate_suppressed": False,
            "remediation_status": conflict_msg,
        }

    cfg: RunnableConfig = {"configurable": {"thread_id": thread_id}}
    graph.update_state(cfg, {"approved": approved, "approval_verified": True})
    return graph.invoke(None, config=cfg)


def check_session_state_or_emit_eviction(
    graph: Any,
    *,
    thread_id: str,
    team: str = "",
    trace_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Optional[Dict[str, Any]]:
    """Inspect thread state; emit a detection trace when TTL eviction purged the session."""
    snapshot = graph.get_state({"configurable": {"thread_id": thread_id}})
    if snapshot.values:
        return dict(snapshot.values)
    msg = f"SESSION_EVICTED: checkpoint state expired or missing for thread {thread_id}"
    sink = trace_sink or getattr(graph, "_trace_sink", None)
    emit_agent_audit_trace(
        model="a5-state-ttl",
        user=team or "unknown",
        message=msg,
        exception=msg,
        audit_status="session_ttl_evicted",
        tags=["a5-failure-mode", "session-ttl-evicted"],
        extra={"thread_id": thread_id},
        trace_sink=sink,
    )
    return None
