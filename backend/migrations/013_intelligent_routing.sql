-- Milestone 2: Intelligent Model Routing (latency, weighted, task-based policies).

ALTER TABLE tenants
  ADD COLUMN IF NOT EXISTS routing_weights JSONB NOT NULL DEFAULT '{}'::jsonb,
  ADD COLUMN IF NOT EXISTS routing_rules JSONB NOT NULL DEFAULT '{}'::jsonb;

ALTER TABLE tenants
  DROP CONSTRAINT IF EXISTS tenants_routing_mode_check;

ALTER TABLE tenants
  ADD CONSTRAINT tenants_routing_mode_check
  CHECK (routing_mode IN ('auto', 'quality', 'cost', 'latency', 'weighted', 'task'));
