-- Milestone 5: Advanced AI Security & Governance (workspace security policy + violation analytics).

ALTER TABLE workspaces
  ADD COLUMN IF NOT EXISTS security_policy JSONB NOT NULL DEFAULT '{}'::jsonb;

ALTER TABLE guardrail_events
  ADD COLUMN IF NOT EXISTS category VARCHAR(64) NOT NULL DEFAULT 'guardrail',
  ADD COLUMN IF NOT EXISTS source_type VARCHAR(32) NOT NULL DEFAULT 'user_input';

CREATE INDEX IF NOT EXISTS idx_guardrail_events_rule_created
  ON guardrail_events(tenant_id, rule_name, created_at DESC);
