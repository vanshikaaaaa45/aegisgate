# AegisGate: LLM Gateway and FinOps Control Plane

An OpenAI-compatible gateway that sits between client applications and LLM providers (Groq, OpenAI, Ollama). It authenticates API keys, applies guardrails, enforces rate limits and daily budgets, caches responses, routes with fallback, records every request, and includes a LangGraph advisor that proposes routing-policy changes for a human to approve.

> **Status: portfolio project.** Core behaviour is verified by automated tests against real PostgreSQL and Redis. Live calls to Groq/OpenAI have **not** been verified in the current release (see [Verification status](#verification-status)). Not production-ready: see [Known limitations](#known-limitations).

## Request flow

```
Client → API key auth → Guardrails → Rate limit (Redis) → Daily budget check
       → Response cache (Redis) → Budget reservation → Router + circuit breaker
       → Provider (Groq / OpenAI / Ollama) → Response → Usage + cost record → Request Explorer
```

## What is implemented

| Area | Behaviour |
| :--- | :--- |
| Auth | Workspace users (scrypt passwords, HS256 JWT, server-side logout revocation), roles `owner`/`admin`/`developer`, last-owner protection (race-safe) |
| API keys | Stored as SHA-256 hashes in `api_keys`; scopes, expiry, revoke, rotate. Revoked, expired or wrong-scope keys get 401/403 |
| Provider credentials | Per workspace, AES-GCM encrypted with `CREDENTIAL_ENCRYPTION_KEY`; never returned by the API. A workspace that sets a custom `base_url` must supply its own key; the operator's global key is only sent to the official endpoints |
| Guardrails | Regex prompt-injection rules (incl. base64-wrapped) and PII/secret redaction. Heuristic, not a security boundary |
| Rate limiting | Redis Lua sliding window per application. Fails closed in production |
| Budgets | Daily USD cap per application. Atomic reservation (row lock + single-snapshot read) before each upstream call, released on failure |
| Cache | **Exact match** on prompt + model + generation params + routing policy + prior turns, scoped per application. Optional lexical-similarity mode (off by default; see limitations) |
| Routing | `auto` / `cost` / `quality` using per-application primary and fallback models; circuit breaker per workspace/provider/model |
| Streaming | Real upstream SSE passthrough. A stream that ends without a terminal marker is recorded as an error; interrupted or abandoned streams are still billed at the estimated cost |
| Observability | Request log (PostgreSQL), Prometheus `/metrics`, latency percentiles computed in SQL |
| FinOps advisor | LangGraph graph + 5 FastMCP tools read workspace/application telemetry and store a recommendation as `awaiting_approval`. Approval is one PostgreSQL transaction: policy update + decision + audit row, safe against concurrent approvals |
| Frontend | React console: register/login, applications, API keys (create/revoke), provider setup and connection test, playground, request explorer, FinOps approval |

### Cost and token figures

Provider-reported token counts are used when the provider returns them. Otherwise tokens are estimated (`len/4`) and the row is flagged `usage_estimated`. **Streaming usage is always estimated.** Prices come from a static table in `backend/app/pricing.py` and may not match current provider pricing.

## Quick start (Docker)

```bash
cp .env.example .env          # set JWT_SECRET and CREDENTIAL_ENCRYPTION_KEY (openssl rand -hex 32)
docker compose up --build
```
UI `http://localhost:5174` · API docs `http://localhost:8002/docs`. Add provider keys in the UI under **Providers** (or `GROQ_API_KEY` in `.env` as an operator-wide default).

## Quick start (local development)

```bash
docker compose up -d postgres redis                 # Postgres :5434, Redis :6381
cd backend && python3.11 -m venv .venv && ./.venv/bin/pip install -r requirements.txt
./.venv/bin/uvicorn app.main:app --reload --port 8002
cd ../frontend && npm install && npm run dev        # http://localhost:5174
```
Migrations in `backend/migrations/` apply automatically at startup (advisory-locked, tracked in `schema_migrations`).

## Tests

```bash
cd backend
pytest tests --ignore=tests/integration             # unit tests: in-memory repository, no services

# Integration tests: real PostgreSQL + Redis + a local stub provider.
# Use a THROWAWAY database: the tests write data and flush the Redis db.
AEGIS_INTEGRATION=1 \
DATABASE_URL=postgresql://aegis:aegis_dev_pass@localhost:5434/aegis_test \
REDIS_URL=redis://localhost:6381/15 pytest tests/integration -v

cd ../frontend && npm ci && npm run build
```

## API example

```bash
# 1. register, create an application and a key (JWT from register/login)
TOKEN=$(curl -s localhost:8002/api/auth/register -H 'Content-Type: application/json' \
  -d '{"email":"me@example.com","password":"a-long-password"}' | jq -r .access_token)
curl -s localhost:8002/api/tenants -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"support-bot"}'                       # → raw_api_key shown once

# 2. store a provider key for the workspace and test it
curl -s localhost:8002/api/providers/credentials -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d "{\"provider\":\"groq\",\"api_key\":\"$GROQ_API_KEY\"}"
curl -s -X POST localhost:8002/api/providers/groq/test -H "Authorization: Bearer $TOKEN"

# 3. call the gateway like any OpenAI-compatible endpoint
curl -s localhost:8002/v1/chat/completions -H "X-API-Key: $AEGIS_API_KEY" -H 'Content-Type: application/json' \
  -d '{"model":"auto","messages":[{"role":"user","content":"Hello"}]}'
```
The response includes an `aegis` block: provider, cost, latency, cache hit, whether usage was estimated.

## Verification status

### Implemented
- Gateway, auth, RBAC, workspace-scoped API keys, atomic budget reservation, exact-match cache, and FinOps HITL approval.
- Production Compose port/network isolation (`docker-compose.yml` + `docker-compose.prod.yml` with `aegis-internal` network and `docker-compose.override.yml` for dev ports).
- Mandatory Redis authentication (`--requirepass` + AOF `--appendonly yes`) and `validate_security_config()` checks for `JWT_SECRET`, `CREDENTIAL_ENCRYPTION_KEY`, `METRICS_TOKEN`, `DATABASE_URL`, and `REDIS_URL`.
- Caddy TLS reverse proxy (`proxy/Caddyfile`, `docs/DEPLOYMENT_TLS.md`) with HSTS, `X-Content-Type-Options`, `Referrer-Policy`, CSP, and `frame-ancestors 'none'` (prepared, not deployed).
- Connect-time provider URL validation, DNS IP pinning (`app/url_guard.py`), and disabled redirects (`follow_redirects=False` + 3xx rejection).
- Account-based login/register throttling (SHA-256 email hash) and `TRUSTED_PROXIES` `X-Forwarded-For` parsing.
- Origin/Referer CSRF validation against `CORS_ORIGINS` for state-changing cookie-authenticated requests.
- FastMCP tool `workspace_id` requirement and `tenant_id` ownership verification (`app/mcp_server.py`).
- Non-root backend (`appuser`) and frontend (`nginx:8080`) Dockerfiles, pinned `backend/requirements.txt`, container resource limits, and CI supply-chain checks (`gitleaks`, `pip-audit`, `npm audit`, `check_compose_prod.py`).
- Explicit model registry (`app/model_registry.py`) rejecting unknown models and oversized `max_tokens`/context with HTTP 400, flagging workspace-registered `ollama/*` models as `price_known=false`, and bounding Prometheus `model`/`provider` labels.
- Configurable per-tenant `fallback_chain`, `gateway_attempts` table (`migrations/009_run2_routing_attempts_lifecycle.sql`), routing/fallback decision metadata, classified error handling (`400`/`401`/`403`/`404`/`429`/timeout), and no mid-stream provider switching.
- Shared Redis Lua circuit breaker (`app/circuit_breaker.py`) with `SET NX` single-probe `HALF_OPEN` lock and local fallback metric/warning.
- Durable request lifecycle (`reserved` -> `submitted` -> `completed`/`failed` -> `reconciled`) with idempotent reconciliation sweeper (`app/sweeper.py` background loop + CLI) and Request Explorer detail view (`RedesignViews.jsx`).
- Per-workspace data retention (`retention_enabled` / `retention_days`, advisory-locked cleanup preserving financial cost/token rows and today's rows), Redis/local cache purge + `CACHE_HASH_PROMPTS_ONLY` + `log_preview=false` no-prompt-in-Redis guarantee, and partial-failure reporting.
- FinOps stale-state protection (`status='stale'` + 409 diff on policy drift), pending-recommendation deduplication, and data-derived per-model token savings estimates (dollar estimate withheld below 50 requests).
- Bounded Prometheus metrics (`ops/prometheus.yml`, `ops/alerts.yml`), PostgreSQL `statement_timeout=15000`, and backup/restore guide (`docs/BACKUP_RESTORE.md`).

### Automated-test verified
- 71 backend unit tests (`pytest`) including 43 original tests, 19 Run 1 tests, 5 Run 2 tests, and 4 Run 3 tests.
- 24 backend integration tests (`AEGIS_INTEGRATION=1 pytest tests/integration`) against real PostgreSQL 16 and Redis 7.
- Migration 010 fresh (`001..010`) and upgrade (`001..009` + legacy tenant -> `010`) checks, plus real `pg_dump` / `pg_restore` round-trip.
- Production Compose merge isolation check (`python3 scripts/check_compose_prod.py`).
- Ephemeral `redis:7-alpine --requirepass` authentication enforcement test.
- Frontend production build (`npm run build`) and `npm audit` report (2 dev-only Vite/esbuild findings; no safe non-major upgrade).

### Live verified
- **Not live-deployed.** Live Groq / OpenAI / Ollama provider calls, live TLS certificate issuance, `gitleaks`, and `pip-audit` were not executed locally (no live credentials; `gitleaks`/`pip-audit` run in CI).

### Mocked
- Provider HTTP/streaming integration tests run against a local stub OpenAI-compatible server.
- DNS-rebinding (`socket.getaddrinfo`) and 302 redirect (`httpx.Response`) unit tests use mocked resolver/client.

### Not implemented (out of scope)
- MFA, email verification, password reset, Grafana dashboards, provider billing-API reconciliation, embedding-based semantic cache, Kubernetes, new agents.

Details: [docs/AEGISGATE_E2E_TEST_REPORT.md](docs/AEGISGATE_E2E_TEST_REPORT.md), [docs/DEPLOYMENT_TLS.md](docs/DEPLOYMENT_TLS.md), and [docs/ARCHITECTURE_AND_INTERVIEW_GUIDE.md](docs/ARCHITECTURE_AND_INTERVIEW_GUIDE.md).

## Known limitations

- **No live provider verification yet.** Run the provider test in the UI with a real key before demoing.
- **Cache is exact-match by default.** `CACHE_SIMILARITY_ENABLED=true` adds lexical similarity over hashed words/trigrams. It is not an embedding model and can return a wrong answer for prompts that differ by one word (e.g. "safe" vs "unsafe"). Only use it for low-stakes FAQ traffic.
- **Duplicate upstream charges are possible.** When an upstream request times out after being sent, AegisGate marks `possible_duplicate=true`. If `fallback_on_timeout` is enabled in the tenant policy, falling back to a second provider can incur a duplicate upstream charge if the first provider eventually completed the request. A failed request releases its reservation even if the provider billed it.
- **Estimates:** streaming usage, reservation sizing (`len/4` plus `max_tokens`) and the price table are approximate.
- **Budget scope:** daily boundary is the database server's midnight. Concurrency safety is tested on one database; no multi-region story.
- **FinOps:** savings % is a rule-of-thumb estimate, not a measurement. "Success rate" is gateway reliability, not answer quality. Telemetry is all-time, not windowed. With no traffic the advisor proposes no change. The optional Groq call uses the operator's `GROQ_API_KEY` (not workspace keys) and receives telemetry with prompt text removed.
- **Human-in-the-loop is database-backed, not a LangGraph interrupt/resume.** The graph ends after storing the proposal; approval is a separate transaction. Pending recommendations survive restarts. There is no durable LangGraph checkpointer.
- **Sync database calls inside async handlers** limit per-process concurrency. Provider circuit state and the local cache fallback are per-process (not shared across replicas).
- **Guardrails are regex heuristics**, not a complete defence. System-role messages are trusted and not scanned. No output filtering.
- **Legacy data:** migration 008 puts pre-workspace tenants in an ownerless "Legacy Workspace"; their keys keep working but no UI user can manage them.
- **Operational:** `/metrics` is process-wide (token-only in production). No backups or secret manager included. The landing-page pricing tiers are illustrative.

## Tech stack
Python 3.11, FastAPI, psycopg 3, PostgreSQL 16, Redis 7, LangGraph, FastMCP, httpx, Prometheus client · React 18, Vite 5, nginx · GitHub Actions (unit + integration tests with Postgres/Redis services, frontend build, compose validation).
