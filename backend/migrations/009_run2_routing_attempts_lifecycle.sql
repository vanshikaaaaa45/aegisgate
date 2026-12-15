-- Run 2: Configurable fallback chain, attempt log, and durable request lifecycle.

ALTER TABLE tenants
  ADD COLUMN IF NOT EXISTS fallback_chain JSONB NOT NULL DEFAULT '[]'::jsonb;

ALTER TABLE gateway_requests
  ADD COLUMN IF NOT EXISTS request_id VARCHAR(64),
  ADD COLUMN IF NOT EXISTS lifecycle_state VARCHAR(24) NOT NULL DEFAULT 'completed',
  ADD COLUMN IF NOT EXISTS routing_reason VARCHAR(255) NOT NULL DEFAULT '',
  ADD COLUMN IF NOT EXISTS fallback_reason VARCHAR(255) NOT NULL DEFAULT '',
  ADD COLUMN IF NOT EXISTS estimated_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0.0,
  ADD COLUMN IF NOT EXISTS cost_source VARCHAR(32) NOT NULL DEFAULT 'estimated',
  ADD COLUMN IF NOT EXISTS pricing_version VARCHAR(32) NOT NULL DEFAULT '2026-12-v1',
  ADD COLUMN IF NOT EXISTS price_known BOOLEAN NOT NULL DEFAULT TRUE,
  ADD COLUMN IF NOT EXISTS possible_duplicate BOOLEAN NOT NULL DEFAULT FALSE,
  ADD COLUMN IF NOT EXISTS reservation_id UUID,
  ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();

CREATE UNIQUE INDEX IF NOT EXISTS idx_gateway_requests_request_id
  ON gateway_requests(request_id) WHERE request_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_gateway_requests_lifecycle
  ON gateway_requests(lifecycle_state, updated_at);

CREATE TABLE IF NOT EXISTS gateway_attempts (
  id BIGSERIAL PRIMARY KEY,
  request_id VARCHAR(64) NOT NULL,
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  attempt_number INT NOT NULL,
  provider VARCHAR(40) NOT NULL,
  model VARCHAR(120) NOT NULL,
  outcome VARCHAR(40) NOT NULL,
  error_class VARCHAR(64) NOT NULL DEFAULT '',
  error_message TEXT NOT NULL DEFAULT '',
  latency_ms DOUBLE PRECISION NOT NULL DEFAULT 0.0,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_gateway_attempts_request
  ON gateway_attempts(request_id, attempt_number);
