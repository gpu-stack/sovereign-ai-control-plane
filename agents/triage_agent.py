"""Bounded LangGraph Incident-Triage Agent routed 100% through LiteLLM Gateway."""

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, TypedDict
from urllib.parse import urlparse

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from openai import OpenAI

DEFAULT_GATEWAY_URL = os.getenv("LITELLM_GATEWAY_URL", "http://localhost:4000/v1")
KEYS_FILE = Path("gateway/.issued_keys.json")
TRIAGE_MODEL = "triage-small"
RCA_MODEL = "worker-large"
DEFAULT_MAX_STEPS = 5

LANGFUSE_TRACE_METADATA: Dict[str, Any] = {
    "trace_name": "a4-triage-agent",
    "tags": ["a4-agent", "langgraph"],
}

MUTATING_ACTIONS = frozenset({"restart_deployment", "rollback_release", "scale_deployment", "drain_node"})


class AgentState(TypedDict, total=False):
    incident_alert: str
    service: str
    severity: str
    planned_probes: List[str]
    needs_more_probes: bool
    probe_results: Dict[str, Any]
    rca_summary: str
    proposed_action: str
    approved: Optional[bool]
    remediation_executed: bool
    remediation_status: str
    final_summary: str
    step_count: int
    max_steps: int
    loop_capped: bool
    models_called: List[str]


def check_pod_health(service: str) -> Dict[str, Any]:
    """Read-only diagnostic probe returning pod restarts, OOMKilled status, and node placement."""
    return {
        "tool": "check_pod_health",
        "service": service,
        "namespace": "prod-core",
        "pods": [
            {
                "name": f"{service}-7d9f8c-x4k2p",
                "status": "CrashLoopBackOff",
                "restarts": 6,
                "last_termination_reason": "OOMKilled",
                "exit_code": 137,
                "node": "k8s-worker-07",
                "memory_usage": "2048Mi / 2048Mi",
            },
            {
                "name": f"{service}-7d9f8c-m9n1q",
                "status": "Running",
                "restarts": 2,
                "last_termination_reason": "OOMKilled",
                "exit_code": 137,
                "node": "k8s-worker-12",
                "memory_usage": "1960Mi / 2048Mi",
            },
        ],
    }


def fetch_service_logs(service: str) -> Dict[str, Any]:
    """Read-only diagnostic probe returning recent error and timeout log snippets."""
    return {
        "tool": "fetch_service_logs",
        "service": service,
        "window": "last_10m",
        "entries": [
            f"ERROR {service}: PgBouncer pool exhausted (waiting_clients=48, active=50)",
            f"ERROR {service}: Redis cache GET timed out after 1500ms on redis-prod-01",
            f"FATAL {service}: OutOfMemoryError allocating response buffer during retry storm",
        ],
    }


