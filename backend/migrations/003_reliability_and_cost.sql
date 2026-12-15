-- Phase 3: Reliability, NUMERIC financial precision, budget reservations, and usage accuracy

ALTER TABLE tenants
  ALTER COLUMN daily_budget_usd TYPE NUMERIC(14, 8) USING daily_budget_usd::NUMERIC(14, 8);

ALTER TABLE gateway_requests
  ALTER COLUMN cost_usd TYPE NUMERIC(14, 8) USING cost_usd::NUMERIC(14, 8);

ALTER TABLE gateway_requests
  ADD COLUMN IF NOT EXISTS usage_estimated BOOLEAN NOT NULL DEFAULT FALSE;

CREATE TABLE IF NOT EXISTS budget_reservations (
  id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id    UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  reserved_usd NUMERIC(14, 8) NOT NULL,
  status       VARCHAR(20) NOT NULL DEFAULT 'reserved'
                 CHECK (status IN ('reserved', 'reconciled', 'released')),
  created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  expires_at   TIMESTAMPTZ NOT NULL DEFAULT (NOW() + INTERVAL '5 minutes')
);

CREATE INDEX IF NOT EXISTS idx_budget_reservations_active
  ON budget_reservations(tenant_id, status, expires_at);

