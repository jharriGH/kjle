-- KJLE PIPELINE WATCHDOG (2026-12-12) -- additive only.
-- 1) Per-batch pipeline progress tracker (view + nightly summary table)
-- 2) Provider x Niche running total (view + nightly summary table)
-- Nothing here modifies or removes existing data.

-- ---------------------------------------------------------------------------
-- 1) Per-batch (source_file) progress
--    Batch key: leads.source_file. NULL source_file rows created in the last
--    30 days are bucketed per created_at day '(unlabelled) YYYY-MM-DD' so a
--    recent unlabelled ingest still gets watched; older NULLs are pooled in
--    '(unlabelled legacy)' (informational, never STALLED).
--    "due" = rows older than the 24h SLA. A stage stalls when, among due rows,
--    >= 25 rows are missing the stage AND completion is < 90%.
--    Stages:
--      enriched    : enrichment_stage >= 1            (denominator: rows with website)
--      cleaned     : email_cleaned_at IS NOT NULL      (denominator: rows with email)
--      validated   : email_valid set OR status settled (denominator: cleaned rows)
--      classified  : email_provider <> 'unknown'       (denominator: valid-email rows;
--                    legitimately-unclassifiable rows exist, so SLA is 60% here)
-- ---------------------------------------------------------------------------
CREATE OR REPLACE VIEW public.v_pipeline_batch_progress AS
WITH base AS (
  SELECT
    CASE
      WHEN source_file IS NOT NULL AND source_file <> '' THEN source_file
      WHEN created_at > now() - interval '30 days' THEN '(unlabelled) ' || to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD')
      ELSE '(unlabelled legacy)'
    END AS batch,
    created_at,
    (website IS NOT NULL AND website <> '')                               AS has_web,
    (email IS NOT NULL AND email <> '')                                    AS has_email,
    (COALESCE(enrichment_stage, 0) >= 1)                                   AS is_enriched,
    (email_cleaned_at IS NOT NULL)                                         AS is_cleaned,
    (email_valid IS NOT NULL
       OR email_status IN ('valid','invalid','unknown','unconfirmable'))   AS is_settled,
    (email_status = 'valid')                                               AS is_valid_email,
    (email_provider IS NOT NULL AND email_provider <> 'unknown')           AS is_provider,
    (created_at < now() - interval '24 hours')                             AS is_due,
    email_truelist_batch_id
  FROM public.leads
  WHERE COALESCE(is_active, true)
),
agg AS (
  SELECT
    batch,
    count(*)                                                                    AS rows_ingested,
    min(created_at)                                                             AS first_ingested_at,
    max(created_at)                                                             AS last_ingested_at,
    count(*) FILTER (WHERE has_web)                                             AS with_website,
    count(*) FILTER (WHERE has_email)                                           AS with_email,
    count(*) FILTER (WHERE has_web AND is_enriched)                             AS n_enriched,
    count(*) FILTER (WHERE has_email AND is_cleaned)                            AS n_cleaned,
    count(*) FILTER (WHERE has_email AND is_cleaned AND is_settled)             AS n_validated,
    count(*) FILTER (WHERE is_valid_email)                                      AS n_valid_email,
    count(*) FILTER (WHERE is_valid_email AND is_provider)                      AS n_provider_classified,
    -- due (past-SLA) denominators / numerators
    count(*) FILTER (WHERE is_due AND has_web)                                  AS due_web,
    count(*) FILTER (WHERE is_due AND has_web AND is_enriched)                  AS due_enriched,
    count(*) FILTER (WHERE is_due AND has_email)                                AS due_email,
    count(*) FILTER (WHERE is_due AND has_email AND is_cleaned)                 AS due_cleaned,
    count(*) FILTER (WHERE is_due AND has_email AND is_cleaned)                 AS due_validated_den,
    count(*) FILTER (WHERE is_due AND has_email AND is_cleaned AND is_settled)  AS due_validated,
    count(*) FILTER (WHERE is_due AND is_valid_email)                           AS due_valid,
    count(*) FILTER (WHERE is_due AND is_valid_email AND is_provider)           AS due_provider,
    min(created_at) FILTER (WHERE has_web AND NOT is_enriched)                  AS oldest_unenriched_at,
    min(created_at) FILTER (WHERE has_email AND NOT is_cleaned)                 AS oldest_uncleaned_at,
    min(created_at) FILTER (WHERE has_email AND is_cleaned AND NOT is_settled)  AS oldest_unvalidated_at,
    min(created_at) FILTER (WHERE is_valid_email AND NOT is_provider)           AS oldest_unclassified_at,
    count(DISTINCT email_truelist_batch_id)                                     AS truelist_batches
  FROM base
  GROUP BY batch
),
calc AS (
  SELECT a.*,
    round(100.0 * n_enriched            / NULLIF(with_website, 0), 1) AS pct_enriched,
    round(100.0 * n_cleaned             / NULLIF(with_email, 0), 1)   AS pct_cleaned,
    round(100.0 * n_validated           / NULLIF(with_email, 0), 1)   AS pct_validated,
    round(100.0 * n_provider_classified / NULLIF(n_valid_email, 0), 1) AS pct_provider_classified,
    (due_web   >= 25 AND (due_web   - due_enriched)  >= 25 AND due_enriched  < 0.90 * due_web)             AS st_enrich,
    (due_email >= 25 AND (due_email - due_cleaned)   >= 25 AND due_cleaned   < 0.90 * due_email)           AS st_clean,
    (due_validated_den >= 25 AND (due_validated_den - due_validated) >= 25 AND due_validated < 0.90 * due_validated_den) AS st_validate,
    (due_valid >= 25 AND (due_valid - due_provider)  >= 25 AND due_provider  < 0.60 * due_valid)           AS st_classify
  FROM agg a
)
SELECT
  c.batch                              AS source_file,
  c.rows_ingested,
  c.first_ingested_at,
  c.last_ingested_at,
  c.with_website, c.with_email, c.n_valid_email,
  c.n_enriched, c.n_cleaned, c.n_validated, c.n_provider_classified,
  c.pct_enriched, c.pct_cleaned, c.pct_validated, c.pct_provider_classified,
  round(EXTRACT(epoch FROM now() - LEAST(
      COALESCE(c.oldest_unenriched_at,  'infinity'::timestamptz),
      COALESCE(c.oldest_uncleaned_at,   'infinity'::timestamptz),
      COALESCE(c.oldest_unvalidated_at, 'infinity'::timestamptz),
      COALESCE(c.oldest_unclassified_at,'infinity'::timestamptz))) / 3600.0, 1) AS oldest_stuck_row_age_h,
  c.truelist_batches,
  ci.status                            AS csv_import_status,
  ci.rows_imported                     AS csv_rows_imported,
  (c.batch NOT LIKE '(unlabelled legacy)' AND (c.st_enrich OR c.st_clean OR c.st_validate OR c.st_classify)) AS stalled,
  CASE WHEN c.batch = '(unlabelled legacy)' THEN NULL
       WHEN c.st_enrich   THEN 'enriched'
       WHEN c.st_clean    THEN 'email_cleaned'
       WHEN c.st_validate THEN 'validated'
       WHEN c.st_classify THEN 'provider_classified' END AS stuck_stage,
  CASE WHEN c.batch = '(unlabelled legacy)' THEN NULL
       WHEN c.st_enrich   THEN (c.due_web   - c.due_enriched)
       WHEN c.st_clean    THEN (c.due_email - c.due_cleaned)
       WHEN c.st_validate THEN (c.due_validated_den - c.due_validated)
       WHEN c.st_classify THEN (c.due_valid - c.due_provider) END AS stuck_rows,
  CASE WHEN c.batch = '(unlabelled legacy)' THEN NULL
       WHEN c.st_enrich   THEN round(EXTRACT(epoch FROM now() - c.oldest_unenriched_at)/3600.0, 1)
       WHEN c.st_clean    THEN round(EXTRACT(epoch FROM now() - c.oldest_uncleaned_at)/3600.0, 1)
       WHEN c.st_validate THEN round(EXTRACT(epoch FROM now() - c.oldest_unvalidated_at)/3600.0, 1)
       WHEN c.st_classify THEN round(EXTRACT(epoch FROM now() - c.oldest_unclassified_at)/3600.0, 1) END AS stuck_age_h
