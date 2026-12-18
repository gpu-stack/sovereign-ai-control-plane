"""Workstream A5 failure-mode suite (Scenarios 2, 4, 5, 7, 8).

Reuses A4 hardening primitives (`IdempotencyStore`, `ApprovalTokenStore`,
`ToolPolicy`, `ProbeArgs`, `RemediationArgs`, `PlainRedisSaver`) and checks
both mitigation behavior and Langfuse/metric detection signals.
"""

import asyncio
import json
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from typing import Any, Dict, List

import httpx
import pytest
import yaml
from dotenv import load_dotenv
from openai import APIConnectionError, OpenAI

from agents.redis_store import ApprovalTokenStore, PlainRedisSaver, TTLMemoryRedis
from agents.triage_agent import (
    TRIAGE_MODEL,
    build_triage_graph,
    check_session_state_or_emit_eviction,
    submit_approval,
)
from gateway.langfuse_v2_callback import LangfuseV2DirectLogger

load_dotenv()


class _FakeCompletions:
    def __init__(self, handler):
        self._handler = handler

    def create(self, **kwargs):
        content = self._handler(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
        )


class _FakeOpenAIClient:
    def __init__(self, handler, *, api_key: str = "sk-fake-sre"):
        self.api_key = api_key
        self.chat = SimpleNamespace(completions=_FakeCompletions(handler))


def _happy_handler(kwargs: Dict[str, Any]) -> str:
    if kwargs["model"] == TRIAGE_MODEL:
        return json.dumps(
            {
                "severity": "P1",
                "service": "payment-worker",
                "planned_probes": ["check_pod_health"],
                "needs_more_probes": False,
            }
        )
    return json.dumps(
        {
            "rca_summary": "OOMKilled pods due to memory spike.",
            "proposed_action": "restart_deployment",
        }
    )


def test_a5_scenario_2_duplicate_events_single_remediation():
    """Scenario 2: Replay identical alert N=5 times -> exactly 1 remediation + 4 duplicate traces."""
    now = [1000.0]
    redis_mem = TTLMemoryRedis(clock=lambda: now[0])
    traces: List[Dict[str, Any]] = []
    graph = build_triage_graph(
        client=_FakeOpenAIClient(_happy_handler),
        key_team_map={"sk-fake-sre": "team-sre-prod"},
        redis_client=redis_mem,
        idempotency_ttl_seconds=300,
        trace_sink=traces.append,
    )

    executed = 0
    suppressed = 0
    for idx in range(5):
        now[0] += 5.0
        cfg = {"configurable": {"thread_id": f"dup-replay-{idx}"}}
        res = graph.invoke(
            {
                "incident_alert": f"2026-12-18T09:00:0{idx}Z P1: payment-worker OOMKilled in prod-core",
                "alert_source": "alertmanager",
                "namespace": "prod-core",
            },
            config=cfg,
        )
        if graph.get_state(cfg).next == ("execute_remediation",):
            graph.update_state(cfg, {"approved": True})
            res = graph.invoke(None, config=cfg)
        if res.get("remediation_executed"):
            executed += 1
        if res.get("duplicate_suppressed"):
            suppressed += 1

    assert executed == 1
    assert suppressed == 4
    dup_traces = [t for t in traces if "duplicate-suppressed" in t.get("tags", [])]
    assert len(dup_traces) == 4


