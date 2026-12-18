# AegisGate

**OpenAI-Compatible LLM Gateway & FinOps Control Plane**

- **Live Demo (AWS EC2):** `http://3.25.160.57` *(verified `200 OK` on `/` and `/health`)*
- **GitHub:** `https://github.com/vanshikaaaaa45/aegisgate`

AegisGate sits between client applications and LLM providers (**OpenAI**, **Groq**, and workspace-registered **Ollama** models) behind a unified `POST /v1/chat/completions` API to enforce budgets, route across fallback chains, protect prompts and outputs, trace requests, and govern spend with human-in-the-loop (HITL) FinOps approvals.

---

## Overview & Problem Solved

Teams running multiple LLM models across applications often duplicate rate limiting, retry/fallback logic, secret encryption, PII redaction, and cost tracking in every microservice. **AegisGate** centralizes this into a multi-tenant gateway and FinOps control plane with concurrency-safe PostgreSQL budget reservations, Redis Lua rate limiting/circuit breaking, and telemetry-grounded FinOps optimization.

---

## Architecture

```text
React 18 + Vite Control Plane (Console, Playground, FinOps, Guardrails, Prompts, Evals)
        │
        ▼
Caddy 2.8.4 Reverse Proxy (prod) / Vite Dev Proxy (:5174 -> :8002)
        │
        ▼
FastAPI Gateway & Control Plane (:8002)
  ├─ Data Plane: POST /v1/chat/completions (streaming & non-streaming), GET /v1/models
  │    ├─ SHA-256 Scoped API Keys -> Redis Lua Rate Limiter -> Response Cache
  │    ├─ Postgres Row-Locked Budget Reservation (SELECT ... FOR UPDATE)
  │    └─ ProviderRouter (8 strategies) + SharedCircuitBreaker (Redis Lua)
  ├─ Security: Layered prompt-injection checks, StreamingSanitizer (PII/secret redaction), SSRF guard
  ├─ FinOps Advisor: LangGraph (inspect -> judge -> propose) + 5-tool FastMCP Server
  └─ Crash Recovery: Background sweeper (pg_try_advisory_lock) reconciling stuck streams
        │
        ▼
PostgreSQL 16 (18 SQL migrations)  &  Redis 7 (AOF, rate limits, circuit breakers, cache)
```

---

## How the Core Workflows Work

1. **Gateway Request Lifecycle (`/v1/chat/completions`):**
   - Authenticates the `ag_live_...` key (SHA-256 hash + `"chat:completions"`/`"*"` scope), checks the Redis Lua sliding-window rate limiter, and checks `SemanticCache` (exact-match by default; optional deterministic 256-dim blake2b n-gram similarity).
   - Acquires a row lock (`SELECT daily_budget_usd FROM tenants WHERE id = %s FOR UPDATE`) in `reserve_daily_budget` to verify `spend + reserved + est <= budget` before dispatching upstream.
   - `ProviderRouter` selects candidates across 8 strategies (`explicit`, `weighted`, `task`, `latency`, `cost`, `quality`, `chain`, `auto`), handles SSE streaming with `StreamingSanitizer` and 60s lease extensions, and reconciles token usage & cost in `finally:`.
2. **FinOps Advisor & Atomic HITL Approval:**
   - `FinOpsRunner` runs a 3-node LangGraph workflow (`inspect_telemetry` → `judge_quality` → `propose_policy`) backed by 5 workspace-scoped FastMCP tools (`list_tenants_overview`, `get_tenant_spend`, `get_provider_health`, `get_guardrail_blocks`, `get_cache_stats`).
   - Proposals persist as `awaiting_approval`. Approving runs `approve_recommendation_atomic` (`FOR UPDATE` on recommendation + tenant, stale-state `409` check against `before_policy`, policy update, and audit log in one transaction), with one-click `revert_recommendation_atomic`.

---

## Key Features

