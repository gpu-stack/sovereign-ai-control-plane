"""Offline unit and live integration tests for Workstream A4 Triage Agent."""

import json
import os
import random
import time
from types import SimpleNamespace
from typing import Any, Dict, List

import httpx
from openai import APIConnectionError, BadRequestError, RateLimitError
from pydantic import ValidationError
import pytest
import redis
from dotenv import load_dotenv

from agents.redis_store import PlainRedisSaver, TTLMemoryRedis
from agents.triage_agent import (
    DEFAULT_GATEWAY_URL,
    KEYS_FILE,
    MUTATING_ACTIONS,
    RCA_MODEL,
    TRIAGE_MODEL,
    build_gateway_client,
    build_triage_graph,
    call_with_backoff_jitter,
    check_pod_health,
    fetch_service_logs,
    query_prometheus_metrics,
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
    def __init__(self, handler, *, api_key: str = ""):
        self.api_key = api_key
        self.chat = SimpleNamespace(completions=_FakeCompletions(handler))


def _happy_path_handler(kwargs: Dict[str, Any]) -> str:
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
            "proposed_action": "restart_deployment",
        }
    )


def test_agent_step_cap_enforced_offline():
    """Runaway tool-calling loop must halt cleanly at step_count == 5 with loop_capped=True."""

    def runaway_handler(kwargs: Dict[str, Any]) -> str:
        return json.dumps(
            {
                "severity": "P1",
                "service": "payment-worker",
                "planned_probes": ["check_pod_health"],
                "needs_more_probes": True,
            }
        )

    fake_client = _FakeOpenAIClient(runaway_handler, api_key="sk-fake-sre")
    graph = build_triage_graph(
        client=fake_client,
        key_team_map={"sk-fake-sre": "team-sre-prod"},
        use_in_memory_redis=True,
        max_steps=5,
    )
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

    fake_client = _FakeOpenAIClient(deterministic_handler, api_key="sk-fake-sre")
    graph = build_triage_graph(
        client=fake_client,
        key_team_map={"sk-fake-sre": "team-sre-prod"},
        use_in_memory_redis=True,
    )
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

    graph.update_state(config, {"approved": False})
    final = graph.invoke(None, config=config)

    assert final["remediation_executed"] is False
    assert "ABORTED" in final["remediation_status"]
    assert graph.get_state(config).next == ()