def query_prometheus_metrics(service: str) -> Dict[str, Any]:
    """Read-only diagnostic probe returning P95 latency, error rate, and saturation metrics."""
    return {
        "tool": "query_prometheus_metrics",
        "service": service,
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


def load_team_sre_key(keys_path: Path = KEYS_FILE) -> str:
    if not keys_path.exists():
        raise FileNotFoundError(f"Virtual keys file missing at {keys_path}; run gateway/setup_governance.py")
    keys = json.loads(keys_path.read_text())
    token = keys.get("team-sre-prod")
    if not token:
        raise KeyError("team-sre-prod virtual key not found in gateway/.issued_keys.json")
    return token


def build_gateway_client(
    base_url: str = DEFAULT_GATEWAY_URL,
    api_key: Optional[str] = None,
    keys_path: Path = KEYS_FILE,
) -> OpenAI:
    validated_url = validate_gateway_url(base_url)
    token = api_key or load_team_sre_key(keys_path)
    return OpenAI(base_url=validated_url, api_key=token, max_retries=1)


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


def _infer_service_name(alert: str) -> str:
    match = re.search(r"\b([a-z0-9-]+-(?:worker|api|service|gateway|db))\b", alert, re.IGNORECASE)
    return match.group(1).lower() if match else "payment-worker"


def build_triage_graph(
    client: Optional[Any] = None,
    *,
    checkpointer: Optional[Any] = None,
    max_steps: int = DEFAULT_MAX_STEPS,
):
    """Build and compile the bounded LangGraph incident-triage state machine."""
    llm = client or build_gateway_client()
    saver = checkpointer if checkpointer is not None else MemorySaver()

    def classify_and_plan(state: AgentState) -> Dict[str, Any]:
        step = state.get("step_count", 0) + 1
        alert = state["incident_alert"]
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

        resp = llm.chat.completions.create(
            model=TRIAGE_MODEL,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.0,
            max_tokens=200,
            extra_body={"metadata": LANGFUSE_TRACE_METADATA},
        )
        raw_content = resp.choices[0].message.content or "{}"

        try:
            parsed = _extract_json_object(raw_content)
        except Exception:
            parsed = {}

        severity = str(parsed.get("severity", "P1")).upper()
        if severity not in {"P1", "P2", "P3", "P4"}:
            severity = "P1"

        service = str(parsed.get("service") or _infer_service_name(alert)).strip()
        requested = parsed.get("planned_probes") or list(READ_ONLY_TOOLS.keys())
        planned_probes = [p for p in requested if p in READ_ONLY_TOOLS] or list(READ_ONLY_TOOLS.keys())
        needs_more_probes = bool(parsed.get("needs_more_probes", False))

        return {
            "step_count": step,
            "max_steps": state.get("max_steps", max_steps),
            "severity": severity,
            "service": service,
            "planned_probes": planned_probes,
            "needs_more_probes": needs_more_probes,
            "models_called": models_called,
            "remediation_executed": state.get("remediation_executed", False),
            "loop_capped": state.get("loop_capped", False),
        }

    def run_probes(state: AgentState) -> Dict[str, Any]:
        step = state.get("step_count", 0) + 1
        service = state.get("service") or _infer_service_name(state["incident_alert"])
        results = dict(state.get("probe_results") or {})
        for probe_name in state.get("planned_probes") or list(READ_ONLY_TOOLS.keys()):
            fn = READ_ONLY_TOOLS.get(probe_name)
            if fn is not None:
                results[probe_name] = fn(service)
        return {
            "step_count": step,
            "probe_results": results,
        }

    def synthesize_rca(state: AgentState) -> Dict[str, Any]:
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
            f"Service: {state.get('service', 'payment-worker')}\n"
            f"Alert: {state['incident_alert']}\n"
            f"Diagnostic Probes: {json.dumps(state.get('probe_results', {}))}"
        )

        resp = llm.chat.completions.create(
            model=RCA_MODEL,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.0,
            max_tokens=280,
            extra_body={"metadata": LANGFUSE_TRACE_METADATA},
        )
        raw_content = resp.choices[0].message.content or "{}"

        try:
            parsed = _extract_json_object(raw_content)
        except Exception:
            parsed = {}

        rca_summary = str(
            parsed.get("rca_summary")
            or f"Correlated OOMKilled pods with DB/Redis saturation on {state.get('service', 'payment-worker')}."
        )
        proposed_action = str(parsed.get("proposed_action") or "restart_deployment").strip().lower()
        if proposed_action not in MUTATING_ACTIONS and proposed_action != "none":
            proposed_action = "restart_deployment"

        return {
            "step_count": step,
            "rca_summary": rca_summary,
            "proposed_action": proposed_action,
            "models_called": models_called,
            "remediation_executed": False,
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

    def execute_remediation(state: AgentState) -> Dict[str, Any]:
        action = state.get("proposed_action", "none")
        service = state.get("service", "unknown-service")
        if state.get("approved") is True and action in MUTATING_ACTIONS:
            return {
                "remediation_executed": True,
                "remediation_status": f"EXECUTED: {action} on {service}",
            }
        return {
            "remediation_executed": False,
            "remediation_status": f"ABORTED: operator rejected {action} on {service}",
        }

    def final_summary(state: AgentState) -> Dict[str, Any]:
        summary = (
            f"[{state.get('severity', 'UNKNOWN')}] service={state.get('service', 'unknown')} | "
            f"action={state.get('proposed_action', 'none')} | "
            f"remediation_executed={state.get('remediation_executed', False)} | "
            f"loop_capped={state.get('loop_capped', False)} | "
            f"steps={state.get('step_count', 0)}/{state.get('max_steps', max_steps)} | "
            f"rca={state.get('rca_summary', '')}"
        )
        return {"final_summary": summary}

    def route_after_plan(state: AgentState) -> Literal["halt_on_loop_cap", "run_probes"]:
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

    def route_after_rca(state: AgentState) -> Literal["execute_remediation", "final_summary"]:
        action = state.get("proposed_action", "none")
        if action in MUTATING_ACTIONS:
            return "execute_remediation"
        return "final_summary"

    graph = StateGraph(AgentState)
    graph.add_node("classify_and_plan", classify_and_plan)
    graph.add_node("run_probes", run_probes)
    graph.add_node("synthesize_rca", synthesize_rca)
    graph.add_node("halt_on_loop_cap", halt_on_loop_cap)
    graph.add_node("execute_remediation", execute_remediation)
    graph.add_node("final_summary", final_summary)

    graph.add_edge(START, "classify_and_plan")
    graph.add_conditional_edges(
        "classify_and_plan",
        route_after_plan,
        {"halt_on_loop_cap": "halt_on_loop_cap", "run_probes": "run_probes"},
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
        {"execute_remediation": "execute_remediation", "final_summary": "final_summary"},
    )
    graph.add_edge("halt_on_loop_cap", "final_summary")
    graph.add_edge("execute_remediation", "final_summary")
    graph.add_edge("final_summary", END)

    return graph.compile(checkpointer=saver, interrupt_before=["execute_remediation"])
