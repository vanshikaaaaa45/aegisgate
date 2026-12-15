-- Phase 4: Configurable guardrail policies and data retention controls

ALTER TABLE tenants
  ADD COLUMN IF NOT EXISTS guardrail_policy JSONB NOT NULL DEFAULT '{"block_injection": true, "redact_pii": true, "log_prompt_preview": true, "retention_days": 30}'::jsonb;

