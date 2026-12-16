import json
import re
import time
from pathlib import Path

import httpx
import pytest
from openai import OpenAI

KEYS_FILE = Path("gateway/.issued_keys.json")
BASE_URL = "http://127.0.0.1:4000"

WORKLOAD = [
    ("simple", "Classify severity (P1-P4) and component in one line: Pod auth-service-6b9d OOMKilled in prod."),
    ("simple", "Classify severity (P1-P4) and component in one line: Disk usage 82% on /var/log/nginx on web-04."),
    ("simple", "Classify severity (P1-P4) and component in one line: Redis cache hit ratio dropped from 94% to 78%."),
    ("simple", "Classify severity (P1-P4) and component in one line: TLS certificate for api.internal expires in 19 days."),
    ("simple", "Classify severity (P1-P4) and component in one line: Node worker-09 reported transient packet loss 0.4%."),
    ("simple", "Classify severity (P1-P4) and component in one line: Kafka consumer lag reached 12,000 messages on topic audit-events."),
    ("simple", "Classify severity (P1-P4) and component in one line: CronJob nightly-backup completed 6 minutes slower than SLA."),
    ("simple", "Classify severity (P1-P4) and component in one line: HPA scaled checkout-api from 4 to 7 replicas due to CPU 76%."),
    ("complex", "Correlate these 3 cascading failures and write a 3-step safe rollback plan: (1) PgBouncer pool exhausted on primary-db, (2) payment-worker 504 timeouts spiking to 18%, (3) Temporal workflow retries saturating RabbitMQ."),
    ("complex", "Analyze blast radius and data-consistency risk: MinIO erasure-coded pool lost 2 drives during active S3 multipart uploads while Kubernetes nodes cordoned for kernel patching."),
    ("complex", "Design a zero-downtime traffic drain and failover sequence across two availability zones after BGP route flapping caused split-brain DNS resolution on ingress-gateway."),
    ("complex", "Perform root-cause synthesis: LLM gateway P95 latency jumped from 380ms to 2.1s concurrently with Redis eviction spikes and OpenAI SDK retry storms; prioritize mitigations by impact."),
]

COST_PER_1K_TOKENS = {
    "triage-small": 0.15,
    "worker-large": 0.80,
}

COMPLEX_KEYWORDS = re.compile(
    r"\b(correlate|cascading|rollback|blast radius|data-consistency|split-brain|failover|root-cause synthesis|prioritize mitigations)\b",
    re.IGNORECASE,
)


def select_route(prompt: str) -> str:
    if len(prompt) > 140 or COMPLEX_KEYWORDS.search(prompt):
        return "worker-large"
    return "triage-small"


@pytest.fixture(scope="module")
def issued_keys():
    if not KEYS_FILE.exists():
        pytest.skip("gateway/.issued_keys.json missing; run gateway/setup_governance.py first")
    return json.loads(KEYS_FILE.read_text())


