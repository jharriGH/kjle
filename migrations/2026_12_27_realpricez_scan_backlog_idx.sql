-- KJLE — partial index for the scan backlog claim (stage>=1, website present, never scanned).
-- Additive. leads is ~1.2M rows: run this statement ALONE (outside a transaction block),
-- CREATE INDEX CONCURRENTLY cannot run inside one. Idempotent.
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_leads_scan_fields_backlog
    ON leads (id)
    WHERE scan_fields_at IS NULL AND website IS NOT NULL AND is_active;
-- Yield job reads scan_fields_at over the last 24h:
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_leads_scan_fields_at
    ON leads (scan_fields_at)
    WHERE scan_fields_at IS NOT NULL;