FROM calc c
LEFT JOIN LATERAL (SELECT status, rows_imported FROM public.csv_imports x
                   WHERE x.filename = c.batch ORDER BY x.created_at DESC LIMIT 1) ci ON true;

CREATE TABLE IF NOT EXISTS public.pipeline_batch_progress (
  source_file              text PRIMARY KEY,
  rows_ingested            bigint,
  first_ingested_at        timestamptz,
  last_ingested_at         timestamptz,
  with_website             bigint,
  with_email               bigint,
  n_valid_email            bigint,
  n_enriched               bigint,
  n_cleaned                bigint,
  n_validated              bigint,
  n_provider_classified    bigint,
  pct_enriched             numeric,
  pct_cleaned              numeric,
  pct_validated            numeric,
  pct_provider_classified  numeric,
  oldest_stuck_row_age_h   numeric,
  truelist_batches         bigint,
  csv_import_status        text,
  csv_rows_imported        integer,
  stalled                  boolean,
  stuck_stage              text,
  stuck_rows               bigint,
  stuck_age_h              numeric,
  refreshed_at             timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_pbp_stalled ON public.pipeline_batch_progress (stalled) WHERE stalled;

-- Run history of the integrity check (one row per nightly run) -- lets the digest
-- detect the checker itself going stale.
CREATE TABLE IF NOT EXISTS public.pipeline_integrity_runs (
  id            bigserial PRIMARY KEY,
  ran_at        timestamptz NOT NULL DEFAULT now(),
  batches       integer,
  stalled_count integer,
  stalled       jsonb,
  alerted       boolean DEFAULT false
);

CREATE OR REPLACE FUNCTION public.refresh_pipeline_batch_progress()
RETURNS integer LANGUAGE plpgsql AS $$
DECLARE n integer;
BEGIN
  SET LOCAL statement_timeout = 0;
  CREATE TEMP TABLE _pbp ON COMMIT DROP AS SELECT * FROM public.v_pipeline_batch_progress;
  DELETE FROM public.pipeline_batch_progress;
  INSERT INTO public.pipeline_batch_progress (
    source_file, rows_ingested, first_ingested_at, last_ingested_at, with_website, with_email, n_valid_email,
    n_enriched, n_cleaned, n_validated, n_provider_classified, pct_enriched, pct_cleaned, pct_validated,
    pct_provider_classified, oldest_stuck_row_age_h, truelist_batches, csv_import_status, csv_rows_imported,
    stalled, stuck_stage, stuck_rows, stuck_age_h)
  SELECT source_file, rows_ingested, first_ingested_at, last_ingested_at, with_website, with_email, n_valid_email,
    n_enriched, n_cleaned, n_validated, n_provider_classified, pct_enriched, pct_cleaned, pct_validated,
    pct_provider_classified, oldest_stuck_row_age_h, truelist_batches, csv_import_status, csv_rows_imported,
    stalled, stuck_stage, stuck_rows, stuck_age_h
  FROM _pbp;
  GET DIAGNOSTICS n = ROW_COUNT;
  RETURN n;
END $$;

-- ---------------------------------------------------------------------------
-- 2) Provider x Niche running total (ACTIVE leads)
--    Vertical = first matching keyword bucket (priority order matters: specific
--    trades before generic Construction) over niche_slug/category/search_keyword/niche_raw.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE VIEW public.v_provider_niche_summary AS
WITH t AS (
  SELECT
    lower(concat_ws(' ', niche_slug, category, search_keyword, niche_raw)) AS txt,
    website_has_contact_form, email_provider
  FROM public.leads
  WHERE is_active = true
),
b AS (
  SELECT
    CASE
      WHEN btrim(txt) = '' THEN '(unspecified)'
      WHEN txt ~ 'roof'                                                   THEN 'Roofing'
      WHEN txt ~ 'hvac|heating|air.?condition|furnace'                    THEN 'HVAC'
      WHEN txt ~ 'plumb'                                                  THEN 'Plumbing'
      WHEN txt ~ 'electric'                                               THEN 'Electrician'
      WHEN txt ~ 'pest|termite|exterminat'                                THEN 'Pest Control'
      WHEN txt ~ 'dent|orthodont'                                         THEN 'Dental'
      WHEN txt ~ 'medic|health|doctor|clinic|chiropract|physician|therap|med.?spa|optomet|veterin|hospital|physio|wellness' THEN 'Medical/Health'
      WHEN txt ~ 'real.?estate|realtor|property.?manag|realty|mortgage'   THEN 'Real Estate'
      WHEN txt ~ 'salon|beauty|barber|hair|nail|spa\y|cosmetic|esthetic|makeup|tattoo' THEN 'Salon/Beauty'
      WHEN txt ~ 'restaurant|food|cafe|coffee|bakery|catering|pizza|bar\y|grill|diner|bistro' THEN 'Restaurant/Food'
      WHEN txt ~ 'legal|law\y|lawyer|attorney|solicitor|notary'           THEN 'Legal'
      WHEN txt ~ 'insur'                                                  THEN 'Insurance'
      WHEN txt ~ 'auto|car\y|vehicle|tire|mechanic|collision|towing|body.?shop' THEN 'Automotive'
      WHEN txt ~ 'landscap|lawn|garden|tree.?service|irrigation|turf'     THEN 'Landscaping/Lawn'
      WHEN txt ~ 'clean|janitor|maid|carpet|pressure.?wash|window.?wash'  THEN 'Cleaning'
      WHEN txt ~ 'fitness|gym|yoga|pilates|crossfit|personal.?train|martial|dance|studio' THEN 'Fitness'
      WHEN txt ~ 'photo|video|film|cinema'                                THEN 'Photography/Video'
      WHEN txt ~ 'market|agency|advertis|seo\y|branding|design|media|web.?dev' THEN 'Marketing/Agency'
      WHEN txt ~ 'account|tax|bookkeep|cpa\y|financ|wealth|advisor|payroll|invest' THEN 'Accounting/Finance'
      WHEN txt ~ 'construct|contractor|builder|concrete|remodel|renovat|paving|masonry|carpent|fenc|siding|framing|drywall|paint|flooring|general' THEN 'Construction/Contractors'
      WHEN txt ~ 'retail|store|shop|boutique|furniture|jewel|apparel|clothing|mattress' THEN 'Retail'
      ELSE 'Other'
    END AS vertical,
    website_has_contact_form, email_provider
  FROM t
)
SELECT
  vertical,
  count(*)                                                                    AS total,
  count(*) FILTER (WHERE website_has_contact_form)                            AS contact_forms,
  count(*) FILTER (WHERE email_provider = 'google_workspace')                 AS google_workspace,
  count(*) FILTER (WHERE email_provider = 'office365')                        AS office365,
  count(*) FILTER (WHERE email_provider = 'self_hosted')                      AS self_hosted,
  count(*) FILTER (WHERE email_provider = 'gmail_consumer')                   AS gmail_consumer,
  count(*) FILTER (WHERE email_provider IN ('yahoo','ms_consumer','apple'))   AS personal_other,
  count(*) FILTER (WHERE email_provider IS NULL
                      OR email_provider NOT IN ('google_workspace','office365','self_hosted','gmail_consumer','yahoo','ms_consumer','apple')) AS unknown_other
