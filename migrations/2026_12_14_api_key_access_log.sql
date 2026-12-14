-- M3 (card 5100): per-request key access log. Additive, idempotent.
CREATE TABLE IF NOT EXISTS api_key_access_log (
  id          BIGSERIAL PRIMARY KEY,
  ts          TIMESTAMPTZ NOT NULL DEFAULT now(),
  kind        TEXT NOT NULL,            -- use | anonymous | bad_key | would_deny | denied
  key_id      UUID,
  key_prefix  TEXT,
  consumer    TEXT,
  method      TEXT,
  route       TEXT,
  origin      TEXT,
  user_agent  TEXT,
  ip_prefix   TEXT,
  status_code INTEGER,
  required    TEXT,
  detail      TEXT
);
CREATE INDEX IF NOT EXISTS idx_api_key_access_log_ts ON api_key_access_log (ts DESC);
CREATE INDEX IF NOT EXISTS idx_api_key_access_log_kind_ts ON api_key_access_log (kind, ts DESC);
CREATE INDEX IF NOT EXISTS idx_api_key_access_log_key ON api_key_access_log (key_prefix, ts DESC);
ALTER TABLE api_key_access_log ENABLE ROW LEVEL SECURITY;
