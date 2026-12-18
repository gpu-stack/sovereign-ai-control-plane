PY := .venv/bin/python

.PHONY: setup up down smoke governance test-unit test-live test-failure-modes stress lint

setup:
	python3 -m venv .venv
	$(PY) -m pip install -r requirements.txt

up:
	docker compose up -d --wait

down:
	docker compose down

smoke:
	$(PY) gateway/smoke_test.py

governance:
	$(PY) gateway/setup_governance.py

test-unit:
	$(PY) -m pytest -v evals/test_unit_guardrail.py evals/test_unit_langfuse_logger.py
	$(PY) -m pytest -v evals/test_a4_triage_agent.py -k "offline"

test-live:
	$(PY) -m pytest -v -s evals/test_a1_governance.py evals/test_a2_guardrails.py evals/test_a3_cache_and_routing.py evals/test_a4_triage_agent.py

test-failure-modes:
	$(PY) -m pytest -v -s evals/test_a5_failure_modes.py

stress:
	$(PY) evals/stress_thundering_herd.py

lint:
	$(PY) -m pip install -q ruff && $(PY) -m ruff check . --select E9,F
