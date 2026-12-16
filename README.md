# AegisGate

AegisGate is a self-hosted, OpenAI-compatible **LLM Gateway and FinOps Control Plane** built with FastAPI, React, PostgreSQL, and Redis. It sits between client applications and LLM providers (OpenAI, Groq, and workspace-registered Ollama) to enforce budgets, route across fallback chains, protect prompts and outputs, trace requests, and manage workspace governance.

---

## 1. Project Overview

Teams running LLM-powered applications across multiple models and providers need consistent controls over spend, reliability, security, and observability without duplicating gateway logic in every service. AegisGate provides:

- A unified `POST /v1/chat/completions` gateway (streaming and non-streaming) with explicit model registry validation, per-application fallback chains, and Redis-backed circuit breakers.
- Durable budget reservations under PostgreSQL row locks (`budget_reservations`) with crash-recovery reconciliation (`app/sweeper.py`).
- Multi-tenant workspace isolation, role-based access control (`owner`, `admin`, `developer`, `viewer`), and FinOps human-in-the-loop (HITL) optimization workflows.

---

## 2. Key Features

- **Unified OpenAI-Compatible Gateway:** Single `POST /v1/chat/completions` endpoint supporting non-streaming and SSE streaming responses across OpenAI, Groq, and workspace-registered Ollama models via an explicit model registry (`app/model_registry.py`), plus an interactive **API Playground** with streaming support.
- **Intelligent Routing & Resilience:** Cost-aware, latency-aware, weighted, task-based, and provider-health routing strategies; per-application primary/fallback chains with `gateway_attempts` attempt logs; HTTP error classification (`400`/`401`/`403`/`404`/`429`/`5xx`/timeout); Redis Lua distributed circuit breakers; and a **Live Policy & Failover Tester**.
- **Applications, Budgets & Durable Cost Accounting:** Per-application monthly budgets and sliding-window rate limits, row-locked budget reservations (`budget_reservations`), durable request lifecycle (`reserved → submitted → completed/failed → reconciled`), crash-recovery reconciliation (`app/sweeper.py`), and estimated vs. actual cost tracking.
- **FinOps Center & HITL Optimization:** Daily/hourly spend charts, provider and model cost breakdown, 7-day and 30-day spend forecasting, anomaly detection, provider cost reconciliation records, LangGraph-based optimization recommendations with stale-state-protected human-in-the-loop (HITL) approve/reject/revert workflows, and workspace-scoped FastMCP FinOps tools.
- **Response Caching & Data Privacy:** Exact-match Redis + local response caching by default (with optional lexical similarity and hash-only prompt storage), per-workspace data retention policies, PostgreSQL advisory-locked cleanup, and manual privacy purges that clear prompt previews, guardrail events, and cached workspace entries.
- **AI Security & Guardrails Studio:** Layered prompt-injection detection (including untrusted client `system` messages), retrieval-chunk and tool-call authorization inspection, Luhn-checked PII and secret redaction across non-streaming and SSE streaming responses (`StreamingSanitizer`), connect-time SSRF validation (DNS pinning, redirect blocking, private/metadata IP blocking), workspace security policies, violation analytics, and an 8-case adversarial self-test suite.
- **Observability, Request Explorer & Alerts:** Command Center KPIs, auto-refreshing **Live Activity** feed, **Request Explorer** with latency phase waterfalls, routing reasons, fallback history, W3C `trace_id` spans (`app/otel.py`), P50/P95/P99 latency & throughput **Analytics**, token-protected Prometheus `/metrics` with bounded labels, `ops/prometheus.yml` + `ops/alerts.yml`, and **Audit & Alerts** with CSV/JSON audit log exports.
- **Model Catalog, Provider Management & Benchmarking:** Model catalog inspection, per-workspace AES-encrypted provider credentials (with custom `base_url` validation, enable/disable/delete, and live connection tests), plus **Model Evaluation & Benchmarking** datasets, multi-model quality/latency/cost runs, and regression detection.
- **Prompt Management:** Persistent prompt templates with immutable versioning, rollback, `{{variable}}` validation and rendering, environment filtering, A/B prompt comparison, and one-click loading into the API Playground.
- **Authentication, Access Control & SDKs:** Registration, account + IP login throttling (`TRUSTED_PROXIES`), email verification, password reset, TOTP MFA with single-use recovery codes, revocable active sessions, scoped/expiring SHA-256 API keys (create, rotate, revoke), multi-workspace switching, **Team & Access** RBAC (`owner`, `admin`, `developer`, `viewer`), workspace policy templates (`strict_enterprise`, `cost_saver`, `dev_sandbox`), role-permission matrix, and native **Python** (`sdks/python/`) and **TypeScript/JS** (`sdks/typescript/`) SDKs. *(Note: email verification and password reset issue `dev_token` in non-production environments; production requires an external SMTP/email integration.)*