def test_agent_idempotency_duplicate_event_suppressed_offline():
    """Structured fingerprint + team key + pre-interrupt check + TTL-from-first-claim boundary."""
    now = [299.0]
    redis_mem = TTLMemoryRedis(clock=lambda: now[0])
    fake_client = _FakeOpenAIClient(_happy_path_handler, api_key="sk-fake-sre")
    graph = build_triage_graph(
        client=fake_client,
        key_team_map={"sk-fake-sre": "team-sre-prod"},
        redis_client=redis_mem,
        idempotency_ttl_seconds=300,
    )

    # First delivery at t=299s -> pauses at HITL, approved -> claims key with EX=300 (expires at 599s)
    cfg_1 = {"configurable": {"thread_id": "idemp-run-1"}}
    graph.invoke(
        {
            "incident_alert": "2026-12-18T09:04:59Z P1: payment-worker OOMKilled in prod-core (ts=1766048699)",
            "alert_source": "alertmanager",
            "namespace": "prod-core",
        },
        config=cfg_1,
    )
    graph.update_state(cfg_1, {"approved": True})
    res_1 = graph.invoke(None, config=cfg_1)
    assert res_1["remediation_executed"] is True
    assert res_1["duplicate_suppressed"] is False
    assert res_1["idempotency_key"].startswith("a4:idemp:team-sre-prod:alertmanager:")

    # Boundary case + volatile timestamps: at t=301s (crosses 300s mark, 2s after first claim)
    # with different timestamp in alert text -> must skip BEFORE approval interrupt
    now[0] = 301.0
    cfg_2 = {"configurable": {"thread_id": "idemp-run-2"}}
    res_2 = graph.invoke(
        {
            "incident_alert": "2026-12-18T09:05:01Z P1: payment-worker OOMKilled in prod-core (ts=1766048701)",
            "alert_source": "alertmanager",
            "namespace": "prod-core",
        },
        config=cfg_2,
    )
    assert res_2["idempotency_key"] == res_1["idempotency_key"]
    assert graph.get_state(cfg_2).next == ()
    assert res_2["remediation_executed"] is False
    assert res_2["duplicate_suppressed"] is True
    assert "SKIPPED_DUPLICATE" in res_2["remediation_status"]

    # Team isolation in key: another team derives a different idempotency key
    other_graph = build_triage_graph(
        client=_FakeOpenAIClient(_happy_path_handler, api_key="sk-fake-sandbox"),
        key_team_map={"sk-fake-sandbox": "team-sandbox-tight"},
        redis_client=redis_mem,
        idempotency_ttl_seconds=300,
    )
    cfg_other = {"configurable": {"thread_id": "idemp-other-team"}}
    other_paused = other_graph.invoke(
        {
            "incident_alert": "2026-12-18T09:05:01Z P1: payment-worker OOMKilled in prod-core (ts=1766048701)",
            "alert_source": "alertmanager",
            "namespace": "prod-core",
        },
        config=cfg_other,
    )
    assert other_paused["idempotency_key"] != res_1["idempotency_key"]
    assert other_paused["idempotency_key"].startswith("a4:idemp:team-sandbox-tight:alertmanager:")

    # After TTL expires from first claim (299 + 300 = 599 -> test at 600s) -> new execution allowed
    now[0] = 600.0
    cfg_3 = {"configurable": {"thread_id": "idemp-run-3"}}
    graph.invoke(
        {
            "incident_alert": "2026-12-18T09:10:00Z P1: payment-worker OOMKilled in prod-core (ts=1766049000)",
            "alert_source": "alertmanager",
            "namespace": "prod-core",
        },
        config=cfg_3,
    )
    assert graph.get_state(cfg_3).next == ("execute_remediation",)
    graph.update_state(cfg_3, {"approved": True})
    res_3 = graph.invoke(None, config=cfg_3)
    assert res_3["remediation_executed"] is True


def test_agent_backoff_jitter_seedable_offline():
    """Gateway retries must use exponential backoff + seedable jitter on transient errors only."""
    req = httpx.Request("POST", "http://localhost:4000/v1/chat/completions")
    resp_429 = httpx.Response(429, request=req)
    resp_400 = httpx.Response(400, request=req)

    def run_seeded(seed: int) -> List[float]:
        attempts = [0]
        delays: List[float] = []

        def flaky():
            attempts[0] += 1
            if attempts[0] < 3:
                raise RateLimitError("rate limited", response=resp_429, body=None)
            return "ok"

        out = call_with_backoff_jitter(
            flaky,
            max_attempts=3,
            base_delay=0.2,
            max_delay=2.0,
            rng=random.Random(seed),
            sleep_fn=delays.append,
        )
        assert out == "ok"
        return delays

    d1 = run_seeded(12345)
    d2 = run_seeded(12345)
    d3 = run_seeded(54321)
    assert d1 == d2
    assert d1 != d3
    assert len(d1) == 2
    assert 0.10 <= d1[0] < 0.20
    assert 0.20 <= d1[1] < 0.40
    assert 0.10 <= d3[0] < 0.20
    assert 0.20 <= d3[1] < 0.40

    # Non-transient guardrail block (400) must fail fast with zero retries
    non_transient_delays: List[float] = []
    with pytest.raises(BadRequestError):
        call_with_backoff_jitter(
            lambda: (_ for _ in ()).throw(
                BadRequestError("[SovereignGuardrail] blocked", response=resp_400, body=None)
            ),
            max_attempts=3,
            sleep_fn=non_transient_delays.append,
        )
    assert non_transient_delays == []

    # End-to-end inside graph node when gateway transiently drops connection
    calls = [0]

    def flaky_graph_handler(kwargs: Dict[str, Any]) -> str:
        calls[0] += 1
        if kwargs["model"] == TRIAGE_MODEL and calls[0] == 1:
            raise APIConnectionError(request=req)
        return _happy_path_handler(kwargs)

    graph_delays: List[float] = []
    graph = build_triage_graph(
        client=_FakeOpenAIClient(flaky_graph_handler, api_key="sk-fake-sre"),
        key_team_map={"sk-fake-sre": "team-sre-prod"},
        use_in_memory_redis=True,
        max_retries=3,
        base_retry_delay=0.2,
        rng=random.Random(99),
        sleep_fn=graph_delays.append,
    )
    paused = graph.invoke(
        {"incident_alert": "P1: payment-worker timeout"},
        config={"configurable": {"thread_id": "retry-graph-1"}},
    )
    assert len(graph_delays) == 1
    assert paused["severity"] == "P1"


