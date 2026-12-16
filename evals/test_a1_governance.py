import json
import time
from pathlib import Path

import pytest
from openai import APIStatusError, OpenAI, RateLimitError

KEYS_FILE = Path("gateway/.issued_keys.json")


@pytest.fixture(scope="module")
def issued_keys():
    if not KEYS_FILE.exists():
        pytest.skip("gateway/.issued_keys.json missing; run gateway/setup_governance.py first")
    return json.loads(KEYS_FILE.read_text())


def make_client(keys: dict, key_alias: str, max_retries: int = 0) -> OpenAI:
    return OpenAI(
        base_url="http://127.0.0.1:4000/v1",
        api_key=keys[key_alias],
        max_retries=max_retries,  # Disable hidden SDK backoff so gateway 429s surface immediately
    )


def test_prod_team_can_access_both_tiers(issued_keys):
    client = make_client(issued_keys, "team-sre-prod")
    for model in ["triage-small", "worker-large"]:
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "Say OK"}],
            max_tokens=16,
        )
        assert resp.choices[0].message.content


def test_sandbox_team_blocked_from_large_model(issued_keys):
    client = make_client(issued_keys, "team-sandbox-tight")
    with pytest.raises(APIStatusError) as exc:
        client.chat.completions.create(
            model="worker-large",
            messages=[{"role": "user", "content": "Say OK"}],
            max_tokens=16,
        )
    assert exc.value.status_code in (400, 401, 403)


def test_sandbox_team_rpm_rate_limit_enforced(issued_keys):
    client = make_client(issued_keys, "team-sandbox-tight")
    with pytest.raises(RateLimitError) as exc:
        for _ in range(5):
            client.chat.completions.create(
                model="triage-small",
                messages=[{"role": "user", "content": "Ping"}],
                max_tokens=8,
            )
            time.sleep(0.1)
    assert exc.value.status_code == 429


def test_budget_capped_team_enforces_hard_budget_cutoff(issued_keys):
    if "team-budget-capped" not in issued_keys:
        pytest.skip("team-budget-capped not provisioned; re-run gateway/setup_governance.py")
    client = make_client(issued_keys, "team-budget-capped")
    with pytest.raises(APIStatusError) as exc:
        for _ in range(4):
            client.chat.completions.create(
                model="triage-small",
                messages=[{"role": "user", "content": "Say OK"}],
                max_tokens=16,
            )
            time.sleep(0.5)
    assert exc.value.status_code in (400, 422)
    assert "budget_exceeded" in str(exc.value).lower() or "budget" in str(exc.value).lower()