---

## 3. Architecture

- **Reverse Proxy (`proxy/Caddyfile`):** Caddy 2.8.4 terminates TLS in production and sets `Strict-Transport-Security`, `X-Content-Type-Options`, `Referrer-Policy`, `Content-Security-Policy`, and `frame-ancestors 'none'`. Only ports `80` and `443` are published in production.
- **Frontend (`frontend/`):** React 18 + Vite 5 single-page control plane served by Nginx (non-root on port `8080`) in production.
- **Backend (`backend/`):** FastAPI + Uvicorn (non-root) serving the OpenAI-compatible data plane (`/v1/chat/completions`), control-plane `/api/*` routes, `/health`, `/ready`, `/metrics`, and FastMCP FinOps tools.
- **PostgreSQL 16:** Stores workspaces, users, MFA/sessions, applications, encrypted provider credentials, hashed API keys, budget reservations, gateway requests/attempts, prompts, evaluations, and audit logs. Migrations (`001`–`018`) are tracked in `schema_migrations` (`AUTO_MIGRATE=true` in local dev; `AUTO_MIGRATE=false` in production Compose, applied explicitly via `python -m app.migrate`).
- **Redis 7 (AOF enabled):** Stores sliding-window rate limits, distributed circuit breaker state, and response cache entries. Required authentication (`--requirepass`) is enforced in production.

---

## 4. Technology Stack

- **Backend:** Python 3.11, FastAPI, Uvicorn, Pydantic v2, Psycopg 3, Redis-py, HTTPX, Prometheus Client
- **Frontend:** React 18, Vite 5, Lucide React
- **Data & Infrastructure:** PostgreSQL 16, Redis 7, Docker Compose, Caddy 2.8.4, Nginx
- **SDKs & CI:** Python (`httpx`), TypeScript/ESM (`fetch`), Pytest, GitHub Actions (`pytest`, `vite build`, `gitleaks`, `pip-audit`, `npm audit`)

---

## 5. Project Structure

```text
aegisgate-release/
├── backend/
│   ├── app/                  # FastAPI app, routing, guardrails, FinOps, prompts, evals, OTel, sweeper
│   ├── migrations/           # Ordered SQL migrations (001_schema.sql .. 018_model_evals_benchmarks.sql)
│   └── tests/                # Unit tests and live PostgreSQL/Redis integration tests
├── frontend/
│   ├── public/               # Static assets (favicon.svg)
│   └── src/components/       # Control plane views, auth/onboarding, charts
├── sdks/
│   ├── python/               # aegisgate-sdk (sync + async clients)
│   └── typescript/           # @aegisgate/sdk (ESM + .d.ts)
├── ops/                      # Prometheus scrape config and alert rules
├── proxy/                    # Caddyfile for production TLS and security headers
├── scripts/                  # Production Compose port-isolation check (check_compose_prod.py)
├── evidence/                 # Browser/API verification report and redacted screenshots
├── docker-compose.yml        # Base services (internal network, no DB/Redis host ports)
├── docker-compose.override.yml # Local dev port mappings
└── docker-compose.prod.yml   # Production overrides (secrets, Redis auth, Caddy proxy, resource limits)
```

---

## 6. Getting Started (Local Development)

### Prerequisites
- Python 3.11+
- Node.js 20+
- Docker & Docker Compose (for PostgreSQL 16 and Redis 7)

### 1. Configure Environment
```bash
cp .env.example .env
```
Update `.env` with local values if needed (never commit `.env`).

### 2. Start PostgreSQL & Redis (Docker Compose Dev)
```bash
docker compose up -d postgres redis
```

### 3. Run Backend
```bash
cd backend
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
DATABASE_URL=postgresql://aegis:aegis_dev_pass@localhost:5434/aegisgate \
REDIS_URL=redis://localhost:6381/0 \
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8002 --reload
```

### 4. Run Frontend
```bash
cd frontend
npm ci
npm run dev
```
Open `http://localhost:5174` (Vite proxies `/api`, `/v1`, `/health`, `/ready`, and `/metrics` to `http://localhost:8002`).

---

## 7. Docker Deployment

- **Development (`docker-compose.yml` + `docker-compose.override.yml`):**
  ```bash
  docker compose up -d --build
  ```