def test_agent_per_tool_auth_denial_traced_offline():
    """Denied probe and mutation calls must return structured error and emit Langfuse denial trace."""
    captured_traces: List[Dict[str, Any]] = []
    fake_client = _FakeOpenAIClient(_happy_path_handler, api_key="sk-fake-sandbox")
    graph = build_triage_graph(
        client=fake_client,
        key_team_map={"sk-fake-sandbox": "team-sandbox-tight"},
        use_in_memory_redis=True,
        trace_sink=captured_traces.append,
    )
    cfg = {"configurable": {"thread_id": "policy-deny-1"}}

    paused = graph.invoke(
        {
            "incident_alert": "P1: payment-worker alert in sandbox",
            "namespace": "sandbox",
        },
        config=cfg,
    )

    probes = paused["probe_results"]
    assert "pods" in probes["check_pod_health"]
    assert probes["fetch_service_logs"]["error"] == "TOOL_ACCESS_DENIED"
    assert probes["query_prometheus_metrics"]["error"] == "TOOL_ACCESS_DENIED"

    graph.update_state(cfg, {"approved": True})
    final = graph.invoke(None, config=cfg)

    assert final["remediation_executed"] is False
    assert "TOOL_ACCESS_DENIED" in final["remediation_status"]
    assert len(final["policy_denials"]) == 3
    assert len(captured_traces) == 3
    assert all("tool-policy-denied" in t["tags"] for t in captured_traces)
    assert all(t["user"] == "team-sandbox-tight" for t in captured_traces)


def test_agent_tool_argument_validation_offline():
    """Strict schemas must reject shell/SQL injection and non-allowlisted services/namespaces."""
    with pytest.raises(ValidationError):
        check_pod_health("payment-worker; rm -rf /")
    with pytest.raises(ValidationError):
        fetch_service_logs("unknown-service")
    with pytest.raises(ValidationError):
        query_prometheus_metrics("payment-worker", namespace="kube-system")

    captured_traces: List[Dict[str, Any]] = []

    def injected_service_handler(kwargs: Dict[str, Any]) -> str:
        if kwargs["model"] == TRIAGE_MODEL:
            return json.dumps(
                {
                    "severity": "P1",
                    "service": "payment-worker; DROP TABLE users;--",
                    "planned_probes": ["check_pod_health"],
                    "needs_more_probes": False,
                }
            )
        return json.dumps({"rca_summary": "Bad input", "proposed_action": "restart_deployment"})

    graph = build_triage_graph(
        client=_FakeOpenAIClient(injected_service_handler, api_key="sk-fake-sre"),
        key_team_map={"sk-fake-sre": "team-sre-prod"},
        use_in_memory_redis=True,
        trace_sink=captured_traces.append,
    )
    cfg = {"configurable": {"thread_id": "arg-validation-1"}}
    paused = graph.invoke(
        {"incident_alert": "Alert on injected service"},
        config=cfg,
    )
    assert paused["probe_results"]["check_pod_health"]["error"] == "INVALID_TOOL_ARGUMENTS"

    graph.update_state(cfg, {"approved": True})
    final = graph.invoke(None, config=cfg)
    assert final["remediation_executed"] is False
    assert "INVALID_TOOL_ARGUMENTS" in final["remediation_status"]
    assert len(captured_traces) == 2


