-- Phase P0/P1: Legacy tenant/key backfill + longer budget reservation lease

-- The legacy workspace has no owner, so the column must allow NULL.
ALTER TABLE workspaces ALTER COLUMN owner_user_id DROP NOT NULL;

-- 1. Ensure a legacy workspace exists if any tenants have NULL workspace_id
DO $$
DECLARE
  legacy_ws_id UUID;
BEGIN
  IF EXISTS (SELECT 1 FROM tenants WHERE workspace_id IS NULL) THEN
    SELECT id INTO legacy_ws_id FROM workspaces WHERE slug = 'legacy-default' LIMIT 1;
    IF legacy_ws_id IS NULL THEN
      INSERT INTO workspaces (name, slug) VALUES ('Legacy Workspace', 'legacy-default')
      RETURNING id INTO legacy_ws_id;
    END IF;
    UPDATE tenants SET workspace_id = legacy_ws_id WHERE workspace_id IS NULL;
  END IF;
END $$;

-- 2. Backfill any legacy tenant API keys into the dedicated api_keys table
INSERT INTO api_keys (workspace_id, tenant_id, name, key_hash, key_prefix, scopes, is_active)
SELECT t.workspace_id, t.id, t.name || '-migrated', t.api_key_hash, t.key_prefix, '["chat:completions"]'::jsonb, t.is_active
FROM tenants t
WHERE NOT EXISTS (SELECT 1 FROM api_keys k WHERE k.key_hash = t.api_key_hash)
  AND t.workspace_id IS NOT NULL;

-- 3. Extend default reservation lease to 15 minutes
ALTER TABLE budget_reservations
  ALTER COLUMN expires_at SET DEFAULT (NOW() + INTERVAL '15 minutes');