- **Production (`docker-compose.yml` + `docker-compose.prod.yml`):**
  `docker-compose.prod.yml` omits `docker-compose.override.yml`, keeps PostgreSQL and Redis on a private internal bridge network with zero published host ports, enforces Redis authentication and AOF persistence, and exposes only Caddy on ports `80` and `443`.
  ```bash
  docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
  ```

---

## 8. Configuration

See [.env.example](.env.example) for the full template. Key variables:

| Variable | Purpose | Production Requirement |
|---|---|---|
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` | PostgreSQL credentials | Required |
| `REDIS_PASSWORD` | Redis `requirepass` password | Required |
| `JWT_SECRET` | JWT signing secret | Required (`>= 32` random chars) |
| `CREDENTIAL_ENCRYPTION_KEY` | Symmetric key for provider credentials | Required (`>= 32` random chars) |
| `METRICS_TOKEN` | Bearer token protecting `GET /metrics` | Required |
| `AEGIS_DOMAIN` | Public domain for Caddy TLS | Required |
| `CORS_ORIGINS` | Comma-separated allowed browser origins | Required (e.g. `https://gateway.example.com`) |
| `TRUSTED_PROXIES` | CIDRs allowed to supply `X-Forwarded-For` | Defaults to Docker internal CIDRs |
| `OPENAI_API_KEY`, `GROQ_API_KEY`, `OLLAMA_BASE_URL` | Optional operator-level provider defaults | Optional (can configure per workspace) |
| `CACHE_SIMILARITY_ENABLED`, `CACHE_HASH_PROMPTS_ONLY` | Cache matching & prompt-hashing privacy controls | `false` by default |

---

## 9. API & SDK Usage

### OpenAI-Compatible Python Client
```python
from openai import OpenAI

client = OpenAI(
    base_url="https://your-gateway-domain/v1",
    api_key="ag_live_your_app_key",
)
resp = client.chat.completions.create(
    model="auto",
    messages=[{"role": "user", "content": "Summarize AegisGate routing."}],
)
print(resp.choices[0].message.content)
```

### Native AegisGate SDKs
- **Python (`sdks/python/`):** `AegisGateClient` / `AsyncAegisGateClient` with `chat_completions`, `stream_chat_completions`, `render_prompt`, and `get_trace`.
- **TypeScript/JS (`sdks/typescript/`):** `AegisGateClient` with `chatCompletions`, `renderPrompt`, and `getTrace`.

---

## 10. Security

- **Authentication & Sessions:** Password hashing, account + IP login throttling, TOTP MFA with hashed single-use recovery codes, and revocable session tracking (`revoked_tokens`).
- **Cookie & CSRF Protection:** Browser control-plane sessions use `HttpOnly` cookies with `Origin`/`Referer` validation against `CORS_ORIGINS` on state-changing routes.
- **API Keys & Workspaces:** Application API keys (`ag_live_...`) are stored as SHA-256 hashes in `api_keys` with scopes and expiration. Control-plane routes enforce workspace membership and RBAC (`owner`, `admin`, `developer`, `viewer`).
- **Provider & Output Safety:** Stored provider keys are encrypted at rest; global operator keys are never sent to custom workspace `base_url` endpoints; outbound provider URLs undergo connect-time SSRF validation; `StreamingSanitizer` redacts PII and secrets across SSE chunk boundaries.

---

## 11. Testing

```bash
# 1. Backend unit & security suite
cd backend && .venv/bin/pytest -q tests --ignore=tests/integration

# 2. Live PostgreSQL + Redis integration suite (requires running Postgres & Redis)
cd backend && AEGIS_INTEGRATION=1 \
  DATABASE_URL=postgresql://aegis:aegis_dev_pass@localhost:5434/aegisgate \
  REDIS_URL=redis://localhost:6381/0 \
  .venv/bin/pytest -q tests/integration

# 3. Frontend production build
cd frontend && npm run build

# 4. Production Compose isolation check
python3 scripts/check_compose_prod.py
```

### Verification Scope & Limitations
- Automated backend unit tests, live PostgreSQL 16 / Redis 7 integration tests (using local stub HTTP providers), TypeScript SDK checks, frontend production build, and interactive Chrome browser UI checks have been executed locally.
- Live external LLM provider calls (`OpenAI`, `Groq`) require valid provider API keys in your environment and are not executed in CI.
- Production email delivery (`SMTP_HOST` / `EMAIL_DELIVERY_CONFIGURED`) is not bundled; non-production environments return `dev_token` for verification/reset flows.
