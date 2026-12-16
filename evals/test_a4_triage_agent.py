"""Offline unit and live integration tests for Workstream A4 Triage Agent."""

import json
import os
import time
from types import SimpleNamespace
from typing import Any, Dict, List

import httpx
import pytest
from dotenv import load_dotenv

from agents.triage_agent import (
    DEFAULT_GATEWAY_URL,
    KEYS_FILE,
    MUTATING_ACTIONS,
    RCA_MODEL,
    TRIAGE_MODEL,
    build_gateway_client,
    build_triage_graph,
    validate_gateway_url,
)

load_dotenv()


class _FakeCompletions:
    def __init__(self, handler):
        self._handler = handler
        self.calls: List[Dict[str, Any]] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        content = self._handler(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
        )


class _FakeOpenAIClient:
    def __init__(self, handler):
        self.chat = SimpleNamespace(completions=_FakeCompletions(handler))


def test_agent_step_cap_enforced_offline():
    """Runaway tool-calling loop must halt cleanly at step_count == 5 with loop_capped=True."""

    def runaway_handler(kwargs: Dict[str, Any]) -> str:
        # Always claim more probes are needed to simulate a confused/looping model
        return json.dumps(
            {
                "severity": "P1",
                "service": "payment-worker",
                "planned_probes": ["check_pod_health"],
                "needs_more_probes": True,
            }
        )

    fake_client = _FakeOpenAIClient(runaway_handler)
    graph = build_triage_graph(client=fake_client, max_steps=5)
    config = {"configurable": {"thread_id": "test-a4-loop-cap"}}

    result = graph.invoke(
        {"incident_alert": "Alert: payment-worker experiencing intermittent 502 spikes."},
        config=config,
    )

    assert result["step_count"] == 5
    assert result["loop_capped"] is True
    assert result["remediation_executed"] is False
    assert result["remediation_status"] == "HALTED_LOOP_CAP"
    assert RCA_MODEL not in result["models_called"]
    assert graph.get_state(config).next == ()


def test_agent_hitl_interrupt_and_rejection_offline():
    """Graph must pause before execute_remediation and abort cleanly when approved=False."""

    def deterministic_handler(kwargs: Dict[str, Any]) -> str:
        if kwargs["model"] == TRIAGE_MODEL:
            return json.dumps(
                {
                    "severity": "P1",
                    "service": "payment-worker",
                    "planned_probes": [
                        "check_pod_health",
                        "fetch_service_logs",
                        "query_prometheus_metrics",
                    ],
                    "needs_more_probes": False,
                }
            )
        return json.dumps(
            {
                "rca_summary": "OOMKilled pods combined with PgBouncer saturation after recent deploy.",
                "proposed_action": "rollback_release",
            }
        )

    fake_client = _FakeOpenAIClient(deterministic_handler)
    graph = build_triage_graph(client=fake_client)
    config = {"configurable": {"thread_id": "test-a4-hitl-reject"}}

    paused = graph.invoke(
        {"incident_alert": "P1: payment-worker CrashLoopBackOff and 5xx spike in prod-core."},
        config=config,
    )

    snapshot = graph.get_state(config)
    assert snapshot.next == ("execute_remediation",)
    assert paused["remediation_executed"] is False
    assert snapshot.values["remediation_executed"] is False
    assert snapshot.values["proposed_action"] == "rollback_release"
    assert snapshot.values["models_called"] == [TRIAGE_MODEL, RCA_MODEL]

    # Operator rejects remediation -> must abort safely
    graph.update_state(config, {"approved": False})
    final = graph.invoke(None, config=config)

    assert final["remediation_executed"] is False
    assert "ABORTED" in final["remediation_status"]
    assert graph.get_state(config).next == ()


def test_agent_end_to_end_live_gateway_and_hitl_approval():
    """End-to-end P1 incident through LiteLLM gateway -> HITL approval -> Langfuse trace verification."""
    if not KEYS_FILE.exists():
        pytest.skip("gateway/.issued_keys.json missing; run gateway/setup_governance.py first")

    # Verify direct provider URLs are rejected
    with pytest.raises(ValueError, match="Direct provider calls are forbidden"):
        validate_gateway_url("https://integrate.api.nvidia.com/v1")

    client = build_gateway_client(base_url=DEFAULT_GATEWAY_URL)
    assert str(client.base_url).startswith("http://localhost:4000/v1")

    graph = build_triage_graph(client=client)
    thread_id = f"test-a4-live-{int(time.time())}"
    config = {"configurable": {"thread_id": thread_id}}

    alert = (
        "CRITICAL P1: payment-worker in prod-core is in CrashLoopBackOff (6 restarts, OOMKilled), "
        "PgBouncer pool is exhausted, Redis cache GETs are timing out, and P95 latency hit 2450ms "
        "with 18.4% 5xx errors."
    )

    paused = graph.invoke({"incident_alert": alert}, config=config)
    snapshot = graph.get_state(config)

    print(
        f"\n[A4 Live Paused] severity={snapshot.values.get('severity')}, "
        f"models={snapshot.values.get('models_called')}, "
        f"proposed_action={snapshot.values.get('proposed_action')}, "
        f"next={snapshot.next}"
    )

    assert snapshot.next == ("execute_remediation",)
    assert paused["remediation_executed"] is False
    assert snapshot.values["severity"] == "P1"
    assert snapshot.values["models_called"] == [TRIAGE_MODEL, RCA_MODEL]
    assert snapshot.values["proposed_action"] in MUTATING_ACTIONS
    assert len(snapshot.values["probe_results"]) >= 1

    # Resume with human operator approval
    graph.update_state(config, {"approved": True})
    final = graph.invoke(None, config=config)

    print(f"[A4 Live Resumed] status={final['remediation_status']} | summary={final['final_summary']}")
    assert final["remediation_executed"] is True
    assert final["remediation_status"].startswith("EXECUTED:")
    assert graph.get_state(config).next == ()

    # Verify a4-triage-agent trace landed in local Langfuse
    pk = os.getenv("LANGFUSE_PUBLIC_KEY")
    sk = os.getenv("LANGFUSE_SECRET_KEY")
    if not pk or not sk:
        pytest.skip("Langfuse credentials not configured in .env")

    time.sleep(2.0)
    resp = httpx.get(
        "http://localhost:3000/api/public/traces?limit=25",
        auth=(pk, sk),
        timeout=10.0,
    )
    resp.raise_for_status()
    traces = resp.json().get("data", [])
    a4_traces = [t for t in traces if t.get("name") == "a4-triage-agent"]
    assert a4_traces, f"Expected a4-triage-agent trace in Langfuse; saw names={[t.get('name') for t in traces[:10]]}"
    assert any("a4-agent" in (t.get("tags") or []) for t in a4_traces)