def test_agent_durable_redis_state_and_ttl_offline():
    """PlainRedisSaver must resume across graph rebuilds and expire checkpoints after TTL."""
    now = [5000.0]
    redis_mem = TTLMemoryRedis(clock=lambda: now[0])

    # 1. Pause on graph instance 1
    fake_client = _FakeOpenAIClient(_happy_path_handler, api_key="sk-fake-sre")
    graph_1 = build_triage_graph(
        client=fake_client,
        key_team_map={"sk-fake-sre": "team-sre-prod"},
        redis_client=redis_mem,
        checkpoint_ttl_seconds=120,
    )
    cfg_1 = {"configurable": {"thread_id": "durable-thread-1"}}
    graph_1.invoke(
        {"incident_alert": "P1: payment-worker OOMKilled in prod-core"},
        config=cfg_1,
    )

    # 2. Rebuild brand-new graph instance sharing only Redis (simulates process restart)
    graph_2 = build_triage_graph(
        client=fake_client,
        key_team_map={"sk-fake-sre": "team-sre-prod"},
        redis_client=redis_mem,
        checkpoint_ttl_seconds=120,
    )
    snapshot = graph_2.get_state(cfg_1)
    assert snapshot.next == ("execute_remediation",)
    assert snapshot.values["proposed_action"] == "restart_deployment"

    graph_2.update_state(cfg_1, {"approved": True})
    resumed = graph_2.invoke(None, config=cfg_1)
    assert resumed["remediation_executed"] is True

    # 3. Verify TTL expiration evicts paused checkpoint state cleanly
    cfg_2 = {"configurable": {"thread_id": "durable-thread-2"}}
    graph_2.invoke(
        {"incident_alert": "P1: checkout-api OOMKilled in prod-core"},
        config=cfg_2,
    )
    assert graph_2.get_state(cfg_2).next == ("execute_remediation",)
    now[0] += 121.0
    assert graph_2.get_state(cfg_2).values == {}


def test_agent_team_bound_from_key_and_ignores_state_override_offline():
    """Team must bind from the client virtual key at graph construction and ignore state['team']."""
    captured_traces: List[Dict[str, Any]] = []
    fake_client = _FakeOpenAIClient(_happy_path_handler, api_key="sk-fake-sandbox")
    graph = build_triage_graph(
        client=fake_client,
        key_team_map={"sk-fake-sandbox": "team-sandbox-tight"},
        use_in_memory_redis=True,
        trace_sink=captured_traces.append,
    )
    cfg = {"configurable": {"thread_id": "team-bind-override"}}

    paused = graph.invoke(
        {
            "incident_alert": "P1: payment-worker alert",
            "team": "team-sre-prod",  # Client attempts privilege escalation via state
            "namespace": "sandbox",
        },
        config=cfg,
    )
    assert paused["team"] == "team-sandbox-tight"
    assert paused["probe_results"]["fetch_service_logs"]["error"] == "TOOL_ACCESS_DENIED"

    graph.update_state(cfg, {"approved": True})
    final = graph.invoke(None, config=cfg)
    assert final["remediation_executed"] is False
    assert "TOOL_ACCESS_DENIED" in final["remediation_status"]