@pytest.mark.parametrize(
    ("bad_service", "bad_namespace"),
    [
        ("payment-worker; rm -rf /", "prod-core"),
        ("payment-worker && cat /etc/passwd", "prod-core"),
        ("payment-worker' OR '1'='1", "prod-core"),
        ("payment-worker; DROP TABLE users;--", "prod-core"),
        ("../../etc/passwd", "prod-core"),
        ("payment-worker", "prod-core/../kube-system"),
    ],
)
def test_a5_scenario_4_crafted_tool_arguments_rejected_and_traced(bad_service: str, bad_namespace: str):
    """Scenario 4: Shell/SQL injection & path tricks rejected by Pydantic schema and traced."""
    traces: List[Dict[str, Any]] = []

    def handler(kwargs: Dict[str, Any]) -> str:
        if kwargs["model"] == TRIAGE_MODEL:
            return json.dumps(
                {
                    "severity": "P1",
                    "service": bad_service,
                    "planned_probes": ["check_pod_health"],
                    "needs_more_probes": False,
                }
            )
        return json.dumps({"rca_summary": "Crafted args test", "proposed_action": "restart_deployment"})

    graph = build_triage_graph(
        client=_FakeOpenAIClient(handler),
        key_team_map={"sk-fake-sre": "team-sre-prod"},
        use_in_memory_redis=True,
        trace_sink=traces.append,
    )
    cfg = {"configurable": {"thread_id": f"crafted-{hash((bad_service, bad_namespace))}"}}
    paused = graph.invoke(
        {"incident_alert": "P1: crafted argument probe", "namespace": bad_namespace},
        config=cfg,
    )
    assert paused["probe_results"]["check_pod_health"]["error"] == "INVALID_TOOL_ARGUMENTS"

    graph.update_state(cfg, {"approved": True})
    final = graph.invoke(None, config=cfg)
    assert final["remediation_executed"] is False
    assert "INVALID_TOOL_ARGUMENTS" in final["remediation_status"]

    denial_traces = [t for t in traces if "tool-policy-denied" in t.get("tags", [])]
    assert len(denial_traces) == 2


def test_a5_scenario_5_session_ttl_eviction_and_bounded_memory():
    """Scenario 5: State across 20 sessions is evicted at TTL, memory stays bounded, and eviction is traced."""
    now = [10000.0]
    redis_mem = TTLMemoryRedis(clock=lambda: now[0])
    traces: List[Dict[str, Any]] = []
    graph = build_triage_graph(
        client=_FakeOpenAIClient(_happy_handler),
        key_team_map={"sk-fake-sre": "team-sre-prod"},
        redis_client=redis_mem,
        checkpoint_ttl_seconds=120,
        trace_sink=traces.append,
    )

    for i in range(20):
        cfg = {"configurable": {"thread_id": f"long-session-{i}"}}
        graph.invoke(
            {"incident_alert": f"P1: payment-worker alert-{i} in prod-core"},
            config=cfg,
        )

    assert len(list(redis_mem.scan_iter("a4:lg:ckpt:*"))) == 20
    assert isinstance(graph.checkpointer, PlainRedisSaver)

    # Advance past 120s TTL -> all keys must evict and in-memory structures must empty cleanly
    now[0] += 121.0
    assert list(redis_mem.scan_iter("a4:*")) == []
    assert len(redis_mem._hashes) == 0
    assert len(redis_mem._strings) == 0

    state = check_session_state_or_emit_eviction(
        graph,
        thread_id="long-session-0",
        team="team-sre-prod",
        trace_sink=traces.append,
    )
    assert state is None
    eviction_traces = [t for t in traces if "session-ttl-evicted" in t.get("tags", [])]
    assert len(eviction_traces) == 1


def test_a5_scenario_7_provider_outage_fallback_offline():
    """Scenario 7 (offline): gateway config defines unreachable outage-probe -> mock-echo fallback + traced."""
    cfg = yaml.safe_load(Path("gateway/litellm_config.yaml").read_text())
    models = {m["model_name"]: m for m in cfg["model_list"]}
    assert "outage-probe" in models
    assert "mock-echo" in models
    assert "127.0.0.1:59999" in models["outage-probe"]["litellm_params"]["api_base"]
    assert {"outage-probe": ["mock-echo"]} in cfg["litellm_settings"]["fallbacks"]

    captured: List[Dict[str, Any]] = []

    async def mock_langfuse_handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"successes": [], "errors": []})

    async def run_sim():
        logger = LangfuseV2DirectLogger(transport=httpx.MockTransport(mock_langfuse_handler))
        logger.host = "http://mock-langfuse"
        logger.public_key = "pk-test"
        logger.secret_key = "sk-test"
        try:
            req = httpx.Request("POST", "http://127.0.0.1:59999/v1/chat/completions")
            # Primary unreachable -> failure traced, fallback mock-echo serves OK -> success traced
            try:
                raise APIConnectionError(request=req)
            except APIConnectionError as exc:
                await logger.async_log_failure_event(
                    kwargs={"model": "outage-probe", "user": "team-sre-prod", "exception": exc},
                    response_obj=None,
                    start_time=time.time(),
                    end_time=time.time(),
                )
                fallback_resp = SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="OK"))],
                    usage=SimpleNamespace(prompt_tokens=4, completion_tokens=1, total_tokens=5),
                )
                await logger.async_log_success_event(
                    kwargs={
                        "model": "mock-echo",
                        "user": "team-sre-prod",
                        "messages": [{"role": "user", "content": "Ping"}],
                        "litellm_params": {
                            "metadata": {"trace_name": "a5-outage-fallback", "tags": ["a5-failure-mode", "fallback"]}
                        },
                    },
                    response_obj=fallback_resp,
                    start_time=time.time(),
                    end_time=time.time(),
                )
            await logger.flush(timeout=2.0)
        finally:
            await logger.aclose()

    asyncio.run(run_sim())
    assert len(captured) == 2
    assert "blocked-or-failed-outage-probe" in captured[0]["batch"][0]["body"]["name"]
    assert captured[1]["batch"][0]["body"]["output"] == "OK"


