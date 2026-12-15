-- AegisGate Core PostgreSQL Schema
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS tenants (
  id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  name              VARCHAR(120) NOT NULL UNIQUE,
  api_key_hash      VARCHAR(128) NOT NULL UNIQUE,
  key_prefix        VARCHAR(32) NOT NULL,
  rpm_limit         INTEGER NOT NULL DEFAULT 60,
  daily_budget_usd  DOUBLE PRECISION NOT NULL DEFAULT 10.0,
  primary_model     VARCHAR(120) NOT NULL DEFAULT 'openai/gpt-oss-120b',
  fallback_model    VARCHAR(120) NOT NULL DEFAULT 'openai/gpt-oss-20b',
  routing_mode      VARCHAR(20) NOT NULL DEFAULT 'auto' CHECK (routing_mode IN ('auto', 'quality', 'cost')),
  cache_threshold   DOUBLE PRECISION NOT NULL DEFAULT 0.90,
  is_active         BOOLEAN NOT NULL DEFAULT TRUE,
  created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS gateway_requests (
  id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id         UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  model_requested   VARCHAR(120) NOT NULL,
  model_used        VARCHAR(120) NOT NULL,
  provider          VARCHAR(60) NOT NULL,
  cache_hit         BOOLEAN NOT NULL DEFAULT FALSE,
  guardrail_status  VARCHAR(30) NOT NULL DEFAULT 'passed',
  prompt_tokens     INTEGER NOT NULL DEFAULT 0,
  completion_tokens INTEGER NOT NULL DEFAULT 0,
  cost_usd          DOUBLE PRECISION NOT NULL DEFAULT 0.0,
  latency_ms        DOUBLE PRECISION NOT NULL DEFAULT 0.0,
  status            VARCHAR(20) NOT NULL DEFAULT 'success',
  error_message     TEXT,
  prompt_preview    TEXT,
  created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_gateway_requests_tenant_time
  ON gateway_requests(tenant_id, created_at DESC);

CREATE TABLE IF NOT EXISTS guardrail_events (
  id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id         UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  rule_name         VARCHAR(80) NOT NULL,
  severity          VARCHAR(20) NOT NULL DEFAULT 'high',
  blocked           BOOLEAN NOT NULL DEFAULT FALSE,
  redacted_preview  TEXT,
  created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS finops_recommendations (
  id                     UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  thread_id              VARCHAR(128) NOT NULL UNIQUE,
  tenant_id              UUID REFERENCES tenants(id) ON DELETE CASCADE,
  summary                TEXT NOT NULL,
  projected_savings_pct  DOUBLE PRECISION NOT NULL DEFAULT 0.0,
  quality_score          DOUBLE PRECISION NOT NULL DEFAULT 0.0,
  proposed_policy        JSONB NOT NULL DEFAULT '{}',
  status                 VARCHAR(30) NOT NULL DEFAULT 'awaiting_approval'
                           CHECK (status IN ('awaiting_approval', 'approved', 'rejected')),
  human_comment          TEXT,
  created_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  decided_at             TIMESTAMPTZ
);

