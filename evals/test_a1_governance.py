import json
import time
import pytest
from openai import OpenAI, APIStatusError, RateLimitError

with open("gateway/.issued_keys.json") as f:
    KEYS = json.load(f)

def make_client(key_alias: str, max_retries: int = 0) -> OpenAI:
    return OpenAI(
        base_url="http://localhost:4000/v1",
        api_key=KEYS[key_alias],
        max_retries=max_retries,  # Disable hidden SDK backoff so gateway 429s surface immediately
    )

def test_prod_team_can_access_both_tiers():
    client = make_client("team-sre-prod")
    for model in ["triage-small", "worker-large"]:
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "Say OK"}],
            max_tokens=16,
        )
        assert resp.choices[0].message.content

def test_sandbox_team_blocked_from_large_model():
    client = make_client("team-sandbox-tight")
    with pytest.raises(APIStatusError) as exc:
        client.chat.completions.create(
            model="worker-large",
            messages=[{"role": "user", "content": "Say OK"}],
            max_tokens=16,
        )
    assert exc.value.status_code in (400, 401, 403)

def test_sandbox_team_rate_limit_or_budget_enforced():
    client = make_client("team-sandbox-tight")
    with pytest.raises((RateLimitError, APIStatusError)) as exc:
        # RPM limit is 2 and budget is $1e-06; rapid calls must trigger 429 (rate limit) or 400/429 (budget exceeded)
        for _ in range(5):
            client.chat.completions.create(
                model="triage-small",
                messages=[{"role": "user", "content": "Ping"}],
                max_tokens=8,
            )
            time.sleep(0.2)
    assert exc.value.status_code in (400, 429)
