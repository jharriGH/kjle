-- KJLE OutreachEnginez API v1 (2026-12-02) — additive only. Idempotent.
-- Tables: outreach_findings, outreach_signals, outreach_signal_state
-- leads trigger (WHEN-guarded; no scoring/enrichment code changes):
--   pain_score delta >= 10, chat widget flip (website_has_chat_widget / has_chatbot), site_dead -> true
-- outreach_scan_table_signals(): links NEW rows in permit/violation/funded/formd
--   tables to leads (lower(email) or website host) and emits signals. Throttled.

CREATE TABLE IF NOT EXISTS outreach_findings (
    id        BIGSERIAL PRIMARY KEY,
    lead_id   UUID NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
    field     TEXT NOT NULL,
    value     JSONB,
    source    TEXT NOT NULL,
    seen_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_outreach_findings_lead_field
    ON outreach_findings (lead_id, field, seen_at DESC);

CREATE TABLE IF NOT EXISTS outreach_signals (
    id           BIGSERIAL PRIMARY KEY,
    lead_id      UUID NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
    type         TEXT NOT NULL,
    detail       JSONB NOT NULL DEFAULT '{}'::jsonb,
    dedupe_key   TEXT,
    detected_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    consumed_at  TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_outreach_signals_dedupe
    ON outreach_signals (lead_id, type, dedupe_key) WHERE dedupe_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_outreach_signals_unconsumed
    ON outreach_signals (id) WHERE consumed_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_outreach_signals_detected
    ON outreach_signals (detected_at, id);

CREATE TABLE IF NOT EXISTS outreach_signal_state (
    source           TEXT PRIMARY KEY,
    last_imported_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_scan_at     TIMESTAMPTZ
);

CREATE OR REPLACE FUNCTION outreach_leads_signal_trg() RETURNS trigger AS $$
BEGIN
    IF NEW.is_active IS NOT TRUE THEN
        RETURN NEW;
    END IF;

    IF OLD.pain_score IS NOT NULL AND NEW.pain_score IS NOT NULL
       AND abs(NEW.pain_score - OLD.pain_score) >= 10 THEN
        INSERT INTO outreach_signals (lead_id, type, detail)
        VALUES (NEW.id, 'pain_score_change', jsonb_build_object(
            'old', OLD.pain_score, 'new', NEW.pain_score,
            'delta', NEW.pain_score - OLD.pain_score));
    END IF;

    IF OLD.website_has_chat_widget IS NOT NULL AND NEW.website_has_chat_widget IS NOT NULL
       AND OLD.website_has_chat_widget IS DISTINCT FROM NEW.website_has_chat_widget THEN
        INSERT INTO outreach_signals (lead_id, type, detail)
        VALUES (NEW.id, 'chat_widget_flip', jsonb_build_object(
            'column', 'website_has_chat_widget',
            'has_chat_widget', NEW.website_has_chat_widget,
            'provider', NEW.website_chat_provider));
    END IF;

    IF OLD.has_chatbot IS NOT NULL AND NEW.has_chatbot IS NOT NULL
       AND OLD.has_chatbot IS DISTINCT FROM NEW.has_chatbot THEN
        INSERT INTO outreach_signals (lead_id, type, detail)
        VALUES (NEW.id, 'chat_widget_flip', jsonb_build_object(
            'column', 'has_chatbot',
            'has_chat_widget', NEW.has_chatbot,
            'provider', NEW.website_chat_provider));
    END IF;

    IF NEW.site_dead IS TRUE AND OLD.site_dead IS DISTINCT FROM TRUE THEN
        INSERT INTO outreach_signals (lead_id, type, detail)
        VALUES (NEW.id, 'site_dead', jsonb_build_object('website', NEW.website));
    END IF;

    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_outreach_leads_signals ON leads;
CREATE TRIGGER trg_outreach_leads_signals
    AFTER UPDATE OF pain_score, website_has_chat_widget, has_chatbot, site_dead ON leads
    FOR EACH ROW
    WHEN (
        OLD.pain_score IS DISTINCT FROM NEW.pain_score
        OR OLD.website_has_chat_widget IS DISTINCT FROM NEW.website_has_chat_widget
        OR OLD.has_chatbot IS DISTINCT FROM NEW.has_chatbot
        OR OLD.site_dead IS DISTINCT FROM NEW.site_dead
    )
    EXECUTE FUNCTION outreach_leads_signal_trg();

CREATE OR REPLACE FUNCTION outreach_scan_table_signals(min_interval INTERVAL DEFAULT '5 minutes')
RETURNS INTEGER AS $$
DECLARE
    src RECORD;
    wm TIMESTAMPTZ;
    last_scan TIMESTAMPTZ;
    n_new INTEGER;
    new_wm TIMESTAMPTZ;
    inserted_total INTEGER := 0;
    inserted_now INTEGER;
BEGIN
    FOR src IN SELECT * FROM (VALUES
        ('permit_leads',    'permit'),
        ('violation_leads', 'violation'),
        ('funded_leads',    'funded'),
        ('formd_leads',     'formd')
    ) AS v(tbl, kind)
    LOOP
        INSERT INTO outreach_signal_state (source, last_imported_at)
        VALUES (src.tbl, now()) ON CONFLICT (source) DO NOTHING;

        SELECT last_imported_at, last_scan_at INTO wm, last_scan
        FROM outreach_signal_state WHERE source = src.tbl;

        IF last_scan IS NOT NULL AND last_scan > now() - min_interval THEN
            CONTINUE;
        END IF;

        EXECUTE format('SELECT count(*), max(imported_at) FROM %I WHERE imported_at > $1', src.tbl)
            INTO n_new, new_wm USING wm;

        IF n_new > 0 THEN
            EXECUTE format($q$
                WITH new_rows AS (
                    SELECT id::text AS rid, lower(NULLIF(email, '')) AS em,
                           lower(regexp_replace(regexp_replace(NULLIF(website, ''),
                                 '^https?://(www\.)?', ''), '[/?#].*$', '')) AS host,
                           to_jsonb(t) - 'raw_data' AS row_json
                    FROM %I t WHERE imported_at > $1
                ),
                matches AS (
                    SELECT n.rid, n.row_json, l.id AS lead_id
                    FROM new_rows n
                    JOIN leads l ON l.is_active AND n.em IS NOT NULL AND lower(l.email) = n.em
                    UNION
                    SELECT n.rid, n.row_json, l.id
                    FROM new_rows n
                    JOIN leads l ON l.is_active AND n.host LIKE '%%.%%'
                         AND l.website IS NOT NULL
                         AND lower(regexp_replace(regexp_replace(l.website,
                             '^https?://(www\.)?', ''), '[/?#].*$', '')) = n.host
                )
                INSERT INTO outreach_signals (lead_id, type, detail, dedupe_key)
                SELECT lead_id, %L, jsonb_build_object('source_table', %L,
                       'source_row_id', rid, 'row', row_json), %L || ':' || rid
                FROM matches
                ON CONFLICT (lead_id, type, dedupe_key) WHERE dedupe_key IS NOT NULL DO NOTHING
            $q$, src.tbl, 'signal_' || src.kind, src.tbl, src.tbl)
            USING wm;
            GET DIAGNOSTICS inserted_now = ROW_COUNT;
            inserted_total := inserted_total + inserted_now;
        END IF;

        UPDATE outreach_signal_state
           SET last_imported_at = COALESCE(new_wm, last_imported_at),
               last_scan_at = now()
         WHERE source = src.tbl;
    END LOOP;
    RETURN inserted_total;
END;
$$ LANGUAGE plpgsql;
