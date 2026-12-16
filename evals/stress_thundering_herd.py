import argparse
import asyncio
from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import subprocess
import time

from dotenv import load_dotenv
import httpx

load_dotenv()

BASE_URL = "http://127.0.0.1:4000"
MASTER_KEY = os.environ["LITELLM_MASTER_KEY"]


def percentile(data, p):
    if not data:
        return 0.0
    s = sorted(data)
    k = (len(s) - 1) * (p / 100.0)
    f = int(k)
    c = min(f + 1, len(s) - 1)
    return s[f] + (s[c] - s[f]) * (k - f)


def _get_git_commit() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], text=True).strip()
    except Exception:
        return "unknown"


def _get_hardware_info() -> dict:
    info = {
        "os": platform.platform(),
        "arch": platform.machine(),
        "cpu_count": os.cpu_count(),
    }
    try:
        brand = subprocess.check_output(["sysctl", "-n", "machdep.cpu.brand_string"], text=True).strip()
        mem_bytes = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True).strip())
        info["cpu_model"] = brand
        info["memory_gb"] = round(mem_bytes / (1024**3), 1)
    except Exception:
        pass
    return info


async def setup_herd_key(client: httpx.AsyncClient) -> str:
    headers = {"Authorization": f"Bearer {MASTER_KEY}", "Content-Type": "application/json"}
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


async def run_wave(client: httpx.AsyncClient, label: str, api_key: str, model: str, concurrency: int) -> dict:
    print(f"\n=== {label} (Simultaneous Burst = {concurrency}) ===")
    t_start = time.perf_counter()
    results = await asyncio.gather(*[fire_one(client, api_key, model, i) for i in range(concurrency)])
    wall_s = time.perf_counter() - t_start

    counts = Counter(code for code, _ in results)
    ok_lat = [ms for code, ms in results if code == 200]
    shed_lat = [ms for code, ms in results if code == 429]
    all_lat = [ms for _, ms in results]
    throughput_rps = concurrency / wall_s

    print(f"Wall Time      : {wall_s:.2f}s | Effective Throughput: {throughput_rps:.1f} req/s")
    print(f"Status Breakdown: {dict(counts)}")
    if ok_lat:
        print(
            f"200 OK Latency : P50={percentile(ok_lat, 50):.1f}ms | "
            f"P95={percentile(ok_lat, 95):.1f}ms | Max={max(ok_lat):.1f}ms"
        )
    if shed_lat:
        print(
            f"429 Shed Latency: P50={percentile(shed_lat, 50):.1f}ms | "
            f"P95={percentile(shed_lat, 95):.1f}ms (Fast Fail!)"
        )
    print(
        f"Overall Latency: P50={percentile(all_lat, 50):.1f}ms | "
        f"P95={percentile(all_lat, 95):.1f}ms | P99={percentile(all_lat, 99):.1f}ms"
    )

    return {
        "label": label,
        "model": model,
        "concurrency": concurrency,
        "wall_s": round(wall_s, 3),
        "throughput_rps": round(throughput_rps, 1),
        "status_counts": {str(k): v for k, v in counts.items()},
        "ok_latency_ms": {
            "p50": round(percentile(ok_lat, 50), 1),
            "p95": round(percentile(ok_lat, 95), 1),
            "max": round(max(ok_lat), 1),
        }
        if ok_lat
        else None,
        "shed_latency_ms": {
            "p50": round(percentile(shed_lat, 50), 1),
            "p95": round(percentile(shed_lat, 95), 1),
        }
        if shed_lat
        else None,
        "overall_latency_ms": {
            "p50": round(percentile(all_lat, 50), 1),
            "p95": round(percentile(all_lat, 95), 1),
            "p99": round(percentile(all_lat, 99), 1),
        },
    }


async def main(json_out: str = ""):
    limits = httpx.Limits(max_connections=300, max_keepalive_connections=150)
    waves = []
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=20.0, limits=limits) as client:
        herd_key = await setup_herd_key(client)

        waves.append(
            await run_wave(
                client,
                "Wave 1: Admission Control & Load Shedding (Limit: 3 parallel / 12 RPM)",
                herd_key,
                "mock-echo",
                concurrency=25,
            )
        )

        for burst in [50, 150]:
            waves.append(
                await run_wave(
                    client,
                    "Wave 2: Single-Container Gateway Saturation Probe",
                    MASTER_KEY,
                    "mock-echo",
                    concurrency=burst,
                )
            )

    if json_out:
        out_path = Path(json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "date": datetime.now(timezone.utc).isoformat(),
            "git_commit": _get_git_commit(),
            "hardware": _get_hardware_info(),
            "results": waves,
        }
        out_path.write_text(json.dumps(payload, indent=2) + "\n")
        print(f"\nSaved raw JSON results to {out_path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run LiteLLM gateway thundering-herd and saturation stress test.")
    parser.add_argument("--json-out", default="", help="Optional path to save raw JSON results.")
    args = parser.parse_args()
    asyncio.run(main(json_out=args.json_out))
