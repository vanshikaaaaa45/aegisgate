"""Milestone 7 live PostgreSQL + Redis integration tests for Model Evaluation."""

from __future__ import annotations

import os

import pytest

if os.getenv("AEGIS_INTEGRATION") != "1":
    pytest.skip("set AEGIS_INTEGRATION=1 to run", allow_module_level=True)

import redis
from fastapi.testclient import TestClient

from app import main as m
from app.db import ensure_schema, get_db_conn
from tests.integration.test_run2_live_stack import two_stubs  # noqa: F401


@pytest.fixture(autouse=True)
def _clean():
    ensure_schema()
    redis.from_url(os.environ["REDIS_URL"]).flushdb()
    with get_db_conn() as c:
        with c.cursor() as cur:
            cur.execute(
                "TRUNCATE eval_runs, eval_datasets, prompt_template_versions, prompt_templates, "
                "gateway_attempts, budget_reservations, gateway_requests, "
                "guardrail_events, finops_recommendations, admin_audit_logs, "
                "workspace_provider_configs, api_keys, tenants, "
                "workspace_memberships, workspaces, users, revoked_tokens CASCADE"
            )
        c.commit()
    m._repo = m._cache = m._rate_limiter = m._router = m._finops = None


def test_eval_datasets_and_benchmark_runs_live_postgres(two_stubs):
    url1, url2, calls1, calls2 = two_stubs
    calls1.clear()
    calls2.clear()

    with TestClient(m.app) as c:
        reg = c.post(
            "/api/auth/register",
            json={"email": "m7_live@example.com", "password": "StrongPassword123!", "full_name": "M7", "workspace_name": "WS-M7"},
        )
        h = {"Authorization": f"Bearer {reg.json()['access_token']}"}
        c.post("/api/providers/credentials", headers=h, json={"provider": "openai", "api_key": "k2", "base_url": url2, "is_enabled": True})

        ds = c.post(
            "/api/evals/datasets",
            headers=h,
            json={"name": "Live Eval", "cases": [{"prompt": "hello", "expected_output": "from-stub-2"}]},
        )
        assert ds.status_code == 201
        ds_id = ds.json()["id"]

        run = c.post("/api/evals/runs", headers=h, json={"dataset_id": ds_id, "models": ["gpt-4o-mini"]})
        assert run.status_code == 201
        assert run.json()["report"]["models"][0]["quality_score_pct"] == 100.0
        assert len(c.get("/api/evals/runs", headers=h).json()["runs"]) == 1