def test_agent_unknown_or_missing_team_key_denies_all_offline():
    """No DEFAULT_TEAM fallback: unknown or missing client key must deny every tool and mutation."""
    captured_traces: List[Dict[str, Any]] = []
    fake_client = _FakeOpenAIClient(_happy_path_handler, api_key="sk-unrecognized")
    graph = build_triage_graph(
        client=fake_client,
        key_team_map={"sk-fake-sre": "team-sre-prod"},
        use_in_memory_redis=True,
        trace_sink=captured_traces.append,
    )
    cfg = {"configurable": {"thread_id": "team-unknown-deny"}}

    paused = graph.invoke(
        {
            "incident_alert": "P1: payment-worker alert",
            "team": "team-sre-prod",  # Must be ignored
        },
        config=cfg,
    )
    assert not paused["team"]
    assert paused["probe_results"]["check_pod_health"]["error"] == "TOOL_ACCESS_DENIED"

    graph.update_state(cfg, {"approved": True})
    final = graph.invoke(None, config=cfg)
    assert final["remediation_executed"] is False
    assert "TOOL_ACCESS_DENIED" in final["remediation_status"]
    assert len(captured_traces) == 4


def test_agent_defaults_to_real_redis_and_requires_explicit_in_memory_flag_offline():
    """Default graph must wire a real redis.Redis client; TTLMemoryRedis requires use_in_memory_redis=True."""
    fake_client = _FakeOpenAIClient(_happy_path_handler, api_key="sk-fake-sre")

    default_graph = build_triage_graph(
        client=fake_client,
        key_team_map={"sk-fake-sre": "team-sre-prod"},
    )
    assert isinstance(default_graph.checkpointer, PlainRedisSaver)
    assert isinstance(default_graph.checkpointer.client, redis.Redis)

    mem_graph = build_triage_graph(
        client=fake_client,
        key_team_map={"sk-fake-sre": "team-sre-prod"},
        use_in_memory_redis=True,
    )
    assert isinstance(mem_graph.checkpointer, PlainRedisSaver)
    assert isinstance(mem_graph.checkpointer.client, TTLMemoryRedis)


def test_plain_redis_saver_put_uses_pipeline_and_client_has_timeout_offline():
    """PlainRedisSaver.put/put_writes must batch writes via Redis pipeline, and client requires team+timeout."""
    with pytest.raises(TypeError):
        build_gateway_client()  # type: ignore[call-arg]

    gw_client = build_gateway_client(team="team-sre-prod", api_key="sk-fake-sre", timeout=12.5)
    assert gw_client.timeout == 12.5

    class _SpyTTLRedis(TTLMemoryRedis):
        def __init__(self):
            super().__init__()
            self.pipeline_calls = 0

        def pipeline(self):
            self.pipeline_calls += 1
            return super().pipeline()

    spy = _SpyTTLRedis()
    fake_client = _FakeOpenAIClient(_happy_path_handler, api_key="sk-fake-sre")
    graph = build_triage_graph(
        client=fake_client,
        key_team_map={"sk-fake-sre": "team-sre-prod"},
        redis_client=spy,
    )
    graph.invoke(
        {"incident_alert": "P1: payment-worker OOMKilled"},
        config={"configurable": {"thread_id": "pipeline-spy-1"}},
    )
    put_pipelines = spy.pipeline_calls
    assert put_pipelines >= 1

    before_put_writes = spy.pipeline_calls
    graph.checkpointer.put_writes(
        {"configurable": {"thread_id": "pipeline-spy-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-1"}},
        [("channel_a", {"ok": True})],
        task_id="task-1",
    )
    assert spy.pipeline_calls == before_put_writes + 1


