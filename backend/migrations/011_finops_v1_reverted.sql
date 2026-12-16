-- FinOps v1: Support safe rollback ('reverted') status and revert audit metadata on finops_recommendations.

ALTER TABLE finops_recommendations
  ADD COLUMN IF NOT EXISTS reverted_at TIMESTAMPTZ,
  ADD COLUMN IF NOT EXISTS reverted_by_email VARCHAR(255);

ALTER TABLE finops_recommendations
  DROP CONSTRAINT IF EXISTS finops_recommendations_status_check;

ALTER TABLE finops_recommendations
  ADD CONSTRAINT finops_recommendations_status_check
  CHECK (status IN ('awaiting_approval', 'approved', 'rejected', 'stale', 'reverted'));