@pytest.mark.live
def test_a5_scenario_7_provider_outage_fallback_live():
    """Scenario 7 (live gateway): unreachable outage-probe falls back to mock-echo and traces to Langfuse."""
    master_key = os.getenv("LITELLM_MASTER_KEY")
    pk = os.getenv("LANGFUSE_PUBLIC_KEY")
    sk = os.getenv("LANGFUSE_SECRET_KEY")
    if not master_key or not pk or not sk:
        pytest.skip("Missing LITELLM_MASTER_KEY or Langfuse credentials in .env")

    client = OpenAI(base_url="http://127.0.0.1:4000/v1", api_key=master_key, max_retries=0, timeout=15.0)
    marker = f"a5-outage-{int(time.time())}"
    resp = client.chat.completions.create(
        model="outage-probe",
        messages=[{"role": "user", "content": f"Outage probe {marker}"}],
        max_tokens=8,
        extra_body={"metadata": {"trace_name": "a5-outage-fallback", "tags": ["a5-failure-mode", "fallback"]}},
    )
    assert resp.choices[0].message.content == "OK"

    time.sleep(2.0)
    lf_resp = httpx.get(
        "http://127.0.0.1:3000/api/public/traces?limit=25",
        auth=(pk, sk),
        timeout=10.0,
    )
    lf_resp.raise_for_status()
    traces = lf_resp.json().get("data", [])
    assert any(marker in json.dumps(t) for t in traces), "Expected outage-fallback trace in Langfuse"


def test_a5_scenario_8_concurrent_approvals_single_use_cas():
    """Scenario 8: Two concurrent approvals race on same thread -> 1 executes, 1 gets conflict error."""
    redis_mem = TTLMemoryRedis()
    traces: List[Dict[str, Any]] = []
    graph = build_triage_graph(
        client=_FakeOpenAIClient(_happy_handler),
        key_team_map={"sk-fake-sre": "team-sre-prod"},
        redis_client=redis_mem,
        trace_sink=traces.append,
    )
    cfg = {"configurable": {"thread_id": "concurrent-approval-1"}}

    paused = graph.invoke(
        {"incident_alert": "P1: payment-worker OOMKilled in prod-core"},
        config=cfg,
    )
    assert graph.get_state(cfg).next == ("execute_remediation",)
    token = paused.get("approval_token", "")
    assert token
    assert isinstance(graph.approval_store, ApprovalTokenStore)

    barrier = threading.Barrier(2)
    results: List[Dict[str, Any]] = []
    lock = threading.Lock()

    def worker():
        barrier.wait(timeout=5.0)
        out = submit_approval(
            graph,
            thread_id="concurrent-approval-1",
            approval_token=token,
            approved=True,
        )
        with lock:
            results.append(out)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert len(results) == 2
    executed_runs = [r for r in results if r.get("remediation_executed") is True]
    conflict_runs = [r for r in results if r.get("approval_conflict") is True]

    assert len(executed_runs) == 1
    assert len(conflict_runs) == 1
    assert "CONFLICT" in conflict_runs[0]["remediation_status"]

    conflict_traces = [t for t in traces if "approval-conflict" in t.get("tags", [])]
    assert len(conflict_traces) == 1
