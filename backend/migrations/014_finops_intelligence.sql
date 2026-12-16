-- Milestone 3: Complete FinOps Intelligence (provider cost reconciliation + scheduled analysis runs).

CREATE TABLE IF NOT EXISTS finops_reconciliations (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  provider VARCHAR(64) NOT NULL,
  window_days INT NOT NULL DEFAULT 30,
  status VARCHAR(32) NOT NULL CHECK (status IN ('reconciled', 'unsupported', 'unconfigured', 'error')),
  aegisgate_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
  provider_cost_usd DOUBLE PRECISION,
  variance_usd DOUBLE PRECISION,
  details JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_finops_recon_ws ON finops_reconciliations(workspace_id, created_at DESC);

CREATE TABLE IF NOT EXISTS finops_schedule_runs (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  recommendations_created INT NOT NULL DEFAULT 0,
  status VARCHAR(32) NOT NULL DEFAULT 'completed',
  details JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_finops_sched_ws ON finops_schedule_runs(workspace_id, created_at DESC);
