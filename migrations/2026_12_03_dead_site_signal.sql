-- TASK-DEADSITE-1202: dead-site signal ingestion (Brain card 3486). Additive only.
-- Also applied idempotently at startup by api/lib/startup_migrations.py.
ALTER TABLE leads ADD COLUMN IF NOT EXISTS website_status TEXT;
ALTER TABLE leads ADD COLUMN IF NOT EXISTS website_checked_at TIMESTAMPTZ;