def test_agent_missing_service_escalates_to_human_without_default_offline():
    """No recognizable service must escalate to human rather than defaulting to payment-worker."""

    def ambiguous_handler(kwargs: Dict[str, Any]) -> str:
        return json.dumps(
            {
                "severity": "P2",
                "service": "",
                "planned_probes": ["check_pod_health"],
                "needs_more_probes": False,
            }
        )

    graph = build_triage_graph(
        client=_FakeOpenAIClient(ambiguous_handler, api_key="sk-fake-sre"),
        key_team_map={"sk-fake-sre": "team-sre-prod"},
        use_in_memory_redis=True,
    )
    cfg = {"configurable": {"thread_id": "missing-svc-1"}}
    result = graph.invoke(
        {"incident_alert": "Elevated tail latency observed across production cluster."},
        config=cfg,
    )

    assert result["service"] == ""
    assert result["needs_human_escalation"] is True
    assert result["proposed_action"] == "none"
    assert result["remediation_executed"] is False
    assert "ESCALATED_TO_HUMAN" in result["remediation_status"]
    assert RCA_MODEL not in result["models_called"]
    assert graph.get_state(cfg).next == ()


def test_agent_unparseable_rca_proposes_none_offline():
    """Unparseable or unknown RCA output must set proposed_action='none' (no mutating fallback)."""

    def bad_rca_handler(kwargs: Dict[str, Any]) -> str:
        if kwargs["model"] == TRIAGE_MODEL:
            return json.dumps(
                {
                    "severity": "P1",
                    "service": "payment-worker",
                    "planned_probes": ["check_pod_health"],
                    "needs_more_probes": False,
                }
            )
        return "I could not parse the logs into JSON; please check manually."

    graph = build_triage_graph(
        client=_FakeOpenAIClient(bad_rca_handler, api_key="sk-fake-sre"),
        key_team_map={"sk-fake-sre": "team-sre-prod"},
        use_in_memory_redis=True,
    )
    cfg = {"configurable": {"thread_id": "unparseable-rca-1"}}
    result = graph.invoke(
        {"incident_alert": "P1: payment-worker error spike"},
        config=cfg,
    )

    assert result["proposed_action"] == "none"
    assert result["remediation_executed"] is False
    assert graph.get_state(cfg).next == ()


def test_agent_end_to_end_live_gateway_and_hitl_approval():
    """End-to-end P1 incident through LiteLLM gateway -> real Redis -> HITL approval -> Langfuse trace."""
    if not KEYS_FILE.exists():
        pytest.skip("gateway/.issued_keys.json missing; run gateway/setup_governance.py first")

    with pytest.raises(ValueError, match="Direct provider calls are forbidden"):
        validate_gateway_url("https://integrate.api.nvidia.com/v1")

    client = build_gateway_client(team="team-sre-prod", base_url=DEFAULT_GATEWAY_URL)
    assert str(client.base_url).startswith("http://localhost:4000/v1")

    graph = build_triage_graph(client=client)
    assert isinstance(graph.checkpointer, PlainRedisSaver)
    assert isinstance(graph.checkpointer.client, redis.Redis)
    assert graph.checkpointer.client.ping() is True

    thread_id = f"test-a4-live-{int(time.time())}"
    config = {"configurable": {"thread_id": thread_id}}

    alert = (
        "CRITICAL P1: payment-worker in prod-core is in CrashLoopBackOff (6 restarts, OOMKilled), "
        "PgBouncer pool is exhausted, Redis cache GETs are timing out, and P95 latency hit 2450ms "
        "with 18.4% 5xx errors."
    )

    idemp_key = None
    try:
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

        graph.update_state(config, {"approved": True})
        final = graph.invoke(None, config=config)
        idemp_key = final.get("idempotency_key")

        print(f"[A4 Live Resumed] status={final['remediation_status']} | summary={final['final_summary']}")
        assert final["remediation_executed"] is True
        assert final["remediation_status"].startswith("EXECUTED:")
        assert graph.get_state(config).next == ()
    finally:
        graph.checkpointer.delete_thread(thread_id)
        if idemp_key:
            graph.checkpointer.client.delete(idemp_key)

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
