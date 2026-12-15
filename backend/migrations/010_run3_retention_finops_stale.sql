-- Run 3: Per-workspace retention settings, FinOps stale status, FKs & indexes.

ALTER TABLE workspaces
  ADD COLUMN IF NOT EXISTS retention_enabled BOOLEAN NOT NULL DEFAULT FALSE,
  ADD COLUMN IF NOT EXISTS retention_days INT NOT NULL DEFAULT 30;

ALTER TABLE finops_recommendations
  DROP CONSTRAINT IF EXISTS finops_recommendations_status_check;

ALTER TABLE finops_recommendations
  ADD CONSTRAINT finops_recommendations_status_check
  CHECK (status IN ('awaiting_approval', 'approved', 'rejected', 'stale'));

CREATE INDEX IF NOT EXISTS idx_finops_rec_ws_tenant_status
  ON finops_recommendations(workspace_id, tenant_id, status);

CREATE INDEX IF NOT EXISTS idx_gateway_attempts_tenant_created
  ON gateway_attempts(tenant_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_gateway_requests_reservation_id
  ON gateway_requests(reservation_id) WHERE reservation_id IS NOT NULL;

DO $$
BEGIN
  ALTER TABLE gateway_requests
    ADD CONSTRAINT fk_gateway_requests_reservation
    FOREIGN KEY (reservation_id) REFERENCES budget_reservations(id) ON DELETE SET NULL;
EXCEPTION
  WHEN duplicate_object THEN NULL;
END $$;
