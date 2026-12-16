-- Milestone 6: LLM Observability (W3C trace_id + structured phase spans on gateway_requests).

ALTER TABLE gateway_requests
  ADD COLUMN IF NOT EXISTS trace_id VARCHAR(64) NOT NULL DEFAULT '',
  ADD COLUMN IF NOT EXISTS trace_spans JSONB NOT NULL DEFAULT '[]'::jsonb;

CREATE INDEX IF NOT EXISTS idx_gateway_requests_trace_id
  ON gateway_requests(trace_id) WHERE trace_id != '';
