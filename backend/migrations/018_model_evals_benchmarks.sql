-- Milestone 7: Model Evaluation Datasets, Benchmarks & Regression Reports.

CREATE TABLE IF NOT EXISTS eval_datasets (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  name VARCHAR(120) NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  cases JSONB NOT NULL DEFAULT '[]'::jsonb,
  created_by UUID REFERENCES users(id) ON DELETE SET NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_eval_datasets_ws ON eval_datasets(workspace_id, created_at DESC);

CREATE TABLE IF NOT EXISTS eval_runs (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  dataset_id UUID NOT NULL REFERENCES eval_datasets(id) ON DELETE CASCADE,
  models JSONB NOT NULL DEFAULT '[]'::jsonb,
  prompt_template_id UUID REFERENCES prompt_templates(id) ON DELETE SET NULL,
  prompt_version INT,
  baseline_run_id UUID REFERENCES eval_runs(id) ON DELETE SET NULL,
  regression_detected BOOLEAN NOT NULL DEFAULT FALSE,
  report JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_by UUID REFERENCES users(id) ON DELETE SET NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_eval_runs_ws ON eval_runs(workspace_id, created_at DESC);