FROM b
GROUP BY vertical;

CREATE TABLE IF NOT EXISTS public.provider_niche_summary (
  vertical          text PRIMARY KEY,
  total             bigint,
  contact_forms     bigint,
  google_workspace  bigint,
  office365         bigint,
  self_hosted       bigint,
  gmail_consumer    bigint,
  personal_other    bigint,
  unknown_other     bigint,
  refreshed_at      timestamptz NOT NULL DEFAULT now()
);

CREATE OR REPLACE FUNCTION public.refresh_provider_niche_summary()
RETURNS integer LANGUAGE plpgsql AS $$
DECLARE n integer;
BEGIN
  SET LOCAL statement_timeout = 0;
  CREATE TEMP TABLE _pns ON COMMIT DROP AS SELECT * FROM public.v_provider_niche_summary;
  DELETE FROM public.provider_niche_summary;
  INSERT INTO public.provider_niche_summary (vertical,total,contact_forms,google_workspace,office365,self_hosted,gmail_consumer,personal_other,unknown_other)
  SELECT vertical,total,contact_forms,google_workspace,office365,self_hosted,gmail_consumer,personal_other,unknown_other FROM _pns;
  GET DIAGNOSTICS n = ROW_COUNT;
  RETURN n;
END $$;

-- RLS parity with other internal tables: service role only.
ALTER TABLE public.pipeline_batch_progress  ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.pipeline_integrity_runs  ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.provider_niche_summary   ENABLE ROW LEVEL SECURITY;
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE tablename='pipeline_batch_progress' AND policyname='service_role_all') THEN
    CREATE POLICY service_role_all ON public.pipeline_batch_progress TO service_role USING (true);
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE tablename='pipeline_integrity_runs' AND policyname='service_role_all') THEN
    CREATE POLICY service_role_all ON public.pipeline_integrity_runs TO service_role USING (true);
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE tablename='provider_niche_summary' AND policyname='service_role_all') THEN
    CREATE POLICY service_role_all ON public.provider_niche_summary TO service_role USING (true);
  END IF;
END $$;
