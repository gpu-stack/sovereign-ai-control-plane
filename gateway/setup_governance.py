"""Idempotent virtual key provisioning for multi-team LiteLLM governance."""

import argparse
import json
import os
from pathlib import Path
from typing import Any, Dict

import httpx
from dotenv import load_dotenv

load_dotenv()

BASE_URL = "http://localhost:4000"
KEYS_FILE = Path("gateway/.issued_keys.json")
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
        "tpm_limit": 20000,
        "metadata": {"team": "sre-prod", "cost_center": "CC-101", "clearance": "confidential"},
    },
    {
        "key_alias": "team-sandbox-tight",
        "models": ["triage-small"],  # Intentionally blocked from worker-large
        "max_budget": 0.05,
        "rpm_limit": 2,              # Tight RPM to verify 429 rate-limit enforcement
        "tpm_limit": 2000,
        "metadata": {"team": "sandbox", "cost_center": "CC-999", "clearance": "public"},
    },
    {
        "key_alias": "team-budget-capped",
        "models": ["triage-small"],
        "max_budget": 0.000001,      # Micro-budget with high RPM to isolate 400 budget enforcement
        "rpm_limit": 60,
        "tpm_limit": 5000,
        "metadata": {"team": "budget-test", "cost_center": "CC-998", "clearance": "public"},
    },
]


def _load_existing_keys() -> Dict[str, str]:
    if KEYS_FILE.exists():
        try:
            return json.loads(KEYS_FILE.read_text())
        except Exception:
            return {}
    return {}


def provision(*, rotate: bool = False) -> None:
    saved_keys = {} if rotate else _load_existing_keys()
    target_aliases = {t["key_alias"] for t in TEAMS}

    with httpx.Client(base_url=BASE_URL, headers=HEADERS, timeout=15.0) as client:
        existing_hashes = client.get("/key/list").json().get("keys", [])
        alias_to_hash: Dict[str, str] = {}
        for k in existing_hashes:
            info = client.get(f"/key/info?key={k}").json().get("info", {})
            alias = info.get("key_alias")
            if alias in target_aliases:
                alias_to_hash[alias] = k

        issued: Dict[str, str] = {}
        for cfg in TEAMS:
            alias = cfg["key_alias"]
            existing_token = saved_keys.get(alias)
            if not rotate and existing_token and alias in alias_to_hash:
                # Update existing key limits/models in place without breaking active clients.
                update_payload: Dict[str, Any] = {**cfg, "key": existing_token}
                resp = client.post("/key/update", json=update_payload)
                if resp.status_code == 200:
                    issued[alias] = existing_token
                    print(
                        f"Updated [{alias}]: models={cfg['models']}, "
                        f"rpm={cfg['rpm_limit']}, tpm={cfg['tpm_limit']}, budget=${cfg['max_budget']}"
                    )
                    continue

            if alias in alias_to_hash:
                client.post("/key/delete", json={"keys": [alias_to_hash[alias]]})

            resp = client.post("/key/generate", json=cfg)
            resp.raise_for_status()
            issued[alias] = resp.json()["key"]
            print(
                f"Issued  [{alias}]: models={cfg['models']}, "
                f"rpm={cfg['rpm_limit']}, tpm={cfg['tpm_limit']}, budget=${cfg['max_budget']}"
            )

    KEYS_FILE.write_text(json.dumps(issued, indent=2) + "\n")
    KEYS_FILE.chmod(0o600)
    print(f"\nSaved virtual keys to {KEYS_FILE} (git-ignored, mode 0600).")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Provision LiteLLM team virtual keys.")
    parser.add_argument("--rotate", action="store_true", help="Delete and re-issue all keys.")
    args = parser.parse_args()
    provision(rotate=args.rotate)
