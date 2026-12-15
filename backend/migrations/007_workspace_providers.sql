-- Phase 3: Workspace-scoped provider credentials

CREATE TABLE IF NOT EXISTS workspace_provider_configs (
  id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id   UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  provider       VARCHAR(40) NOT NULL CHECK (provider IN ('groq', 'openai', 'ollama')),
  api_key_enc    TEXT NOT NULL DEFAULT '',
  key_hint       VARCHAR(32) NOT NULL DEFAULT '',
  base_url       TEXT NOT NULL DEFAULT '',
  is_enabled     BOOLEAN NOT NULL DEFAULT TRUE,
  updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  UNIQUE (workspace_id, provider)
);