def test_redis_cache_hit_and_non_spoofable_tenant_isolation(issued_keys):
    prod_headers = {"Authorization": f"Bearer {issued_keys['team-sre-prod']}", "Content-Type": "application/json"}
    sandbox_headers = {"Authorization": f"Bearer {issued_keys['team-sandbox-tight']}", "Content-Type": "application/json"}

    unique_alert = f"Triage alert [{int(time.time())}]: ingress-nginx 502 spike 4.1% in ap-mumbai-1."
    prod_payload = {
        "model": "triage-small",
        "messages": [{"role": "user", "content": unique_alert}],
        "temperature": 0.0,
        "max_tokens": 32,
    }
    # Adversarial test: sandbox tenant attempts to spoof `user: "team-sre-prod"` to steal cache hit
    spoofed_sandbox_payload = {**prod_payload, "user": "team-sre-prod"}

    with httpx.Client(base_url=BASE_URL, timeout=30.0) as client:
        # 1. Cold call (Cache Miss -> hits NVIDIA upstream)
        t0 = time.perf_counter()
        r1 = client.post("/v1/chat/completions", headers=prod_headers, json=prod_payload)
        miss_ms = (time.perf_counter() - t0) * 1000.0
        assert r1.status_code == 200
        text_1 = r1.json()["choices"][0]["message"]["content"]

        # 2. Repeat identical call for team-sre-prod (Cache Hit from Redis)
        t1 = time.perf_counter()
        r2 = client.post("/v1/chat/completions", headers=prod_headers, json=prod_payload)
        hit_ms = (time.perf_counter() - t1) * 1000.0
        assert r2.status_code == 200
        text_2 = r2.json()["choices"][0]["message"]["content"]
        cache_key_hdr = r2.headers.get("x-litellm-cache-key", "stored-in-redis")

        # 3. Spoofed call from team-sandbox-tight -> Must still miss prod cache & call upstream
        t2 = time.perf_counter()
        r3 = client.post("/v1/chat/completions", headers=sandbox_headers, json=spoofed_sandbox_payload)
        if r3.status_code == 429:
            # Handle residual 1-minute RPM window if test_a1 ran immediately prior
            time.sleep(61.0)
            t2 = time.perf_counter()
            r3 = client.post("/v1/chat/completions", headers=sandbox_headers, json=spoofed_sandbox_payload)
        isolated_ms = (time.perf_counter() - t2) * 1000.0
        assert r3.status_code == 200

    speedup = miss_ms / max(hit_ms, 0.1)
    print(f"\n[Redis Cache] Cold Miss: {miss_ms:.1f}ms -> Warm Hit: {hit_ms:.1f}ms | Speedup: {speedup:.1f}x (cache_key={cache_key_hdr[:16]}...)")
    print(f"[Tenant Isolation] Spoofed sandbox call latency: {isolated_ms:.1f}ms (cache miss verified)")
    assert text_1 == text_2
    assert hit_ms < (miss_ms * 0.25)
    assert isolated_ms > (hit_ms * 2.5)


def test_smart_routing_cost_proxy_reduction(issued_keys):
    client = OpenAI(base_url=f"{BASE_URL}/v1", api_key=issued_keys["team-sre-prod"], max_retries=1)

    baseline_cost = 0.0
    baseline_latencies = []
    routed_cost = 0.0
    routed_latencies = []
    route_counts = {"triage-small": 0, "worker-large": 0}

    for _, prompt in WORKLOAD:
        t0 = time.perf_counter()
        resp_base = client.chat.completions.create(
            model="worker-large",
            messages=[{"role": "user", "content": prompt}],
            temperature=0.0,
            max_tokens=48,
            extra_body={"cache": {"no-cache": True}},
        )
        base_ms = (time.perf_counter() - t0) * 1000.0
        base_tokens = resp_base.usage.total_tokens if resp_base.usage else 60
        baseline_cost += (base_tokens / 1000.0) * COST_PER_1K_TOKENS["worker-large"]
        baseline_latencies.append(base_ms)

        chosen_model = select_route(prompt)
        route_counts[chosen_model] += 1
        t1 = time.perf_counter()
        resp_routed = client.chat.completions.create(
            model=chosen_model,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.0,
            max_tokens=48,
            extra_body={"cache": {"no-cache": True}},
        )
        rt_ms = (time.perf_counter() - t1) * 1000.0
        rt_tokens = resp_routed.usage.total_tokens if resp_routed.usage else 60
        routed_cost += (rt_tokens / 1000.0) * COST_PER_1K_TOKENS[chosen_model]
        routed_latencies.append(rt_ms)

        time.sleep(1.6)

    savings_pct = ((baseline_cost - routed_cost) / baseline_cost) * 100.0
    avg_base_ms = sum(baseline_latencies) / len(baseline_latencies)
    avg_routed_ms = sum(routed_latencies) / len(routed_latencies)

    print(f"\n[Smart Routing Split] {route_counts}")
    print(f"[Cost Proxy] Always-Large: {baseline_cost:.4f} units vs. Smart-Routed: {routed_cost:.4f} units -> Savings: {savings_pct:.1f}%")
    print(f"[Mean Latency] Always-Large: {avg_base_ms:.1f}ms vs. Smart-Routed: {avg_routed_ms:.1f}ms")

    assert savings_pct >= 30.0
