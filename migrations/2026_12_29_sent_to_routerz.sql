-- KJLE — KJ Routerz export dedupe flag. Date: 2026-12-29. Additive + idempotent.
-- sent_to_routerz_at: set when a lead is exported to KJ Routerz; exporter never re-exports flagged leads.
ALTER TABLE leads ADD COLUMN IF NOT EXISTS sent_to_routerz_at timestamptz;

-- One-time cleanup (optional, run after deploying the tightened scanner): drop non-phone WhatsApp
-- markers ('widget', wa.link short links) so only phone-carrying wa.me/<digits> values remain.
-- UPDATE leads SET whatsapp = NULL WHERE whatsapp IS NOT NULL AND whatsapp !~ '^https://wa\.me/[0-9]{7,15}$';
