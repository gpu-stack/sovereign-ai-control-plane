import asyncio
import json
import os
import statistics
import time
from collections import Counter
import httpx
from dotenv import load_dotenv

load_dotenv()

BASE_URL = "http://localhost:4000"
MASTER_KEY = os.environ["LITELLM_MASTER_KEY"]

with open("gateway/.issued_keys.json") as f:
    KEYS = json.load(f)

def percentile(data, p):
    if not data:
        return 0.0
    s = sorted(data)
    k = (len(s) - 1) * (p / 100.0)
    f = int(k)
    c = min(f + 1, len(s) - 1)
    return s[f] + (s[c] - s[f]) * (k - f)

async def setup_herd_key(client: httpx.AsyncClient) -> str:
    headers = {"Authorization": f"Bearer {MASTER_KEY}", "Content-Type": "application/json"}
    # Clean up old stress key if present
    existing = (await client.get("/key/list", headers=headers)).json().get("keys", [])
    for k in existing:
        info = (await client.get(f"/key/info?key={k}", headers=headers)).json().get("info", {})
        if info.get("key_alias") == "team-stress-herd":
            await client.post("/key/delete", headers=headers, json={"keys": [k]})

    resp = await client.post(
        "/key/generate",
        headers=headers,
        json={
            "key_alias": "team-stress-herd",
            "models": ["mock-echo", "triage-small"],
            "rpm_limit": 12,
            "max_parallel_requests": 3,
        },
    )
    resp.raise_for_status()
    return resp.json()["key"]

async def fire_one(client: httpx.AsyncClient, api_key: str, model: str, idx: int):
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": f"Alert #{idx}: Pod worker-01 memory at 88%."}],
        "max_tokens": 16,
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    t0 = time.perf_counter()
    try:
        r = await client.post("/v1/chat/completions", headers=headers, json=payload)
        ms = (time.perf_counter() - t0) * 1000.0
        return r.status_code, ms
    except Exception:
        ms = (time.perf_counter() - t0) * 1000.0
        return "CONN_ERR", ms

async def run_wave(client: httpx.AsyncClient, label: str, api_key: str, model: str, concurrency: int):
    print(f"\n=== {label} (Simultaneous Burst = {concurrency}) ===")
    t_start = time.perf_counter()
    results = await asyncio.gather(*[fire_one(client, api_key, model, i) for i in range(concurrency)])
    wall_s = time.perf_counter() - t_start

    counts = Counter(code for code, _ in results)
    ok_lat = [ms for code, ms in results if code == 200]
    shed_lat = [ms for code, ms in results if code == 429]
    all_lat = [ms for _, ms in results]

    print(f"Wall Time      : {wall_s:.2f}s | Effective Throughput: {concurrency / wall_s:.1f} req/s")
    print(f"Status Breakdown: {dict(counts)}")
    if ok_lat:
        print(f"200 OK Latency : P50={percentile(ok_lat, 50):.1f}ms | P95={percentile(ok_lat, 95):.1f}ms | Max={max(ok_lat):.1f}ms")
    if shed_lat:
        print(f"429 Shed Latency: P50={percentile(shed_lat, 50):.1f}ms | P95={percentile(shed_lat, 95):.1f}ms (Fast Fail!)")
    print(f"Overall Latency: P50={percentile(all_lat, 50):.1f}ms | P95={percentile(all_lat, 95):.1f}ms | P99={percentile(all_lat, 99):.1f}ms")

async def main():
    limits = httpx.Limits(max_connections=300, max_keepalive_connections=150)
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=20.0, limits=limits) as client:
        herd_key = await setup_herd_key(client)

        # Wave 1: Test admission control & load shedding (25 concurrent vs 3 parallel / 12 RPM limit)
        await run_wave(
            client,
            "Wave 1: Admission Control & Load Shedding (Limit: 3 parallel / 12 RPM)",
            herd_key,
            "mock-echo",
            concurrency=25,
        )

        # Wave 2 & 3: Find single-container proxy CPU/event-loop threshold on MacBook Air
        for burst in [50, 150]:
            await run_wave(
                client,
                f"Wave 2: Single-Container Gateway Saturation Probe",
                MASTER_KEY,
                "mock-echo",
                concurrency=burst,
            )

if __name__ == "__main__":
    asyncio.run(main())