- **Unified OpenAI-Compatible API:** `POST /v1/chat/completions` and `GET /v1/models` with model registry validation (`app/model_registry.py`), API Playground, and native **Python** (`sdks/python/`) and **TypeScript/JS** (`sdks/typescript/`) SDKs.
- **Resilience & Routing:** 8 routing strategies, HTTP error classification (`400`/`422` non-retryable, `429` bounded retry, ambiguous timeout protection), and Redis Lua `SharedCircuitBreaker` with `SET NX` half-open probe locking.
- **Multi-Tenant Security:** Workspace membership + RBAC (`owner`, `admin`, `developer`, `viewer`), `HttpOnly` JWT + CSRF validation, TOTP MFA with recovery codes, AES-GCM (`AESGCM` 12-byte nonce) encryption for per-workspace provider keys & MFA secrets, connect-time SSRF validation, and `StreamingSanitizer` PII/secret redaction.
- **FinOps, Prompts & Evaluations:** Spend forecasting, z-score anomaly detection, OpenAI cost reconciliation, immutable prompt template versioning with A/B comparison, dataset-driven model evaluation runs, and token-protected Prometheus `/metrics`.

---

## Tech Stack

| Layer | Technologies |
|---|---|
| **Backend** | Python 3.11, FastAPI, Uvicorn, Pydantic v2, LangGraph, FastMCP, Psycopg 3, Redis-py, HTTPX |
| **Frontend** | React 18, Vite 5, Lucide React |
| **Data & Proxy** | PostgreSQL 16 (migrations `001`–`018`), Redis 7, Caddy 2.8.4, Nginx, Docker Compose |
| **SDKs & CI** | Python (`httpx`), TypeScript/ESM (`fetch`), Pytest, GitHub Actions (`pytest`, `vite build`, `gitleaks`, `pip-audit`) |

---

## Quick Start

### Local Development
```bash
git clone https://github.com/vanshikaaaaa45/aegisgate.git
cd aegisgate
cp .env.example .env
docker compose up -d postgres redis

cd backend && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
DATABASE_URL=postgresql://aegis:aegis_dev_pass@localhost:5434/aegisgate \
REDIS_URL=redis://localhost:6381/0 \
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8002 --reload

cd ../frontend && npm ci && npm run dev
```
Open `http://localhost:5174` (Vite proxies `/api`, `/v1`, `/health`, `/ready`, and `/metrics` to `:8002`).

### Production Docker Compose
```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
```
*(Keeps PostgreSQL and Redis on an internal bridge network with zero published host ports, enforces `RATE_LIMIT_FAIL_OPEN="false"` and `ALLOW_DEV_MOCK_MODE="false"`, and routes traffic through Caddy on ports `80`/`443`.)*

---

## Testing & Verification Status

```bash
# 1. Backend unit & security suite (116 tests)
cd backend && .venv/bin/pytest -q tests --ignore=tests/integration

# 2. Live PostgreSQL 16 + Redis 7 integration suite (12 integration test files)
cd backend && AEGIS_INTEGRATION=1 \
  DATABASE_URL=postgresql://aegis:aegis_dev_pass@localhost:5434/aegisgate \
  REDIS_URL=redis://localhost:6381/0 \
  .venv/bin/pytest -q tests/integration

# 3. Frontend build & Compose port-isolation check
cd frontend && npm run build
python3 scripts/check_compose_prod.py
```

### Verification Status
- **Automated Tests:** **116 backend unit tests passed**, 12 PostgreSQL 16 / Redis 7 integration test files (concurrency-safe budget reservations, atomic FinOps approval/revert, caching, RBAC), and frontend Vite build.
- **Live Deployment:** Running on AWS EC2 (`http://3.25.160.57/` and `/health` returning `200 OK`).
- **Note:** Live external OpenAI/Groq API tests require provider API keys in `.env`.

---

## Project Structure

```text
├── backend/
│   ├── app/                  # FastAPI app, ProviderRouter, guardrails, FinOps LangGraph/MCP, sweeper
│   ├── migrations/           # Ordered SQL migrations (001 .. 018)
│   └── tests/                # 24 unit test files + 12 real Postgres/Redis integration test files
├── frontend/                 # React 18 + Vite control plane UI
├── sdks/                     # Python (aegisgate-sdk) & TypeScript (@aegisgate/sdk) clients
├── ops/                      # Prometheus scrape config & alert rules
├── proxy/                    # Caddyfile for reverse proxy & security headers
├── scripts/                  # Production Compose isolation check
├── docker-compose.yml
└── docker-compose.prod.yml
```
