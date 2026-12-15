import os
import json
import httpx
from dotenv import load_dotenv

load_dotenv()

BASE_URL = "http://localhost:4000"
HEADERS = {
    "Authorization": f"Bearer {os.environ['LITELLM_MASTER_KEY']}",
    "Content-Type": "application/json",
}

TEAMS = [
    {
        "key_alias": "team-sre-prod",
        "models": ["triage-small", "worker-large"],
        "max_budget": 5.0,
        "rpm_limit": 20,
        "metadata": {"team": "sre-prod", "cost_center": "CC-101", "clearance": "confidential"},
    },
    {
        "key_alias": "team-sandbox-tight",
        "models": ["triage-small"],  # Intentionally blocked from worker-large
        "max_budget": 0.000001,      # Tiny budget to verify hard cutoff once spend registers
        "rpm_limit": 2,              # Tight RPM to verify 429 rate-limit enforcement
        "metadata": {"team": "sandbox", "cost_center": "CC-999", "clearance": "public"},
    },
]

def provision():
    with httpx.Client(base_url=BASE_URL, headers=HEADERS, timeout=15.0) as client:
        # Clean up existing keys with same aliases if re-running
        existing = client.get("/key/list").json().get("keys", [])
        for k in existing:
            info = client.get(f"/key/info?key={k}").json().get("info", {})
            if info.get("key_alias") in {t["key_alias"] for t in TEAMS}:
                client.post("/key/delete", json={"keys": [k]})

        issued = {}
        for cfg in TEAMS:
            resp = client.post("/key/generate", json=cfg)
            resp.raise_for_status()
            data = resp.json()
            issued[cfg["key_alias"]] = data["key"]
            print(f"Issued [{cfg['key_alias']}]: models={cfg['models']}, rpm={cfg['rpm_limit']}, budget=${cfg['max_budget']}")

    with open("gateway/.issued_keys.json", "w") as f:
        json.dump(issued, f, indent=2)
    print("\nSaved virtual keys to gateway/.issued_keys.json (git-ignored).")

if __name__ == "__main__":
    provision()
