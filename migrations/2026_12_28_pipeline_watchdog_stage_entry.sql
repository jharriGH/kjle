-- KJLE PIPELINE WATCHDOG: STALENESS FROM STAGE ENTRY (2026-12-28) -- additive (CREATE OR REPLACE VIEW, same columns).
-- Problem: is_due / oldest_* measured age from created_at, so OLD leads whose email was just
-- backfilled (csv fill-on-conflict) counted as "stalled" immediately -> false RED for the recovery.
-- Fix: stage_at = GREATEST(created_at, COALESCE(updated_at, created_at)) = when the row last
-- changed (backfill / stage write), used for the 24h SLA and the oldest-stuck ages. A genuine
-- stall (rows untouched >24h and not progressing) still trips: stage_at stops moving.
-- Stall thresholds (>=25 rows, <90% / <60% completion) are unchanged. Reported ages
-- (stuck_age_h, oldest_stuck_row_age_h) now also read from stage_at.
-- Apply, then: SELECT public.refresh_pipeline_batch_progress();

-- CREATE OR REPLACE VIEW, same columns).
-- email_provider='unknown' (and catch_all/role/etc) is a TERMINAL TrueList verdict, not pending:
-- a row counts as provider-classified when email_provider IS NOT NULL. Only NULL = still pending.
-- Rows with no (blank/whitespace) email are excluded from clean/validate/classify via has_email.
-- Stall rule unchanged: past-24h-SLA rows, >=25 missing the stage, completion below threshold.

CREATE OR REPLACE VIEW public.v_pipeline_batch_progress AS
WITH base AS (
  SELECT
    CASE
      WHEN source_file IS NOT NULL AND source_file <> '' THEN source_file
      WHEN created_at > now() - interval '30 days' THEN '(unlabelled) ' || to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD')
      ELSE '(unlabelled legacy)'
    END AS batch,
    created_at,
    GREATEST(created_at, COALESCE(updated_at, created_at))                 AS stage_at,
    (website IS NOT NULL AND website <> '')                               AS has_web,
    (email IS NOT NULL AND btrim(email) <> '')                             AS has_email,
    (COALESCE(enrichment_stage, 0) >= 1)                                   AS is_enriched,
    (email_cleaned_at IS NOT NULL)                                         AS is_cleaned,
    (email_valid IS NOT NULL
       OR email_status IN ('valid','invalid','unknown','unconfirmable'))   AS is_settled,
    (email_status = 'valid')                                               AS is_valid_email,
    (email_provider IS NOT NULL)                                           AS is_provider,
    (GREATEST(created_at, COALESCE(updated_at, created_at)) < now() - interval '24 hours') AS is_due,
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
    min(stage_at) FILTER (WHERE has_web AND NOT is_enriched)                  AS oldest_unenriched_at,
    min(stage_at) FILTER (WHERE has_email AND NOT is_cleaned)                 AS oldest_uncleaned_at,
    min(stage_at) FILTER (WHERE has_email AND is_cleaned AND NOT is_settled)  AS oldest_unvalidated_at,
    min(stage_at) FILTER (WHERE is_valid_email AND NOT is_provider)           AS oldest_unclassified_at,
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

