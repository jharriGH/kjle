-- ────────────────────────────────────────────────────────────────────────────
-- KJLE — RealPricez export readiness: scanner/export columns on leads
-- Date: 2026-12-27
-- Run once in Supabase SQL editor (project: dhzpwobfihrprlcxqjbq). Idempotent.
-- PURELY ADDITIVE — no data migration, no drops, no type changes.
--
--   owner_name        text         owner/founder name (CSV when present, else page scan fallback)
--   yelp_url          text         Yelp profile URL (LeadSays CSV has NO such column; page scan fills it)
--   whatsapp          text         wa.me / api.whatsapp.com / wa.link URL, or 'widget' if only a chat widget
--   messenger         text         m.me URL, or 'widget' if only the FB Messenger chat plugin
--   scan_fields_at    timestamptz  when the enrich daemon last ran the field scan on this lead
--   email_harvested_at timestamptz set when the scan harvested leads.email (email_cleaned_at stays NULL
--                                  so the normal TrueList batch drain validates it)
-- ────────────────────────────────────────────────────────────────────────────
ALTER TABLE leads ADD COLUMN IF NOT EXISTS owner_name         text;
ALTER TABLE leads ADD COLUMN IF NOT EXISTS yelp_url           text;
ALTER TABLE leads ADD COLUMN IF NOT EXISTS whatsapp           text;
ALTER TABLE leads ADD COLUMN IF NOT EXISTS messenger          text;
ALTER TABLE leads ADD COLUMN IF NOT EXISTS scan_fields_at     timestamptz;
ALTER TABLE leads ADD COLUMN IF NOT EXISTS email_harvested_at timestamptz;
