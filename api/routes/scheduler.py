"""
Scheduled Automation — APScheduler Cron Jobs
KJLE - King James Lead Empire
Routes: /kjle/v1/scheduler/*

5 background jobs registered at startup via setup_scheduler():
  1. classify_segments    — every 6 hours
  2. enrich_stage1        — every 12 hours
  3. cost_digest          — daily at 08:00 UTC
  4. stale_cleanup        — daily at 02:00 UTC
  5. email_clean_nightly  — daily at 00:00 UTC (midnight), runs up to 7 hours
  5a. email_clean_midday  — daily at 12:00 UTC, same logic (2nd daily run)
                            ~16,800 emails/night at 1.5s/email

Call setup_scheduler() inside FastAPI lifespan (main.py).
"""

import asyncio
import csv
import gc
from collections import deque
import io
import logging
import os
import resource
import time
import urllib.parse
import zipfile
from datetime import datetime, timezone, timedelta, date
from typing import Optional

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from fastapi import APIRouter, HTTPException, Query

from ..database import get_db, get_db_batch
from ..lib import cost_guard
from .segments_engine import _classify_lead
from .enrichment import _extract_schema_types
from .webhooks import fire_event
from .enrichment_email_clean import (
    TruelistTransientError as ec_TruelistTransientError,
    select_uncleaned_leads as ec_select_uncleaned_leads,
    select_revalidation_leads as ec_select_revalidation_leads,
    submit_batch as ec_submit_batch,
    poll_batch as ec_poll_batch,
    ingest_batch_result as ec_ingest_batch_result,
    _get_truelist_api_key as ec_get_truelist_api_key,
    requeue_batch_leads as ec_requeue_batch_leads,
    STUCK_RECOVERY_AFTER_H as EC_STUCK_RECOVERY_AFTER_H,
    STUCK_FAIL_AFTER_H as EC_STUCK_FAIL_AFTER_H,
    TERMINAL_FAILED_STATES as EC_TERMINAL_FAILED_STATES,
)
from .health_watchdog import run_watchdog as _hw_run_watchdog
from .website_audit import (
    _fetch_html_free as wa_fetch_html_free,
    _fetch_html_free_with_status as wa_fetch_html_free_with_status,
    _parse_signals_full as wa_parse_signals_full,
    _FULL_AUDIT_COLUMNS as WA_FULL_AUDIT_COLUMNS,
    WEBSITE_AUDIT_RESPECT_ROBOTS,
    _check_robots_allowed as wa_check_robots_allowed,
    _verify_name_website as wa_verify_name_website,
    _extract_title_text as wa_extract_title_text,
    _extract_h1_text as wa_extract_h1_text,
)

logger = logging.getLogger(__name__)

router = APIRouter()

# ─────────────────────────────────────────────────────────────────────────────
# Constants
# ─────────────────────────────────────────────────────────────────────────────

SCHEDULER_LOG_TABLE  = "scheduler_log"
ENRICH_MIN_PAIN      = 0        # Stage 1 is free — run on all leads with websites
STALE_DAYS           = 180
STALE_MAX_PAIN       = 30

# Stage 3 / Stage 4 nightly defaults — all overridable via admin_settings
ENRICH_STAGE3_LIMIT        = 25     # leads per nightly run
ENRICH_STAGE3_MIN_PAIN     = 60     # pain gate
ENRICH_STAGE3_DAILY_BUDGET = 0.10   # USD — hard stop if exceeded
ENRICH_STAGE4_LIMIT        = 10     # leads per nightly run
ENRICH_STAGE4_MIN_PAIN     = 75     # pain gate
ENRICH_STAGE4_DAILY_BUDGET = 0.05   # USD — hard stop if exceeded
OUTSCRAPER_COST_PER_LEAD   = 0.002
FIRECRAWL_COST_PER_LEAD    = 0.005

# Email clean nightly — Render Starter safe limit
# ~36min per 1,000 leads — 2,500 fits within 90min Starter window
EMAIL_CLEAN_NIGHTLY_LIMIT  = 2_500  # safe for Render Starter
EMAIL_CLEAN_PAGE_SIZE      = 1_000  # Supabase max rows per request
EMAIL_CLEAN_NIGHTLY_SLEEP  = 1.5    # seconds between each Truelist request
EMAIL_CLEAN_TRUELIST_URL   = "https://api.truelist.io/api/v1/verify_inline"
EMAIL_CLEAN_MAX_RETRIES    = 3
EMAIL_CLEAN_RETRY_BACKOFF  = 3.0    # seconds to wait on 429
# KJLE_THROUGHPUT_50K (2026-12-11): nightly Truelist submission cap + pacing.
# Backlog order is unchanged: never-cleaned leads (email_cleaned_at IS NULL) first,
# then 90d-old 'unknown' re-validation top-up. Override via admin_settings
# key email_clean_daily_cap. Truelist hard cap is 1 request/sec -> every
# submission chunk is spaced >= EMAIL_CLEAN_SUBMIT_MIN_INTERVAL_S apart.
# Ramp 2026-12-28: 50k -> 75k/night (next step 100k). Pacing below keeps submissions
# under the TrueList rate limiter (>=1s between submissions, 429 backoff in poll).
EMAIL_CLEAN_DAILY_CAP_DEFAULT      = 75_000
EMAIL_CLEAN_SUBMIT_MIN_INTERVAL_S  = 1.0

# Website audit nightly — free httpx path, no Firecrawl cost
WEBSITE_AUDIT_NIGHTLY_LIMIT       = 15_000  # leads per run, overridable via admin_settings
WEBSITE_AUDIT_NIGHTLY_SUB_BATCH   = 500     # sub-batch page size for DB queries
WEBSITE_AUDIT_NIGHTLY_SLEEP       = 0.5     # seconds between sub-batches (legacy; unused in concurrent path)
WEBSITE_AUDIT_NIGHTLY_MAX_SECONDS = 21_600  # hard time ceiling: 6 hours
WEBSITE_AUDIT_CONCURRENCY         = 10      # concurrent leads; overridable via admin_settings
WEBSITE_AUDIT_FETCH_CHUNK         = 500     # leads fetched per chunk; overridable via admin_settings key "website_audit_fetch_chunk"
WEBSITE_AUDIT_RSS_LIMIT_MB        = 1_400   # RSS ceiling (MB) for safety valve; overridable via admin_settings key "website_audit_rss_limit_mb"

# PageSpeed nightly — keyed API, 25k/day free with key (2 calls/lead)
PAGESPEED_NIGHTLY_LIMIT       = 12_000  # leads per run (12k x 2 calls = 24k = real daily cap)
PAGESPEED_NIGHTLY_SLEEP       = 0.4     # seconds between leads (~1 req/sec sustained)
PAGESPEED_NIGHTLY_MAX_SECONDS = 21_600  # 6h ceiling, same as website_audit
PAGESPEED_DAILY_CAP           = 24_000  # stop before hitting 25k/day free limit
PAGESPEED_HTTP_TIMEOUT        = 30.0    # seconds per request
PAGESPEED_BACKOFF_INITIAL     = 30.0    # seconds for first 500 backoff
PAGESPEED_BACKOFF_MAX         = 180.0   # cap at 3 minutes
PAGESPEED_SPIKE_THRESHOLD     = 20      # consecutive all-500 calls before spike sleep
PAGESPEED_SPIKE_SLEEP         = 300.0   # 5-min recovery sleep on 500 spike
PAGESPEED_CONCURRENCY         = 12      # concurrent leads; overridable via admin_settings

# Axe scan nightly — cheap DB inserts only (VPS daemon does the actual scanning)
AXE_QUEUE_TARGET          = 5_000   # top-up ceiling; overridable via admin_settings key "axe_queue_target"
AXE_SCAN_NIGHTLY_MAX_SECONDS = 300     # 5-minute ceiling (OFFSET makes this fast; long run = bug signal)
AXE_SCAN_FETCH_CHUNK      = 2_000   # leads fetched per chunk

# Provider classify nightly — TIER-1 string-match, no DNS
# Reduced from 20k to 5k as a batch-size safety buffer. KJLE_SCHEDULER_FIX
# (2026-11-19): this job's TRUST SELECT/UPDATE statements were still hitting
# 57014 at 5k rows/batch even with idx_leads_provider_classify_candidate (an
# index prune Nov 17 + a matched-index attempt Nov 18 did not fix it) — the
# real ceiling was service_role's statement_timeout, now raised to 600s via
# ALTER ROLE, paired with get_db_batch()'s matching client-side timeout.
PROVIDER_CLASSIFY_BATCH_SIZE   = 5_000    # rows per SELECT (bounded)
PROVIDER_CLASSIFY_UPDATE_CHUNK = 500      # IDs per UPDATE .in_() call
PROVIDER_CLASSIFY_MAX_ITER     = 20       # iteration guard (~400k rows max)

# RDAP domain-expiry nightly — fills domain_expires/age/expired/expiring_soon
RDAP_NIGHTLY_LIMIT       = 3_000   # leads per run; overridable via admin_settings 'rdap_nightly_limit'
RDAP_CONCURRENCY         = 3       # keep LOW — RDAP servers rate-limit aggressively
RDAP_NIGHTLY_MAX_SECONDS = 3_600   # 1h ceiling; overridable via admin_settings 'rdap_max_seconds'
RDAP_FETCH_CHUNK         = 200     # leads fetched per chunk
RDAP_HTTP_TIMEOUT        = 10.0    # seconds per request
RDAP_EXPIRING_SOON_DAYS  = 60      # domain_expiring_soon = expires within this many days

# Email trust derivation — role local-parts (applies when email_status='unknown')
_TRUST_ROLE_LOCAL_PARTS: frozenset = frozenset({
    "info", "sales", "admin", "contact", "office", "support", "billing",
    "hello", "team", "service", "help", "marketing", "enquiries", "inquiries",
    "mail", "noreply", "no-reply", "accounts", "hr", "jobs", "careers",
    "press", "media", "webmaster", "postmaster",
})

# Tier-1 domain → provider (consumer free-mail + ISP; no DNS needed)
_PROVIDER_TIER1_MAP: dict = {
    "gmail.com": "gmail_consumer",      "googlemail.com": "gmail_consumer",
    "hotmail.com": "ms_consumer",       "outlook.com": "ms_consumer",
    "live.com": "ms_consumer",          "msn.com": "ms_consumer",
    "hotmail.co.uk": "ms_consumer",     "outlook.co.uk": "ms_consumer",
    "live.co.uk": "ms_consumer",        "hotmail.fr": "ms_consumer",
    "yahoo.com": "yahoo",               "ymail.com": "yahoo",
    "aol.com": "yahoo",                 "rocketmail.com": "yahoo",
    "yahoo.co.uk": "yahoo",             "yahoo.ca": "yahoo",
    "icloud.com": "apple",              "me.com": "apple",
    "mac.com": "apple",
    "comcast.net": "other",             "verizon.net": "other",
    "att.net": "other",                 "sbcglobal.net": "other",
    "cox.net": "other",                 "charter.net": "other",
    "spectrum.net": "other",            "earthlink.net": "other",
    "bellsouth.net": "other",           "roadrunner.com": "other",
    "frontier.com": "other",            "optonline.net": "other",
    "windstream.net": "other",
}

JOB_DEFINITIONS = {
    "classify_segments": {
        "description": "Auto-classify all active leads into hot/warm/cold segments",
        "schedule":    "Every 6 hours",
        "trigger":     "interval",
    },
    "enrich_stage1": {
        "description": "Auto-enrich unenriched Stage 0 leads via free website scrape — batch size tunable via admin_settings.enrich_batch_size (default 1000)",
        "schedule":    "Every 12 hours",
        "trigger":     "interval",
    },
    "cost_digest": {
        "description": "Daily cost digest: today's spend by service, guardrail check, fires webhook",
        "schedule":    "Daily at 08:00 UTC",
        "trigger":     "cron",
    },
    "stale_cleanup": {
        "description": "Soft-delete unenriched low-pain leads older than 180 days",
        "schedule":    "Daily at 02:00 UTC",
        "trigger":     "cron",
    },
    "email_clean_nightly": {
        "description": "Nightly Truelist bulk-batch submitter — submits N x 25K batches via POST /api/v1/batches (midnight UTC)",
        "schedule":    "Daily at 00:00 UTC",
        "trigger":     "cron",
    },
    "email_clean_midday": {
        "description": "Second daily Truelist bulk-batch submitter (12h offset from email_clean_nightly) - same selector, excludes leads already stamped with a batch id",
        "schedule":    "Daily at 12:00 UTC",
        "trigger":     "cron",
    },
    "email_clean_poll_batches": {
        "description": "Polls in-flight Truelist batches every 30 min, ingests annotated CSV when completed",
        "schedule":    "Every 30 minutes",
        "trigger":     "interval",
    },
    "enrich_stage3_nightly": {
        "description": "Nightly Outscraper Google Maps enrichment — Stage 1 leads, pain >= 60, budget-guarded",
        "schedule":    "Daily at 01:00 UTC",
        "trigger":     "cron",
    },
    "enrich_stage4_nightly": {
        "description": "Nightly Firecrawl deep enrichment — Stage 3 leads, pain >= 75, budget-guarded",
        "schedule":    "Daily at 03:00 UTC",
        "trigger":     "cron",
    },
    "daily_cost_report": {
        "description": "Daily cost + lead-pipeline digest emailed via Resend (rolling 24h)",
        "schedule":    "Daily at 16:00 UTC (09:00 PDT / 08:00 PST)",
        "trigger":     "cron",
    },
    "fed_dnc_refresh_monthly": {
        "description": "Refresh fed_dnc_list table from /opt/fed_dnc_latest.zip — warns and skips if file missing",
        "schedule":    "1st of every month at 04:00 UTC",
        "trigger":     "cron",
    },
    "nanpa_refresh_monthly": {
        "description": "Refresh nanpa_blocked_prefixes table from /opt/nanpa_latest.csv — warns and skips if file missing",
        "schedule":    "1st of every month at 04:30 UTC",
        "trigger":     "cron",
    },
    "tcpa_refresh_weekly": {
        "description": "Refresh tcpa_litigators table from active TCPA list provider — dormant-safe if env vars empty; emails weekly delta digest",
        "schedule":    "Weekly on Sunday at 04:00 UTC",
        "trigger":     "cron",
    },
    "website_audit_nightly": {
        "description": "Nightly free-path website audit — bulk-fills WebSignalz signals (~22) for leads where last_audited_at IS NULL, pain_score DESC; no Firecrawl cost",
        "schedule":    "Daily at 05:30 UTC",
        "trigger":     "cron",
    },
    "pagespeed_nightly": {
        "description": "Nightly PageSpeed Insights bulk-fill (WebSignalz Phase 2) — mobile+desktop scores + LCP/CLS/TBT + mobile_friendly for leads where pagespeed_checked_at IS NULL; paced w/ 500-backoff + daily cap",
        "schedule":    "Daily at 07:30 UTC",
        "trigger":     "cron",
    },
    "axe_scan_nightly": {
        "description": "Nightly axe accessibility scan enqueue (WebSignalz Phase 3) — top-up scan_jobs to AXE_QUEUE_TARGET; inserts at priority=1 (low); VPS daemon does the actual scanning",
        "schedule":    "Daily at 04:00 UTC",
        "trigger":     "cron",
    },
    "provider_classify_nightly": {
        "description": "Nightly TIER-1 email provider classifier — string-match of consumer/ISP domains (no DNS) for valid leads with email_provider='unknown'",
        "schedule":    "Daily at 03:30 UTC",
        "trigger":     "cron",
    },
    "rdap_domain_check": {
        "description": "Nightly RDAP domain-expiry fill — populates domain_expires, domain_age_days, domain_expired, domain_expiring_soon for active leads with websites; deepens pain scoring at zero cost",
        "schedule":    "Daily at 07:00 UTC",
        "trigger":     "cron",
    },
    "pipeline_watchdog_hourly": {
        "description": "Hourly pipeline health snapshot + alert on first-red transition",
        "schedule":    "Hourly at :20",
        "trigger":     "cron",
    },
    "pipeline_watchdog_digest": {
        "description": "Daily pipeline health digest email (08:45 America/Los_Angeles)",
        "schedule":    "Daily at 08:45 America/Los_Angeles",
        "trigger":     "cron",
    },
}


# ── Federal DNC + NANPA refresh paths (Phase 4 Layer 1) ──────────────────────
# Both source files live on the Render disk and are refreshed out-of-band
# (FCC subscriber portal for DNC, NANPA monthly download for prefixes).
# Until Jim's FCC registration is approved, fed_dnc_latest.zip will not
# exist — the job logs a warning and exits status=skipped (NOT failed).
FED_DNC_FILE = os.environ.get("FED_DNC_FILE_PATH", "/opt/fed_dnc_latest.zip")
NANPA_FILE   = os.environ.get("NANPA_FILE_PATH",   "/opt/nanpa_latest.csv")
FED_DNC_UPSERT_CHUNK = 5_000
NANPA_UPSERT_CHUNK   = 2_000


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _today_iso() -> str:
    return date.today().isoformat()


async def _log_job(
    job_name: str,
    leads_processed: int = 0,
    hot: int = 0,
    warm: int = 0,
    cold: int = 0,
    duration_seconds: float = 0.0,
    status: str = "success",
    notes: Optional[str] = None,
) -> None:
    """Inserts a scheduler_log record. Silently absorbs failures."""
    db = get_db()
    try:
        db.table(SCHEDULER_LOG_TABLE).insert({
            "job_name":         job_name,
            "leads_processed":  leads_processed,
            "hot":              hot,
            "warm":             warm,
            "cold":             cold,
            "duration_seconds": round(duration_seconds, 3),
            "status":           status,
            "notes":            notes,
            "ran_at":           _now_iso(),
        }).execute()
    except Exception as e:
        logger.error(f"scheduler_log write failed for job '{job_name}': {e}")


def _safe_float(val, default=0.0) -> float:
    try:
        return float(val) if val is not None else default
    except (TypeError, ValueError):
        return default


def _safe_int(val, default=0) -> int:
    try:
        return int(val) if val is not None else default
    except (TypeError, ValueError):
        return default



# ─────────────────────────────────────────────────────────────────────────────
# Job 1 — Auto-Classify Segments (every 6 hours)
# ─────────────────────────────────────────────────────────────────────────────

async def job_classify_segments() -> dict:
    """
    Chunked-UPDATE classifier (v3 — rewritten 2026-05-09).

    For each target segment we run a SELECT→UPDATE-by-id loop until convergence.
    Each chunk SELECTs up to CHUNK_SIZE ids that match the pain filter AND do
    NOT already carry the target label, then issues an UPDATE-by-id-list. This
    avoids the Postgres statement_timeout that killed an earlier "single bulk
    UPDATE per segment" attempt on the ~400K COLD row set: by-id UPDATEs hit
    the primary-key index and complete in well under the per-statement budget.

    The negative-label filter (`neq("segment_label", target)`) is what makes the
    loop converge — once a row is updated it falls out of subsequent SELECTs.

    Threshold logic MIRRORS api/routes/segments_engine.py::_classify_lead:
      HOT:  pain_score >= 30
      WARM: 15 <= pain_score < 30
      COLD: pain_score < 15
    Leads with NULL pain_score are skipped (no filter matches them) and their
    segment_label stays unchanged. Cross-file dependency: thresholds are
    duplicated here. If you change thresholds in segments_engine.py, update
    these chunks too. See the landmine breadcrumb in segments_engine.py.
    """
    job_name = "classify_segments"
    CHUNK_SIZE = min(int(os.getenv("CLASSIFY_CHUNK_SIZE", "2000")), 2000)
    logger.info(f"[{job_name}] Starting (chunked-UPDATE mode, chunk={CHUNK_SIZE})...")
    t_start = time.monotonic()

    # KJLE_SCHEDULER_FIX (2026-11-19): the HOT SELECT chunk 0 / chunked UPDATE
    # here were hitting 57014 on cold-cache planner runs over leads (1.26M
    # rows). service_role's DB-side statement_timeout is now 600s (ALTER
    # ROLE); get_db_batch() matches that client-side so it isn't aborted at
    # the old 30s client timeout before the DB ceiling can be reached.
    db = get_db_batch()
    now_iso = _now_iso()
    counts = {"hot": 0, "warm": 0, "cold": 0}

    def _apply_pain_filter(query, label: str):
        if label == "hot":
            return query.gte("pain_score", 30).neq("pain_score", 50)
        if label == "warm":
            return query.gte("pain_score", 15).lt("pain_score", 30)
        return query.lt("pain_score", 15)  # cold

    async def _classify_one(label: str) -> int:
        """
        Cursor-paginate then range-UPDATE per chunk. We avoid IN(ids) on the
        UPDATE because PostgREST/gateway URL length caps below 1000 UUIDs
        (~37KB serialized) — a probe at /scheduler/diag/classify-select
        confirmed UPDATE-by-IN-1000 returns "JSON could not be generated"
        while UPDATE-by-id-range with the same pain filter succeeds.

        Each chunk: SELECT 1000 ids in order, take first/last as bounds, then
        UPDATE WHERE pain-filter AND id BETWEEN first AND last. Since the
        pain filter is the same on SELECT and UPDATE, the row set is
        identical — total += len(rows) is exact.
        Cursor moves forward via gt(id, prev_last) so chunks don't overlap.
        """
        total = 0
        chunk_idx = 0
        last_id_cursor: Optional[str] = None
        while True:
            sel = db.table("leads").select("id").eq("is_active", True)
            sel = _apply_pain_filter(sel, label)
            sel = sel.or_(f"segment_label.is.null,segment_label.neq.{label}")
            if last_id_cursor is not None:
                sel = sel.gt("id", last_id_cursor)
            sel = sel.order("id", desc=False).limit(CHUNK_SIZE)
            try:
                rows = sel.execute().data or []
            except Exception as e:
                logger.error(f"[{job_name}] {label.upper()} SELECT chunk {chunk_idx} failed: {e}")
                raise
            if not rows:
                break
            first_id = rows[0]["id"]
            last_id  = rows[-1]["id"]
            try:
                upd = (
                    db.table("leads")
                    .update({"segment_label": label, "segmented_at": now_iso})
                    .eq("is_active", True)
                )
                upd = _apply_pain_filter(upd, label)
                upd = upd.or_(f"segment_label.is.null,segment_label.neq.{label}")
                upd = upd.gte("id", first_id).lte("id", last_id)
                upd.execute()
            except Exception as e:
                logger.error(f"[{job_name}] {label.upper()} UPDATE chunk {chunk_idx} failed (skipping): {e}")
                last_id_cursor = last_id  # advance cursor so the loop doesn't stall
                chunk_idx += 1
                await asyncio.sleep(0)
                continue
            total += len(rows)
            last_id_cursor = last_id
            chunk_idx += 1
            if chunk_idx % 25 == 0:
                logger.info(f"[{job_name}] {label.upper()} progress: {total:,} rows ({chunk_idx} chunks)")
            await asyncio.sleep(0)  # cooperative yield
        logger.info(f"[{job_name}] {label.upper()} done: {total:,} rows in {chunk_idx} chunks")
        return total

    try:
        counts["hot"]  = await _classify_one("hot")
        counts["warm"] = await _classify_one("warm")
        counts["cold"] = await _classify_one("cold")
    except Exception as e:
        duration = time.monotonic() - t_start
        logger.error(f"[{job_name}] Chunked UPDATE failed: {e}")
        await _log_job(
            job_name,
            leads_processed=sum(counts.values()),
            hot=counts["hot"],
            warm=counts["warm"],
            cold=counts["cold"],
            duration_seconds=duration,
            status="failed",
            notes=f"chunked_update_error: {str(e)[:300]}",
        )
        return {
            "job": job_name,
            "status": "failed",
            "error": str(e),
            "partial_counts": counts,
            "duration_seconds": round(duration, 3),
        }

    duration = time.monotonic() - t_start
    total = sum(counts.values())
    notes = f"hot={counts['hot']}, warm={counts['warm']}, cold={counts['cold']}, total={total}, duration={duration:.1f}s"

    await _log_job(
        job_name,
        leads_processed=total,
        hot=counts["hot"],
        warm=counts["warm"],
        cold=counts["cold"],
        duration_seconds=duration,
        status="success",
        notes=notes,
    )

    result = {
        "job": job_name,
        "leads_processed": total,
        "hot":   counts["hot"],
        "warm":  counts["warm"],
        "cold":  counts["cold"],
        "duration_seconds": round(duration, 3),
        "status": "success",
    }
    logger.info(f"[{job_name}] Done. {result}")
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Job 2 — Auto-Enrich Stage 1 (every 12 hours)
# ─────────────────────────────────────────────────────────────────────────────

async def job_enrich_stage1() -> dict:
    """
    Single-fetch full-signal enrichment for stage-0 leads (pain>=ENRICH_MIN_PAIN).
    Fetches HTML once via wa_fetch_html_free, then:
      - reachable  → wa_parse_signals_full (~22 signals) + website_reachable=True + schema_types
      - unreachable → is_parked=True, website_has_ssl=False, website_reachable=False
    Sets last_audited_at so website_audit_nightly skips already-processed leads.
    """
    job_name = "enrich_stage1"
    logger.info(f"[{job_name}] Starting...")
    t_start = time.monotonic()

    db = get_db()

    stage1_limit = int(await _get_admin_setting("enrich_batch_size", 1000))

    leads = (
        db.table("leads")
        .select("id, website, business_name, pain_score")
        .eq("is_active", True)
        .eq("enrichment_stage", 0)
        .gte("pain_score", ENRICH_MIN_PAIN)
        .not_.is_("website", "null")
        .neq("website", "")
        .order("pain_score", desc=True)
        .limit(stage1_limit)
        .execute()
        .data or []
    )

    succeeded = 0
    failed = 0

    for lead in leads:
        lead_id = lead["id"]
        website = (lead.get("website") or "").strip()

        try:
            html, final_url = await wa_fetch_html_free(website)

            if html is None:
                # Unreachable — mirror website_audit_nightly's unreachable handling
                update_payload = {
                    "is_parked":         True,
                    "website_has_ssl":   False,
                    "website_reachable": False,
                    "last_audited_at":   datetime.now(timezone.utc).isoformat(),
                    "enrichment_stage":  1,
                    "enriched_at":       _now_iso(),
                }
            else:
                # Single fetch → full signal set (22 signals) + the two fields
                # wa_parse_signals_full does not produce: website_reachable + schema_types
                signals = wa_parse_signals_full(html, final_url)
                safe_signals = {k: v for k, v in signals.items() if k in WA_FULL_AUDIT_COLUMNS}
                update_payload = {
                    **safe_signals,
                    "website_reachable": True,
                    "schema_types":      _extract_schema_types(html),
                    "last_audited_at":   datetime.now(timezone.utc).isoformat(),
                    "enrichment_stage":  1,
                    "enriched_at":       _now_iso(),
                }

            db.table("leads").update(update_payload).eq("id", lead_id).execute()

            # Log cost ($0)
            db.table("api_cost_log").insert({
                "lead_id":           lead_id,
                "service":           "stage1_scrape",
                "cost_per_unit":     0.0,
                "records_processed": 1,
                "source_system":     "kjle",
                "created_at":        _now_iso(),
            }).execute()

            succeeded += 1

        except Exception as e:
            failed += 1
            logger.error(f"[{job_name}] Enrichment failed for lead {lead_id}: {e}")
            # Advance stage to avoid infinite retry on persistently broken websites
            try:
                db.table("leads").update({
                    "enrichment_stage": 1,
                    "enriched_at":      _now_iso(),
                }).eq("id", lead_id).execute()
            except Exception as inner:
                logger.error(f"[{job_name}] Could not advance stage for lead {lead_id}: {inner}")

    duration = time.monotonic() - t_start
    notes = f"succeeded={succeeded}, failed={failed}"
    status = "partial" if failed > 0 and succeeded > 0 else ("failed" if failed > 0 else "success")

    await _log_job(
        job_name,
        leads_processed=succeeded,
        duration_seconds=duration,
        status=status,
        notes=notes,
    )

    result = {
        "job":              job_name,
        "leads_processed":  len(leads),
        "succeeded":        succeeded,
        "failed":           failed,
        "duration_seconds": round(duration, 3),
        "status":           status,
    }
    logger.info(f"[{job_name}] Done. {result}")
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Job 3 — Cost Digest (daily 08:00 UTC)
# ─────────────────────────────────────────────────────────────────────────────

async def job_cost_digest() -> dict:
    """
    Daily cost digest: calculates today's spend by service,
    checks against guardrails, fires webhook if any breached.
    """
    job_name = "cost_digest"
    logger.info(f"[{job_name}] Starting...")
    t_start = time.monotonic()

    db = get_db()
    today = _today_iso()

    # Fetch today's cost log
    rows = (
        db.table("api_cost_log")
        .select("service, cost_per_unit, records_processed")
        .gte("created_at", today)
        .execute()
        .data or []
    )

    # Aggregate by service
    service_map: dict = {}
    for row in rows:
        svc  = row.get("service") or "unknown"
        cost = _safe_float(row.get("cost_per_unit", 0)) * _safe_int(row.get("records_processed", 1))
        service_map[svc] = service_map.get(svc, 0.0) + cost

    total_today = round(sum(service_map.values()), 6)

    # Check guardrails
    guardrails = (
        db.table("budget_guardrails")
        .select("*")
        .eq("active", True)
        .execute()
        .data or []
    )

    breached_guardrails = []
    for g in guardrails:
        period = g.get("period")
        if period != "daily":
            continue
        svc   = g.get("service")
        limit = _safe_float(g.get("limit_amount", 0))
        spent = service_map.get(svc, 0.0) if svc else total_today
        if spent >= limit:
            breached_guardrails.append({
                "service": svc or "global",
                "spent":   round(spent, 6),
                "limit":   limit,
            })

    # Fire webhook if any guardrails breached
    if breached_guardrails:
        try:
            await fire_event("cost.guardrail_breached", {
                "date":     today,
                "breached": breached_guardrails,
                "total_today_usd": total_today,
            })
        except Exception as e:
            logger.error(f"[{job_name}] Webhook fire failed: {e}")

    duration = time.monotonic() - t_start
    notes = (
        f"total_today=${total_today:.4f}, "
        f"services={len(service_map)}, "
        f"guardrails_breached={len(breached_guardrails)}"
    )

    await _log_job(
        job_name,
        duration_seconds=duration,
        status="success",
        notes=notes,
    )

    result = {
        "job":               job_name,
        "date":              today,
        "total_today_usd":   total_today,
        "by_service":        service_map,
        "guardrails_breached": len(breached_guardrails),
        "duration_seconds":  round(duration, 3),
        "status":            "success",
    }
    logger.info(f"[{job_name}] Done. {result}")
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Job 4 — Stale Lead Cleanup (02:00 UTC)
# ─────────────────────────────────────────────────────────────────────────────

async def job_stale_cleanup() -> dict:
    """
    Soft-deletes leads that are:
    - is_active = true
    - created_at < now() - 180 days
    - enrichment_stage = 0 (never enriched)
    - pain_score < 30 (low value)
    - AND has NO usable email: email null/empty AND email_valid is not true
    Sets is_active=false on matching leads.

    GUARD (2026-12-21, Jim): NEVER deactivate a lead with a usable email.
    Website-less leads are permanently stuck at enrichment_stage=0 (stage-1
    enrich only scrapes leads that have a website), so stage=0 alone is not a
    "dead lead" signal. Valid-email website-less leads are sendable cold-email
    targets and WebsiteEnginez/LeadGenz pitch targets.
    """
    job_name = "stale_cleanup"
    logger.info(f"[{job_name}] Starting...")
    t_start = time.monotonic()

    db = get_db()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=STALE_DAYS)).isoformat()

    stale_leads = (
        db.table("leads")
        .select("id,email,email_valid")
        .eq("is_active", True)
        .eq("enrichment_stage", 0)
        .lt("pain_score", STALE_MAX_PAIN)
        .lt("created_at", cutoff)
        .or_("email.is.null,email.eq.")
        .execute()
        .data or []
    )
    # Belt-and-braces: never retire a lead with a non-empty email or a valid flag.
    stale_leads = [
        l for l in stale_leads
        if l.get("email_valid") is not True and not (l.get("email") or "").strip()
    ]

    deactivated = 0
    failed = 0
    now = _now_iso()

    for lead in stale_leads:
        try:
            db.table("leads").update({
                "is_active":  False,
                "updated_at": now,
            }).eq("id", lead["id"]).execute()
            deactivated += 1
        except Exception as e:
            failed += 1
            logger.error(f"[{job_name}] Deactivation failed for lead {lead['id']}: {e}")

    duration = time.monotonic() - t_start
    notes = (
        f"stale_found={len(stale_leads)}, deactivated={deactivated}, "
        f"failed={failed}, cutoff={cutoff[:10]}, max_pain={STALE_MAX_PAIN}"
    )
    status = "partial" if failed > 0 and deactivated > 0 else ("failed" if failed > 0 else "success")

    await _log_job(
        job_name,
        leads_processed=deactivated,
        duration_seconds=duration,
        status=status,
        notes=notes,
    )

    result = {
        "job":              job_name,
        "stale_found":      len(stale_leads),
        "deactivated":      deactivated,
        "failed":           failed,
        "cutoff_date":      cutoff[:10],
        "duration_seconds": round(duration, 3),
        "status":           status,
    }
    logger.info(f"[{job_name}] Done. {result}")
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Job 4b — Nightly Email Provider Classify (03:30 UTC)
# TIER-1 string-match: classifies new valid leads with email_provider='unknown'.
# No DNS, no external calls. Bounded by PROVIDER_CLASSIFY_MAX_ITER iterations.
# ─────────────────────────────────────────────────────────────────────────────

async def job_provider_classify_nightly() -> dict:
    """
    Nightly TIER-1 email provider + email_trust classification for new leads.

    Phase A — Provider: selects leads with email_status='valid' AND
    email_provider='unknown' in bounded batches, classifies each email domain
    via _PROVIDER_TIER1_MAP (no DNS), batch-updates by provider.

    Phase B — Trust (runs after A, since trust depends on email_provider):
    derives email_trust for any lead with email_trust IS NULL using only data
    already on the row (no DNS). Bucketing order:
      valid/invalid email_status -> 'valid'/'invalid'
      unknown + role local-part  -> 'role'
      unknown + known provider   -> 'catch_all'
      unknown + unknown provider -> 'unconfirmable'
    Leaves email_status='pending_batch'/other as email_trust NULL.
    Both phases are bounded by PROVIDER_CLASSIFY_MAX_ITER + BATCH_SIZE.
    """
    job_name = "provider_classify_nightly"
    logger.info(f"[{job_name}] Starting...")
    t_start = time.monotonic()
    # KJLE_SCHEDULER_FIX (2026-11-19): TRUST SELECT/UPDATE statements here were
    # hitting 57014 on the 1.26M-row leads table under the old 30s client-side
    # PostgREST timeout. service_role's DB-side statement_timeout is now 600s
    # (ALTER ROLE); get_db_batch() uses a matching long client-side timeout so
    # that ceiling can actually be reached instead of being client-aborted first.
    db = get_db_batch()

    total_classified = 0
    failed = 0
    iterations = 0

    while iterations < PROVIDER_CLASSIFY_MAX_ITER:
        iterations += 1

        try:
            rows = (
                db.table("leads")
                .select("id,email")
                .eq("email_status", "valid")
                .eq("email_provider", "unknown")
                .limit(PROVIDER_CLASSIFY_BATCH_SIZE)
                .execute()
                .data or []
            )
        except Exception as e:
            logger.error(f"[{job_name}] SELECT failed on iteration {iterations}: {e}", exc_info=True)
            break

        if not rows:
            logger.info(f"[{job_name}] No unclassified leads after {iterations - 1} iteration(s) — done")
            break

        # Classify in Python — pure dict lookup, zero I/O
        provider_ids: dict = {}
        for row in rows:
            email = (row.get("email") or "").strip().lower()
            if "@" not in email:
                continue
            domain = email.split("@", 1)[1]
            provider = _PROVIDER_TIER1_MAP.get(domain)
            if provider:
                provider_ids.setdefault(provider, []).append(row["id"])

        if not provider_ids:
            # Full batch contained no TIER-1 consumer domains — queue is drained
            logger.info(
                f"[{job_name}] iter={iterations} scanned={len(rows)} — "
                "no TIER-1 domains found, remaining unknowns are business domains"
            )
            break

        # Batch-update per provider in safe sub-chunks
        batch_classified = 0
        now = _now_iso()
        for provider, ids in provider_ids.items():
            for i in range(0, len(ids), PROVIDER_CLASSIFY_UPDATE_CHUNK):
                chunk = ids[i : i + PROVIDER_CLASSIFY_UPDATE_CHUNK]
                try:
                    db.table("leads").update({
                        "email_provider": provider,
                        "updated_at":     now,
                    }).in_("id", chunk).execute()
                    batch_classified += len(chunk)
                except Exception as e:
                    failed += len(chunk)
                    logger.error(
                        f"[{job_name}] UPDATE failed provider={provider} chunk_start={i}: {e}",
                        exc_info=True,
                    )

        total_classified += batch_classified
        logger.info(
            f"[{job_name}] iter={iterations} scanned={len(rows)} "
            f"classified={batch_classified} cumulative={total_classified}"
        )

        if len(rows) < PROVIDER_CLASSIFY_BATCH_SIZE:
            # Returned fewer rows than the limit — queue is drained
            break

    # ── PHASE B: EMAIL TRUST DERIVATION ──────────────────────────────────────
    # Runs after provider classification (trust depends on email_provider).
    # Only touches leads where email_trust IS NULL (new or previously missed).
    trust_classified = 0
    trust_failed = 0
    trust_iters = 0
    now_t = _now_iso()

    # B-1: email_status='valid' -> email_trust='valid'
    t_iter = 0
    while t_iter < PROVIDER_CLASSIFY_MAX_ITER:
        t_iter += 1
        trust_iters += 1
        try:
            t_rows = (
                db.table("leads")
                .select("id")
                .eq("email_status", "valid")
                .is_("email_trust", "null")
                .limit(PROVIDER_CLASSIFY_BATCH_SIZE)
                .execute()
                .data or []
            )
        except Exception as e:
            logger.error(f"[{job_name}] TRUST SELECT valid failed: {e}", exc_info=True)
            break
        if not t_rows:
            break
        ids = [r["id"] for r in t_rows]
        for i in range(0, len(ids), PROVIDER_CLASSIFY_UPDATE_CHUNK):
            chunk = ids[i : i + PROVIDER_CLASSIFY_UPDATE_CHUNK]
            try:
                db.table("leads").update({"email_trust": "valid", "updated_at": now_t}).in_("id", chunk).execute()
                trust_classified += len(chunk)
            except Exception as e:
                trust_failed += len(chunk)
                logger.error(f"[{job_name}] TRUST UPDATE valid failed: {e}", exc_info=True)
        if len(t_rows) < PROVIDER_CLASSIFY_BATCH_SIZE:
            break

    # B-2: email_status='invalid' -> email_trust='invalid'
    t_iter = 0
    while t_iter < PROVIDER_CLASSIFY_MAX_ITER:
        t_iter += 1
        trust_iters += 1
        try:
            t_rows = (
                db.table("leads")
                .select("id")
                .eq("email_status", "invalid")
                .is_("email_trust", "null")
                .limit(PROVIDER_CLASSIFY_BATCH_SIZE)
                .execute()
                .data or []
            )
        except Exception as e:
            logger.error(f"[{job_name}] TRUST SELECT invalid failed: {e}", exc_info=True)
            break
        if not t_rows:
            break
        ids = [r["id"] for r in t_rows]
        for i in range(0, len(ids), PROVIDER_CLASSIFY_UPDATE_CHUNK):
            chunk = ids[i : i + PROVIDER_CLASSIFY_UPDATE_CHUNK]
            try:
                db.table("leads").update({"email_trust": "invalid", "updated_at": now_t}).in_("id", chunk).execute()
                trust_classified += len(chunk)
            except Exception as e:
                trust_failed += len(chunk)
                logger.error(f"[{job_name}] TRUST UPDATE invalid failed: {e}", exc_info=True)
        if len(t_rows) < PROVIDER_CLASSIFY_BATCH_SIZE:
            break

    # B-3: email_status='unknown' -> Python-classify into role/catch_all/unconfirmable
    t_iter = 0
    while t_iter < PROVIDER_CLASSIFY_MAX_ITER:
        t_iter += 1
        trust_iters += 1
        try:
            t_rows = (
                db.table("leads")
                .select("id,email,email_provider")
                .eq("email_status", "unknown")
                .is_("email_trust", "null")
                .limit(PROVIDER_CLASSIFY_BATCH_SIZE)
                .execute()
                .data or []
            )
        except Exception as e:
            logger.error(f"[{job_name}] TRUST SELECT unknown failed: {e}", exc_info=True)
            break
        if not t_rows:
            break

        bucket: dict[str, list] = {"role": [], "catch_all": [], "unconfirmable": []}
        for row in t_rows:
            email = (row.get("email") or "").strip().lower()
            local = email.split("@", 1)[0] if "@" in email else ""
            provider = (row.get("email_provider") or "unknown").strip().lower()
            if local in _TRUST_ROLE_LOCAL_PARTS:
                bucket["role"].append(row["id"])
            elif provider != "unknown":
                bucket["catch_all"].append(row["id"])
            else:
                bucket["unconfirmable"].append(row["id"])

        for trust_val, ids in bucket.items():
            if not ids:
                continue
            for i in range(0, len(ids), PROVIDER_CLASSIFY_UPDATE_CHUNK):
                chunk = ids[i : i + PROVIDER_CLASSIFY_UPDATE_CHUNK]
                try:
                    db.table("leads").update({"email_trust": trust_val, "updated_at": now_t}).in_("id", chunk).execute()
                    trust_classified += len(chunk)
                except Exception as e:
                    trust_failed += len(chunk)
                    logger.error(f"[{job_name}] TRUST UPDATE {trust_val} failed: {e}", exc_info=True)

        if len(t_rows) < PROVIDER_CLASSIFY_BATCH_SIZE:
            break

    logger.info(
        f"[{job_name}] TRUST done: trust_classified={trust_classified} "
        f"trust_failed={trust_failed} trust_iters={trust_iters}"
    )
    # ── END PHASE B ───────────────────────────────────────────────────────────

    duration = time.monotonic() - t_start
    notes = (
        f"total_classified={total_classified}, failed={failed}, "
        f"iterations={iterations}, trust_classified={trust_classified}, "
        f"trust_failed={trust_failed}, duration_s={round(duration, 1)}"
    )
    if failed > 0 and total_classified > 0:
        status = "partial"
    elif failed > 0:
        status = "failed"
    else:
        status = "success"

    await _log_job(
        job_name,
        leads_processed=total_classified,
        duration_seconds=duration,
        status=status,
        notes=notes,
    )

    result = {
        "job":              job_name,
        "total_classified": total_classified,
        "failed":           failed,
        "iterations":       iterations,
        "trust_classified": trust_classified,
        "trust_failed":     trust_failed,
        "duration_seconds": round(duration, 3),
        "status":           status,
    }
    logger.info(f"[{job_name}] Done. {result}")
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Job 5 — Nightly Email Clean (00:00 UTC — runs through 7am window)
# ~16,800 emails/night at 1.5s/email
# ─────────────────────────────────────────────────────────────────────────────

async def job_email_clean_nightly() -> dict:
    """
    V2 nightly Truelist BATCH SUBMITTER (replaces v1 verify_inline loop).

    Submits up to N batches/night to Truelist /api/v1/batches, where:
      N         = admin_settings.email_clean_max_batches_per_night (default 4)
      batchsize = admin_settings.email_clean_batch_size_emails    (default 25000)

    Priority: HOT → WARM → COLD → unclassified, pain_score DESC within each.

    Result CSV ingestion happens via the separate poller cron
    (job_email_clean_poll_batches) or via the /webhooks/truelist/batch-complete
    receiver when Truelist's dashboard webhook is configured. Both paths
    converge on enrichment_email_clean.ingest_batch_result.
    """
    job_name = "email_clean_nightly"
    t_start = time.monotonic()
    db = get_db()

    # Enabled gate
    try:
        enabled_res = db.table("admin_settings").select("value").eq("key", "email_clean_enabled").execute()
        enabled = (enabled_res.data or [{}])[0].get("value", "false").lower() in ("true", "1", "yes")
    except Exception:
        enabled = False
    logger.info(f"[{job_name}] email_clean_enabled={enabled}")
    if not enabled:
        notes = "SKIPPED — email_clean_enabled is false"
        logger.warning(f"[{job_name}] {notes}")
        await _log_job(job_name, status="skipped", notes=notes)
        return {"job": job_name, "status": "skipped", "reason": notes}

    # API key (raises HTTPException if missing — we convert to clean skip)
    try:
        api_key = ec_get_truelist_api_key(db)
    except Exception as e:
        notes = f"SKIPPED — truelist_api_key not configured ({e})"
        logger.warning(f"[{job_name}] {notes}")
        await _log_job(job_name, status="skipped", notes=notes)
        return {"job": job_name, "status": "skipped", "reason": notes}
    logger.info(f"[{job_name}] api_key_present={bool(api_key)} length={len(api_key) if api_key else 0}")

    # Load v2 batch sizing from admin_settings (with safe defaults)
    def _get_int(key: str, default: int) -> int:
        try:
            r = db.table("admin_settings").select("value").eq("key", key).execute()
            return int((r.data or [{}])[0].get("value") or default)
        except Exception:
            return default

    def _get_bool(key: str, default: bool) -> bool:
        try:
            r = db.table("admin_settings").select("value").eq("key", key).execute()
            v = str((r.data or [{}])[0].get("value", "")).lower()
            return v in ("true", "1", "yes")
        except Exception:
            return default

    daily_cap      = max(1, _get_int("email_clean_daily_cap", EMAIL_CLEAN_DAILY_CAP_DEFAULT))
    batch_size     = max(1, min(_get_int("email_clean_batch_size_emails", 25_000), 250_000, daily_cap))
    # Default enough batches to reach the daily cap (75k / 25k = 3); admin_settings may still override.
    default_batches = max(1, -(-daily_cap // batch_size))
    max_batches    = max(1, min(_get_int("email_clean_max_batches_per_night", default_batches), 50))
    reval_enabled  = _get_bool("email_revalidation_enabled", True)
    reval_min_days = _get_int("email_revalidation_min_age_days", 90)

    logger.info(
        f"[{job_name}] V2 starting — max_batches={max_batches}, batch_size={batch_size}, "
        f"daily_cap={daily_cap}, "
        f"reval_enabled={reval_enabled}, reval_min_days={reval_min_days}"
    )

    submitted_batches: list[dict] = []
    selector_total_returned = 0
    submit_exception_count = 0
    submitted_so_far = 0
    for i in range(max_batches):
        iter_size = min(batch_size, daily_cap - submitted_so_far)
        if iter_size <= 0:
            logger.info(f"[{job_name}] daily_cap={daily_cap} reached — stopping")
            break
        logger.info(f"[{job_name}] iteration={i} requesting batch_size={iter_size}")
        new_leads = ec_select_uncleaned_leads(db, iter_size)
        logger.info(
            f"[{job_name}] iteration={i} new_leads={len(new_leads)}, "
            f"first_3_ids={[l.get('id') for l in new_leads[:3]]}"
        )
        # Top up remaining capacity with re-validation leads (unknown, >reval_min_days old).
        # new_leads keep priority (gathered first); reval fills leftover slots only.
        reval_leads: list[dict] = []
        if reval_enabled:
            remaining = iter_size - len(new_leads)
            if remaining > 0:
                # KJLE_SCHEDULER_FIX (2026-11-19): this specific query was hitting
                # 57014 nightly on the 1.26M-row leads table under the 30s
                # client-side PostgREST timeout. service_role's DB-side
                # statement_timeout is now 600s (ALTER ROLE); get_db_batch()
                # matches that client-side. Scoped to just this call — the
                # rest of job_email_clean_nightly stays on the normal db client.
                reval_leads = ec_select_revalidation_leads(get_db_batch(), remaining, reval_min_days)
                # Safety dedup: sets are disjoint by query predicate, but guard by ID anyway.
                new_ids = {l.get("id") for l in new_leads}
                reval_leads = [l for l in reval_leads if l.get("id") not in new_ids]
                logger.info(
                    f"[{job_name}] iteration={i} reval_leads={len(reval_leads)}, "
                    f"first_3_ids={[l.get('id') for l in reval_leads[:3]]}"
                )
        leads = new_leads + reval_leads
        if not leads:
            logger.info(f"[{job_name}] No more leads (new or reval) after {i} iterations — stopping early")
            break
        selector_total_returned += len(leads)
        # Chunk into slices of at most 2000 — Truelist submissions above this size
        # have raised in production. Each chunk becomes its own Truelist batch so
        # one bad chunk never aborts the rest.
        TRUELIST_CHUNK = 2000
        lead_chunks = [leads[j:j + TRUELIST_CHUNK] for j in range(0, len(leads), TRUELIST_CHUNK)]
        logger.info(
            f"[{job_name}] iteration={i} split into {len(lead_chunks)} chunk(s) "
            f"of max {TRUELIST_CHUNK} (total_leads={len(leads)})"
        )
        for ci, chunk in enumerate(lead_chunks):
            if ci > 0 or submitted_batches:
                await asyncio.sleep(EMAIL_CLEAN_SUBMIT_MIN_INTERVAL_S)  # Truelist <=1 req/sec
            try:
                r = await ec_submit_batch(
                    db, api_key, chunk,
                    submitted_by="nightly_cron",
                    notes=f"nightly_{i+1}_of_{max_batches}_chunk_{ci+1}_of_{len(lead_chunks)}",
                )
                r["index"] = i
                r["chunk"] = ci
                submitted_batches.append(r)
                submitted_so_far += int(r.get("submitted") or 0)
                logger.info(
                    f"[{job_name}] Batch {i+1}/{max_batches} chunk {ci+1}/{len(lead_chunks)}: "
                    f"submitted={r.get('submitted')}, batch_id={r.get('batch_id')}"
                )
            except Exception as e:
                submit_exception_count += 1
                logger.error(
                    f"[{job_name}] iteration={i} chunk={ci} ec_submit_batch raised: "
                    f"{type(e).__name__}: {e}",
                    exc_info=True,
                )
                submitted_batches.append({"index": i, "chunk": ci, "submitted": 0, "error": str(e)})
                # log and continue — one bad chunk must not abort remaining chunks

    duration = time.monotonic() - t_start
    total_emails = sum((b.get("submitted") or 0) for b in submitted_batches)
    any_submitted = any(b.get("submitted", 0) > 0 for b in submitted_batches)
    batches_ok = len([b for b in submitted_batches if b.get("submitted", 0) > 0])
    if any_submitted and submit_exception_count == 0:
        notes = (
            f"batches_submitted={batches_ok}, "
            f"total_emails={total_emails}, "
            f"batch_ids={[b.get('batch_id') for b in submitted_batches if b.get('batch_id')]}"
        )
        status = "success"
    elif any_submitted and submit_exception_count > 0:
        # Some chunks succeeded, some failed — partial is not a full failure.
        notes = (
            f"partial: batches_submitted={batches_ok}, total_emails={total_emails}, "
            f"failed_chunks={submit_exception_count}, "
            f"batch_ids={[b.get('batch_id') for b in submitted_batches if b.get('batch_id')]}"
        )
        status = "partial"
    elif selector_total_returned == 0:
        # Select returned [] on iteration 0 — nothing to clean, not a failure.
        notes = "no_leads_available (new+reval selectors both returned 0 on iteration 0)"
        status = "success"
    elif submit_exception_count == 0:
        # Selector found leads but all were skipped cleanly (no extractable emails).
        # ec_submit_batch returned {"skipped": True, "reason": "no_usable_emails"} — no raise.
        # This is a normal drained-backlog outcome, not a submit failure.
        notes = (
            f"no_usable_emails ({selector_total_returned} selected, 0 submittable) "
            f"— leads have no extractable email addresses; not a submit error"
        )
        status = "success"
    else:
        # Selector found leads and all submit chunks raised.
        notes = (
            f"selector returned {selector_total_returned} leads but all "
            f"{submit_exception_count} submit attempts raised — see logs for exception details"
        )
        status = "failed"
    await _log_job(job_name, leads_processed=total_emails, duration_seconds=duration,
                   status=status, notes=notes)

    result = {
        "job":         job_name,
        "batches":     submitted_batches,
        "total_emails":total_emails,
        "duration_s":  round(duration, 2),
        "status":      status,
    }
    logger.info(f"[{job_name}] Done. {result}")
    return result


async def job_email_clean_midday() -> dict:
    """
    Second daily email-clean run (12:00 UTC, 12h after the 00:00 UTC run).
    Runs the identical job_email_clean_nightly logic. Double-submit safety:
    the selectors only return leads with email_truelist_batch_id IS NULL, and
    submit_batch stamps that column, so leads already in-flight from the
    00:00 run are never re-submitted. Pacing (>=1s between submissions) is
    unchanged, so Truelist's 1 req/sec limit holds.
    """
    return await job_email_clean_nightly()


EMAIL_CLEAN_POLL_BUDGET_S = 25 * 60  # leave headroom inside the 30-min poll interval


async def job_email_clean_poll_batches() -> dict:
    """
    Poll all in-flight truelist_batches rows (status in pending/processing)
    every 30 min. When a batch transitions to `completed`, ingest its
    annotated CSV into the leads table.

    Safe to run concurrently with the submitter — ingest_batch_result is
    idempotent (already-ingested batches return a cached summary).
    """
    job_name = "email_clean_poll_batches"
    t_start = time.monotonic()
    db = get_db()

    try:
        api_key = ec_get_truelist_api_key(db)
    except Exception as e:
        notes = f"SKIPPED — truelist_api_key not configured ({e})"
        await _log_job(job_name, status="skipped", notes=notes)
        return {"job": job_name, "status": "skipped", "reason": notes}

    try:
        rows = (
            db.table("truelist_batches")
            .select("id, status, submitted_at, email_count")
            .in_("status", ["pending", "processing", "completed"])
            # Only poll batches submitted by the leads pipeline.
            # Contacts-pipeline batches (clean_national_realtors, etc.) use psycopg2
            # directly and have their own drain/ingest path — picking them up here
            # would call ec_ingest_batch_result on the leads table (finds 0 rows) and
            # silently mark them ingested, blocking the contacts ingest.
            .eq("submitted_by", "nightly_cron")
            .order("submitted_at", desc=False)
            .execute()
            .data or []
        )
    except Exception as e:
        notes = f"in_flight_query_failed: {e}"
        await _log_job(job_name, status="failed", notes=notes)
        return {"job": job_name, "status": "failed", "reason": notes}

    if not rows:
        await _log_job(job_name, leads_processed=0, status="success",
                       notes="no in-flight or completed-not-ingested batches")
        return {"job": job_name, "status": "success", "in_flight": 0}

    ingested = 0
    still_running = 0
    ingest_summaries: list[dict] = []
    errors: list[dict] = []
    transient_skips: list[str] = []

    recovered_failed: list[dict] = []
    budget_deferred = 0
    now_utc = datetime.now(timezone.utc)

    def _age_h(row) -> float:
        try:
            ts = datetime.fromisoformat(str(row.get("submitted_at")).replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            return (now_utc - ts).total_seconds() / 3600.0
        except Exception:
            return 0.0

    for r in rows:
        # Wall-clock budget: stay inside the 30-min interval so runs never
        # overlap/skip. Rows are oldest-first, so the backlog drains in order.
        if time.monotonic() - t_start > EMAIL_CLEAN_POLL_BUDGET_S:
            budget_deferred += 1
            continue
        batch_id = r["id"]
        age_h = _age_h(r)
        in_recovery = age_h >= EC_STUCK_RECOVERY_AFTER_H
        try:
            try:
                raw = await ec_poll_batch(api_key, batch_id)
            except ec_TruelistTransientError:
                raise
            except HTTPException as he:
                # TrueList no longer knows this batch (404/410): results are gone.
                if in_recovery and any(f"HTTP {c}" in str(he.detail) for c in (404, 410)):
                    recovered_failed.append(ec_requeue_batch_leads(db, batch_id, f"poll {he.detail}"[:200]))
                    continue
                raise
            real_state = raw.get("batch_state")
            if real_state in EC_TERMINAL_FAILED_STATES:
                recovered_failed.append(ec_requeue_batch_leads(db, batch_id, f"truelist state={real_state}"))
                continue
            db.table("truelist_batches").update({
                "status":                    real_state,
                "annotated_csv_url":         raw.get("annotated_csv_url"),
                "safest_bet_csv_url":        raw.get("safest_bet_csv_url"),
                "highest_reach_csv_url":     raw.get("highest_reach_csv_url"),
                "only_invalid_csv_url":      raw.get("only_invalid_csv_url"),
                "ok_count":                  raw.get("ok_count"),
                "ok_for_all_count":          raw.get("ok_for_all_count"),
                "role_count":                raw.get("role_count"),
                "disposable_count":          raw.get("disposable_count"),
                "failed_syntax_check_count": raw.get("failed_syntax_check_count"),
                "failed_mx_check_count":     raw.get("failed_mx_check_count"),
                "failed_no_mailbox_count":   raw.get("failed_no_mailbox_count"),
                "completed_at":              _now_iso() if real_state == "completed" else None,
            }).eq("id", batch_id).execute()

            if real_state == "completed":
                try:
                    summary = await ec_ingest_batch_result(db, api_key, batch_id)
                except HTTPException as ie:
                    # Result file unavailable/empty (NOT the 500 table-mismatch guard)
                    # on a batch past the fail threshold: results are unrecoverable.
                    if age_h >= EC_STUCK_FAIL_AFTER_H and ie.status_code in (409, 502):
                        recovered_failed.append(ec_requeue_batch_leads(
                            db, batch_id, f"results unavailable: {ie.detail}"[:200]))
                        continue
                    raise
                ingest_summaries.append(summary)
                ingested += 1
            elif age_h >= EC_STUCK_FAIL_AFTER_H:
                # pending/processing at TrueList for 5h+ -> genuinely stuck. Mark failed
                # and release leads (results, if any arrive later, are discarded).
                recovered_failed.append(ec_requeue_batch_leads(
                    db, batch_id, f"stuck in {real_state} for {age_h:.1f}h"))
            else:
                still_running += 1
        except ec_TruelistTransientError as e:
            logger.warning(
                f"[{job_name}] {batch_id}: transient upstream error — batch status unchanged, "
                f"will retry on next poll cycle: {e}"
            )
            transient_skips.append(batch_id)
        except Exception as e:
            logger.error(f"[{job_name}] {batch_id} poll/ingest error: {e}")
            errors.append({"batch_id": batch_id, "error": str(e)[:300]})

    duration = time.monotonic() - t_start
    notes = (
        f"in_flight={len(rows)}, ingested={ingested}, still_running={still_running}, "
        f"transient_skips={len(transient_skips)}, errors={len(errors)}, "
        f"auto_failed_requeued={len(recovered_failed)}, budget_deferred={budget_deferred}"
    )
    status = "success" if not errors else ("partial" if ingested > 0 else "failed")
    await _log_job(job_name, leads_processed=sum(s.get("leads_processed", 0) for s in ingest_summaries),
                   duration_seconds=duration, status=status, notes=notes)

    return {
        "job":             job_name,
        "in_flight":       len(rows),
        "ingested":        ingested,
        "still_running":   still_running,
        "transient_skips": transient_skips,
        "auto_failed_requeued": recovered_failed,
        "budget_deferred": budget_deferred,
        "errors":          errors,
        "summaries":       ingest_summaries,
        "duration_s":      round(duration, 2),
        "status":          status,
    }




# ─────────────────────────────────────────────────────────────────────────────
# Budget Guard — checks spend before running paid enrichment jobs
# ─────────────────────────────────────────────────────────────────────────────

async def _get_admin_setting(key: str, default):
    """Reads a single value from admin_settings table. Returns default on any error."""
    try:
        db = get_db()
        res = db.table("admin_settings").select("value").eq("key", key).execute()
        if res.data and res.data[0].get("value") is not None:
            val = res.data[0]["value"]
            # Try numeric conversion if default is numeric
            if isinstance(default, float):
                return float(val)
            if isinstance(default, int):
                return int(val)
            return val
    except Exception:
        pass
    return default


async def _get_today_spend(service: str) -> float:
    """Returns total spend for a service today from api_cost_log."""
    try:
        db = get_db()
        today = _today_iso()
        rows = (
            db.table("api_cost_log")
            .select("cost_per_unit, records_processed")
            .eq("service", service)
            .gte("created_at", today)
            .execute()
            .data or []
        )
        return round(sum(
            _safe_float(r.get("cost_per_unit", 0)) * _safe_int(r.get("records_processed", 1))
            for r in rows
        ), 6)
    except Exception:
        return 0.0


async def _budget_guard(service: str, cost_per_lead: float, batch_limit: int, daily_cap: float) -> tuple[bool, int, str]:
    """
    Checks budget before running a paid enrichment job.
    Returns (allowed: bool, safe_limit: int, reason: str)
    - allowed: False = skip entire job
    - safe_limit: how many leads we can afford today within the cap
    - reason: human-readable explanation for scheduler log
    """
    today_spend = await _get_today_spend(service)
    remaining_budget = daily_cap - today_spend

    if remaining_budget <= 0:
        return False, 0, f"daily_cap_reached — spent ${today_spend:.4f} of ${daily_cap:.2f} cap for {service}"

    affordable_leads = int(remaining_budget / cost_per_lead)
    safe_limit = min(batch_limit, affordable_leads)

    if safe_limit <= 0:
        return False, 0, f"budget_too_low — ${remaining_budget:.4f} remaining, need ${cost_per_lead:.3f}/lead for {service}"

    reason = (
        f"budget_ok — ${today_spend:.4f} spent today, ${remaining_budget:.4f} remaining, "
        f"cap=${daily_cap:.2f}, running {safe_limit} leads"
    )
    return True, safe_limit, reason


# ─────────────────────────────────────────────────────────────────────────────
# Job 6 — Nightly Stage 3 Enrichment (01:00 UTC)
# Outscraper Google Maps — pain-gated, budget-guarded
# ─────────────────────────────────────────────────────────────────────────────

async def job_enrich_stage3_nightly() -> dict:
    """
    Nightly Outscraper enrichment job.
    - Fires at 01:00 UTC
    - Processes Stage 1 leads with pain_score >= enrich_stage3_min_pain (default 60)
    - Batch size from admin_settings key enrich_stage3_nightly_limit (default 25)
    - Daily budget cap from admin_settings key enrich_stage3_daily_budget_usd (default $0.10)
    - Skips entirely if daily budget cap already reached
    - Orders by pain_score DESC — hottest leads first
    - Cost: $0.002/lead via Outscraper
    """
    job_name = "enrich_stage3_nightly"
    logger.info(f"[{job_name}] Starting...")
    t_start = time.monotonic()

    # ── Kill-switch gate (admin_settings.stage3_nightly_enabled) ─────────────
    enabled_raw = await _get_admin_setting("stage3_nightly_enabled", "true")
    if str(enabled_raw).strip().lower() not in ("true", "1", "yes", "on"):
        notes = "paused via admin_settings, skipped"
        logger.info(f"[{job_name}] {notes}")
        await _log_job(job_name, status="skipped", notes=notes)
        return {"job": job_name, "status": "skipped", "reason": notes}

    from ..config import settings

    # Load configurable settings
    batch_limit = int(await _get_admin_setting("enrich_stage3_nightly_limit", ENRICH_STAGE3_LIMIT))
    min_pain    = int(await _get_admin_setting("enrich_stage3_min_pain", ENRICH_STAGE3_MIN_PAIN))
    daily_cap   = float(await _get_admin_setting("enrich_stage3_daily_budget_usd", ENRICH_STAGE3_DAILY_BUDGET))

    # Budget Guard
    allowed, safe_limit, budget_reason = await _budget_guard(
        "outscraper", OUTSCRAPER_COST_PER_LEAD, batch_limit, daily_cap
    )
    if not allowed:
        logger.warning(f"[{job_name}] Skipped — {budget_reason}")
        await _log_job(job_name, status="skipped", notes=budget_reason)
        return {"job": job_name, "status": "skipped", "reason": budget_reason}

    logger.info(f"[{job_name}] {budget_reason}")

    # Verify Outscraper API key
    api_key = settings.OUTSCRAPER_API_KEY
    if not api_key:
        notes = "SKIPPED — OUTSCRAPER_API_KEY not set in environment"
        logger.warning(f"[{job_name}] {notes}")
        await _log_job(job_name, status="skipped", notes=notes)
        return {"job": job_name, "status": "skipped", "reason": notes}

    db = get_db()

    # Fetch eligible leads: Stage 1, pain >= min_pain, ordered by pain DESC
    leads = (
        db.table("leads")
        .select("id, business_name, city, state, website, pain_score, niche_slug")
        .eq("enrichment_stage", 1)
        .eq("is_active", True)
        .gte("pain_score", min_pain)
        .order("pain_score", desc=True)
        .limit(safe_limit)
        .execute()
        .data or []
    )

    if not leads:
        notes = f"no_eligible_leads — stage=1, pain>={min_pain}"
        await _log_job(job_name, status="success", notes=notes)
        return {"job": job_name, "status": "success", "leads_found": 0, "reason": notes}

    succeeded = 0
    failed = 0
    total_cost = 0.0

    for lead in leads:
        lead_id = lead["id"]
        business_name = (lead.get("business_name") or "").strip()
        city  = (lead.get("city") or "").strip()
        state = (lead.get("state") or "").strip()

        try:
            # ── Hard budget guard (per-lead, inside loop) ────────────────────
            # If caps trip mid-batch, abort the batch cleanly rather than
            # continuing to burn money.
            if not await cost_guard.check_budget(
                service="outscraper",
                estimated_cost_usd=50 * cost_guard.OUTSCRAPER_COST_PER_REVIEW,
                job_name=job_name,
                leads_affected=len(leads) - succeeded - failed,
            ):
                logger.warning(f"[{job_name}] Budget guard halted batch mid-run")
                break

            query = f"{business_name} {city} {state}"
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.get(
                    "https://api.app.outscraper.com/maps/search-v3",
                    headers={"X-API-KEY": api_key},
                    params={"query": query, "limit": 1, "language": "en", "async": "false"},
                )
                resp.raise_for_status()
                data = resp.json()

            results_outer = data.get("data", [])
            place = (results_outer[0][0] if results_outer and results_outer[0] else {})

            update_payload = {
                "outscraper_place_id":        place.get("place_id"),
                "outscraper_rating":          float(place["rating"]) if place.get("rating") is not None else None,
                "outscraper_reviews_count":   int(place["reviews"]) if place.get("reviews") is not None else None,
                "outscraper_phone":           place.get("phone") or place.get("phone_international"),
                "outscraper_full_address":    place.get("full_address"),
                "outscraper_business_status": place.get("business_status"),
                "outscraper_website":         place.get("site") or place.get("website"),
                "outscraper_latitude":        float(place["latitude"]) if place.get("latitude") is not None else None,
                "outscraper_longitude":       float(place["longitude"]) if place.get("longitude") is not None else None,
                "enrichment_stage": 3,
                "enriched_at": _now_iso(),
            }

            db.table("leads").update(update_payload).eq("id", lead_id).execute()

            # Log cost — legacy table (kept for existing readers like _budget_guard)
            db.table("api_cost_log").insert({
                "lead_id": lead_id,
                "service": "outscraper",
                "cost_per_unit": OUTSCRAPER_COST_PER_LEAD,
                "records_processed": 1,
                "source_system": "kjle",
                "created_at": _now_iso(),
            }).execute()

            # New hard-cap ledger — actual review-based cost
            review_count = int(place["reviews"]) if place.get("reviews") is not None else 0
            await cost_guard.log_cost(
                stage="stage3",
                service="outscraper",
                cost_usd=cost_guard.outscraper_cost(review_count),
                lead_id=lead_id,
                items_fetched=review_count,
                job_run_id=job_name,
                metadata={"entry_point": "scheduler_nightly"},
            )

            total_cost += OUTSCRAPER_COST_PER_LEAD
            succeeded += 1

        except Exception as e:
            failed += 1
            logger.error(f"[{job_name}] Failed for lead {lead_id}: {e}")
            # Advance stage to prevent infinite retry
            try:
                db.table("leads").update({
                    "enrichment_stage": 3,
                    "enriched_at": _now_iso(),
                }).eq("id", lead_id).execute()
            except Exception:
                pass

    duration = time.monotonic() - t_start
    notes = (
        f"succeeded={succeeded}, failed={failed}, "
        f"total_cost=${round(total_cost, 4):.4f}, "
        f"pain_gate={min_pain}, budget_cap=${daily_cap:.2f}"
    )
    status = "partial" if failed > 0 and succeeded > 0 else ("failed" if succeeded == 0 and failed > 0 else "success")

    await _log_job(job_name, leads_processed=succeeded, duration_seconds=duration, status=status, notes=notes)

    result = {
        "job": job_name,
        "leads_processed": len(leads),
        "succeeded": succeeded,
        "failed": failed,
        "total_cost_usd": round(total_cost, 4),
        "duration_seconds": round(duration, 3),
        "status": status,
    }
    logger.info(f"[{job_name}] Done. {result}")
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Job 7 — Nightly Stage 4 Enrichment (03:00 UTC)
# Firecrawl deep extraction — pain-gated, budget-guarded
# ─────────────────────────────────────────────────────────────────────────────

async def job_enrich_stage4_nightly() -> dict:
    """
    Nightly Firecrawl deep enrichment job.
    - Fires at 03:00 UTC (after Stage 3 completes)
    - Processes Stage 3 leads with pain_score >= enrich_stage4_min_pain (default 75)
    - Batch size from admin_settings key enrich_stage4_nightly_limit (default 10)
    - Daily budget cap from admin_settings key enrich_stage4_daily_budget_usd (default $0.05)
    - Skips entirely if daily budget cap already reached
    - Orders by pain_score DESC — hottest leads first
    - Cost: $0.005/lead via Firecrawl
    """
    job_name = "enrich_stage4_nightly"
    # STUBBED 2026-07-19 (Jim): Firecrawl deep-enrichment obsolete post pain-scoring redesign
    # — owner/services/areas unused. Left intact but unscheduled. Re-enable by uncommenting.
    notes = "STUBBED — Firecrawl deep-enrichment disabled 2026-07-19 (obsolete; owner/services/areas unused)"
    logger.info(f"[{job_name}] {notes}")
    await _log_job(job_name, status="skipped", notes=notes)
    return {"job": job_name, "status": "skipped", "reason": notes}

    # ── Kill-switch gate (admin_settings.stage4_nightly_enabled) ─────────────
    enabled_raw = await _get_admin_setting("stage4_nightly_enabled", "true")
    if str(enabled_raw).strip().lower() not in ("true", "1", "yes", "on"):
        notes = "paused via admin_settings, skipped"
        logger.info(f"[{job_name}] {notes}")
        await _log_job(job_name, status="skipped", notes=notes)
        return {"job": job_name, "status": "skipped", "reason": notes}

    from ..config import settings

    # Load configurable settings
    batch_limit = int(await _get_admin_setting("enrich_stage4_nightly_limit", ENRICH_STAGE4_LIMIT))
    min_pain    = int(await _get_admin_setting("enrich_stage4_min_pain", ENRICH_STAGE4_MIN_PAIN))
    daily_cap   = float(await _get_admin_setting("enrich_stage4_daily_budget_usd", ENRICH_STAGE4_DAILY_BUDGET))

    # Budget Guard
    allowed, safe_limit, budget_reason = await _budget_guard(
        "firecrawl", FIRECRAWL_COST_PER_LEAD, batch_limit, daily_cap
    )
    if not allowed:
        logger.warning(f"[{job_name}] Skipped — {budget_reason}")
        await _log_job(job_name, status="skipped", notes=budget_reason)
        return {"job": job_name, "status": "skipped", "reason": budget_reason}

    logger.info(f"[{job_name}] {budget_reason}")

    # Verify Firecrawl API key
    api_key = settings.FIRECRAWL_API_KEY
    if not api_key:
        notes = "SKIPPED — FIRECRAWL_API_KEY not set in environment"
        logger.warning(f"[{job_name}] {notes}")
        await _log_job(job_name, status="skipped", notes=notes)
        return {"job": job_name, "status": "skipped", "reason": notes}

    db = get_db()

    # Fetch eligible leads: Stage 3, pain >= min_pain, ordered by pain DESC
    leads = (
        db.table("leads")
        .select("id, business_name, website, outscraper_website, pain_score, niche_slug")
        .eq("enrichment_stage", 3)
        .eq("is_active", True)
        .gte("pain_score", min_pain)
        .order("pain_score", desc=True)
        .limit(safe_limit)
        .execute()
        .data or []
    )

    if not leads:
        notes = f"no_eligible_leads — stage=3, pain>={min_pain}"
        await _log_job(job_name, status="success", notes=notes)
        return {"job": job_name, "status": "success", "leads_found": 0, "reason": notes}

    succeeded = 0
    failed = 0
    total_cost = 0.0

    EXTRACT_PROMPT = (
        "Extract: business owner name, services offered, service areas, "
        "years in business, any pricing mentioned, unique selling points"
    )

    for lead in leads:
        lead_id = lead["id"]
        website = (lead.get("website") or lead.get("outscraper_website") or "").strip()

        if not website:
            # No website — advance stage, no cost
            try:
                db.table("leads").update({
                    "enrichment_stage": 4,
                    "enriched_at": _now_iso(),
                }).eq("id", lead_id).execute()
            except Exception:
                pass
            continue

        url = website if website.startswith(("http://", "https://")) else f"https://{website}"

        try:
            # ── Hard budget guard (per-lead) ─────────────────────────────────
            if not await cost_guard.check_budget(
                service="firecrawl",
                estimated_cost_usd=cost_guard.FIRECRAWL_COST_PER_SCRAPE,
                job_name=job_name,
                leads_affected=len(leads) - succeeded - failed,
            ):
                logger.warning(f"[{job_name}] Budget guard halted batch mid-run")
                break

            async with httpx.AsyncClient(timeout=60.0) as client:
                resp = await client.post(
                    "https://api.firecrawl.dev/v1/scrape",
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "url": url,
                        "formats": ["markdown", "extract"],
                        "extract": {"prompt": EXTRACT_PROMPT},
                    },
                )
                resp.raise_for_status()
                data = resp.json()

            fc_data = data.get("data", {}) if data.get("success") else {}
            raw_md = fc_data.get("markdown") or ""
            extracted = fc_data.get("extract") or {}

            def _str(keys):
                for k in keys:
                    v = extracted.get(k)
                    if v and isinstance(v, str):
                        return v.strip()
                    if v and isinstance(v, list):
                        return ", ".join(str(i).strip() for i in v if i)
                return None

            def _csv(keys):
                for k in keys:
                    v = extracted.get(k)
                    if not v:
                        continue
                    if isinstance(v, list):
                        items = [str(i).strip() for i in v if i]
                        return ", ".join(items) if items else None
                    if isinstance(v, str):
                        return v.strip()
                return None

            update_payload = {
                "firecrawl_markdown":          raw_md[:5000] if raw_md else None,
                "firecrawl_owner_name":        _str(["business_owner_name", "owner_name", "owner"]),
                "firecrawl_services":          _csv(["services_offered", "services", "service_list"]),
                "firecrawl_service_areas":     _csv(["service_areas", "areas_served", "service_area"]),
                "firecrawl_years_in_business": _str(["years_in_business", "years_operating", "founded"]),
                "firecrawl_usp":               _str(["unique_selling_points", "usp", "value_proposition"]),
                "enrichment_stage": 4,
                "enriched_at": _now_iso(),
            }

            db.table("leads").update(update_payload).eq("id", lead_id).execute()

            # Log cost — legacy table (kept for existing readers)
            db.table("api_cost_log").insert({
                "lead_id": lead_id,
                "service": "firecrawl",
                "cost_per_unit": FIRECRAWL_COST_PER_LEAD,
                "records_processed": 1,
                "source_system": "kjle",
                "created_at": _now_iso(),
            }).execute()

            # New hard-cap ledger
            await cost_guard.log_cost(
                stage="stage4",
                service="firecrawl",
                cost_usd=cost_guard.FIRECRAWL_COST_PER_SCRAPE,
                lead_id=lead_id,
                items_fetched=1,
                job_run_id=job_name,
                metadata={"entry_point": "scheduler_nightly"},
            )

            total_cost += FIRECRAWL_COST_PER_LEAD
            succeeded += 1

        except Exception as e:
            failed += 1
            logger.error(f"[{job_name}] Failed for lead {lead_id}: {e}")
            try:
                db.table("leads").update({
                    "enrichment_stage": 4,
                    "enriched_at": _now_iso(),
                }).eq("id", lead_id).execute()
            except Exception:
                pass

    duration = time.monotonic() - t_start
    notes = (
        f"succeeded={succeeded}, failed={failed}, "
        f"total_cost=${round(total_cost, 4):.4f}, "
        f"pain_gate={min_pain}, budget_cap=${daily_cap:.2f}"
    )
    status = "partial" if failed > 0 and succeeded > 0 else ("failed" if succeeded == 0 and failed > 0 else "success")

    await _log_job(job_name, leads_processed=succeeded, duration_seconds=duration, status=status, notes=notes)

    result = {
        "job": job_name,
        "leads_processed": len(leads),
        "succeeded": succeeded,
        "failed": failed,
        "total_cost_usd": round(total_cost, 4),
        "duration_seconds": round(duration, 3),
        "status": status,
    }
    logger.info(f"[{job_name}] Done. {result}")
    return result

# ─────────────────────────────────────────────────────────────────────────────
# Job 8 — Daily Cost Report email (16:00 UTC = 09:00 PDT / 08:00 PST)
# Rolling 24h window. Honors admin_settings.daily_cost_report_enabled.
# ─────────────────────────────────────────────────────────────────────────────

async def job_daily_cost_report() -> dict:
    """
    Build + send the daily KJLE cost report email to
    admin_settings.daily_cost_report_email (default sales@mobilewebmds.com)
    via Resend. Skips if daily_cost_report_enabled='false'.
    """
    job_name = "daily_cost_report"
    logger.info(f"[{job_name}] Starting...")
    t_start = time.monotonic()

    db = get_db()

    # Enabled flag
    try:
        res = db.table("admin_settings").select("value").eq("key", "daily_cost_report_enabled").execute()
        raw = (res.data[0].get("value") if res.data else "true") or "true"
        enabled = raw.strip().lower() in ("true", "1", "yes", "on")
    except Exception as e:
        logger.warning(f"[{job_name}] Could not read enabled flag: {e}")
        enabled = True

    if not enabled:
        notes = "SKIPPED — daily_cost_report_enabled=false"
        logger.info(f"[{job_name}] {notes}")
        await _log_job(job_name, status="skipped", notes=notes)
        return {"job": job_name, "status": "skipped", "reason": notes}

    # Recipient
    try:
        res = db.table("admin_settings").select("value").eq("key", "daily_cost_report_email").execute()
        recipient = (res.data[0].get("value") if res.data else "") or "sales@mobilewebmds.com"
    except Exception:
        recipient = "sales@mobilewebmds.com"
    recipient = recipient.strip() or "sales@mobilewebmds.com"

    # Sender (from_addr)
    try:
        res = db.table("admin_settings").select("value").eq("key", "daily_cost_report_sender").execute()
        sender = (res.data[0].get("value") if res.data else "") or "KJLE Reports <kjle@kjreportz.com>"
    except Exception:
        sender = "KJLE Reports <kjle@kjreportz.com>"
    sender = sender.strip() or "KJLE Reports <kjle@kjreportz.com>"

    # Build body
    from ..lib.daily_report import build_daily_report
    from ..lib.email_sender import send_email, is_configured

    try:
        subject, body = build_daily_report()
    except Exception as e:
        logger.error(f"[{job_name}] Report build failed: {e}")
        duration = time.monotonic() - t_start
        await _log_job(job_name, duration_seconds=duration, status="failed",
                       notes=f"build_error: {e}")
        return {"job": job_name, "status": "failed", "error": str(e)}

    if not is_configured():
        notes = "SKIPPED — RESEND_API_KEY not set (preview-only mode)"
        logger.warning(f"[{job_name}] {notes}; subject={subject!r}")
        duration = time.monotonic() - t_start
        await _log_job(job_name, duration_seconds=duration, status="skipped", notes=notes)
        return {
            "job": job_name, "status": "skipped", "reason": notes,
            "preview": {"to": recipient, "subject": subject, "body_len": len(body)},
        }

    result = await send_email(to=recipient, subject=subject, body_text=body, from_addr=sender)
    duration = time.monotonic() - t_start

    status = "success" if result.get("ok") else "failed"
    notes = f"to={recipient}, subject_len={len(subject)}, body_len={len(body)}, id={result.get('id')}"
    if not result.get("ok"):
        notes += f", error={result.get('error')}"

    # ── Belt-and-suspenders Searchbug balance alert ──────────────────────────
    # Catches days with zero fresh DNC lookups but a previously-recorded low
    # balance. Anti-spam handled inside the monitor (1 alert per threshold per
    # UTC day). Best-effort — never breaks the digest send.
    balance_alerts = 0
    try:
        from ..lib.searchbug_balance_monitor import check_and_alert_balance
        alert_result = await check_and_alert_balance()
        balance_alerts = int(alert_result.get("alerts_sent") or 0)
        if balance_alerts:
            notes += f", balance_alerts={balance_alerts}"
    except Exception as e:
        logger.error(f"[{job_name}] balance monitor check failed: {e}")

    await _log_job(job_name, duration_seconds=duration, status=status, notes=notes)

    return {
        "job":       job_name,
        "status":    status,
        "recipient": recipient,
        "subject":   subject,
        "email_id":  result.get("id"),
        "error":     result.get("error"),
        "balance_alerts_sent": balance_alerts,
        "duration_seconds": round(duration, 3),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Job 10 — Federal DNC list refresh (monthly, 1st @ 04:00 UTC)
# Source: /opt/fed_dnc_latest.zip (FCC subscriber portal download).
# Until Jim's FCC registration (submitted 2026-05-24) is approved, the
# file will not exist — job logs a warning and exits status=skipped.
# ─────────────────────────────────────────────────────────────────────────────

async def job_fed_dnc_refresh_monthly() -> dict:
    """
    Rebuild fed_dnc_list from /opt/fed_dnc_latest.zip.

    The FCC distributes the National DNC Registry as a zipped text file —
    one phone per line, 10 digits (no formatting). We normalize each to
    E.164 (+1XXXXXXXXXX) and chunk-upsert into fed_dnc_list.

    Missing file is NOT an error — Jim's FCC registration is still
    pending approval as of 2026-05-24. Logs a warning and returns
    status=skipped so the scheduler doesn't fire alerts.
    """
    job_name = "fed_dnc_refresh_monthly"
    logger.info(f"[{job_name}] Starting...")
    t_start = time.monotonic()

    if not os.path.exists(FED_DNC_FILE):
        notes = (
            f"SKIPPED — {FED_DNC_FILE} not present. "
            "Awaiting FCC National DNC Registry subscription approval "
            "(submitted 2026-05-24). Drop the latest .zip at this path "
            "and the next run will populate fed_dnc_list."
        )
        logger.warning(f"[{job_name}] {notes}")
        await _log_job(job_name, status="skipped", notes=notes)
        return {"job": job_name, "status": "skipped", "reason": notes}

    refresh_run = _today_iso()
    db = get_db()

    inserted = 0
    invalid  = 0

    try:
        with zipfile.ZipFile(FED_DNC_FILE, "r") as zf:
            # FCC bundles a single .txt — pick the first one regardless of name.
            text_members = [n for n in zf.namelist() if not n.endswith("/")]
            if not text_members:
                notes = f"FAILED — {FED_DNC_FILE} contains no files"
                logger.error(f"[{job_name}] {notes}")
                await _log_job(job_name, status="failed", notes=notes)
                return {"job": job_name, "status": "failed", "reason": notes}

            buffer: list[dict] = []
            with zf.open(text_members[0]) as fh:
                for raw_line in io.TextIOWrapper(fh, encoding="utf-8", errors="ignore"):
                    digits = "".join(c for c in raw_line.strip() if c.isdigit())
                    if len(digits) == 11 and digits.startswith("1"):
                        digits = digits[1:]
                    if len(digits) != 10:
                        invalid += 1
                        continue
                    buffer.append({
                        "phone": f"+1{digits}",
                    })
                    if len(buffer) >= FED_DNC_UPSERT_CHUNK:
                        db.table("fed_dnc_list").upsert(buffer, on_conflict="phone").execute()
                        inserted += len(buffer)
                        buffer.clear()

            if buffer:
                db.table("fed_dnc_list").upsert(buffer, on_conflict="phone").execute()
                inserted += len(buffer)
                buffer.clear()

    except Exception as e:
        duration = time.monotonic() - t_start
        notes = f"FAILED — {type(e).__name__}: {str(e)[:300]}"
        logger.error(f"[{job_name}] {notes}")
        await _log_job(job_name, duration_seconds=duration, status="failed", notes=notes)
        return {"job": job_name, "status": "failed", "error": str(e)}

    duration = time.monotonic() - t_start
    notes = f"inserted={inserted}, invalid={invalid}, refresh_run={refresh_run}"
    await _log_job(job_name, leads_processed=inserted, duration_seconds=duration,
                   status="success", notes=notes)
    return {
        "job":              job_name,
        "inserted":         inserted,
        "invalid":          invalid,
        "refresh_run":      refresh_run,
        "duration_seconds": round(duration, 3),
        "status":           "success",
    }


# ─────────────────────────────────────────────────────────────────────────────
# Job 11 — NANPA invalid-prefix refresh (monthly, 1st @ 04:30 UTC)
# Source: /opt/nanpa_latest.csv (NANPA monthly export).
# Same first-run posture as the FCC job — file may not exist; we warn
# and skip rather than fail.
# ─────────────────────────────────────────────────────────────────────────────

async def job_nanpa_refresh_monthly() -> dict:
    """
    Rebuild nanpa_carrier_prefixes from /opt/nanpa_latest.csv (NANPA
    Thousands-Block Assignment, All Regions, Augmented).

    Source: https://reports.nanpa.com/public/ThousandsBlockAssignment_All_Augmented.zip
    Schema target: nanpa_carrier_prefixes (Slice 1A migration). PK is
    npa_nxx_x (7 chars = NPA + NXX + thousands-block digit).

    NANPA does NOT publish an explicit mobile/landline/voip flag - we derive
    it from the carrier name via carrier_lookup.classify_line_type().

    Defensive CSV parsing - accepts common NANPA-export header variants:
        npa,nxx,thousands-block,ocn,company,...
        NPA,NXX,Block,OCN,Company,...
    Stray columns are ignored. Malformed rows count as `invalid` and skip.

    Missing file is NOT an error - same posture as job_fed_dnc_refresh_monthly.
    """
    from ..lib.carrier_lookup import classify_line_type

    job_name = "nanpa_refresh_monthly"
    logger.info(f"[{job_name}] Starting...")
    t_start = time.monotonic()

    if not os.path.exists(NANPA_FILE):
        notes = (
            f"SKIPPED - {NANPA_FILE} not present. Drop the latest NANPA "
            "Thousands-Block Assignment CSV at this path and the next run "
            "will populate nanpa_carrier_prefixes."
        )
        logger.warning(f"[{job_name}] {notes}")
        await _log_job(job_name, status="skipped", notes=notes)
        return {"job": job_name, "status": "skipped", "reason": notes}

    db = get_db()

    inserted = 0
    invalid  = 0
    UPSERT_CHUNK = 2_000

    def _get(row, *keys):
        """Case-insensitive lookup over a list of candidate keys."""
        lower = {(k or "").strip().lower(): v for k, v in row.items()}
        for k in keys:
            v = lower.get(k.lower())
            if v is not None and str(v).strip():
                return str(v).strip()
        return None

    try:
        with open(NANPA_FILE, "r", encoding="utf-8", errors="ignore", newline="") as fh:
            reader = csv.DictReader(fh)
            buffer: list[dict] = []
            for row in reader:
                npa_raw   = _get(row, "npa", "area_code")
                nxx_raw   = _get(row, "nxx", "exchange")
                block_raw = _get(row, "block", "thousands-block", "thousands_block", "x")
                if not (npa_raw and nxx_raw and block_raw):
                    invalid += 1
                    continue

                npa = "".join(c for c in npa_raw if c.isdigit())
                nxx = "".join(c for c in nxx_raw if c.isdigit())
                block = "".join(c for c in block_raw if c.isdigit())

                if len(npa) != 3 or len(nxx) != 3 or len(block) != 1:
                    invalid += 1
                    continue

                npa_nxx_x = f"{npa}{nxx}{block}"

                carrier = _get(row, "assigned to", "code holder", "company", "carrier", "company_name", "block_holder")
                ocn     = _get(row, "ocn", "operating_company_number")
                state   = _get(row, "state", "region_state")
                region  = _get(row, "region", "nanpa_region")
                status  = _get(row, "status", "block_status")

                line_type = classify_line_type(carrier, ocn)

                buffer.append({
                    "npa_nxx_x":    npa_nxx_x,
                    "npa":          npa,
                    "nxx":          nxx,
                    "block":        block,
                    "carrier":      carrier,
                    "line_type":    line_type,
                    "ocn":          ocn,
                    "state":        (state or "").upper()[:2] or None,
                    "region":       region,
                    "status":       status,
                })

                if len(buffer) >= UPSERT_CHUNK:
                    db.table("nanpa_carrier_prefixes").upsert(
                        buffer, on_conflict="npa_nxx_x"
                    ).execute()
                    inserted += len(buffer)
                    buffer.clear()

            if buffer:
                db.table("nanpa_carrier_prefixes").upsert(
                    buffer, on_conflict="npa_nxx_x"
                ).execute()
                inserted += len(buffer)
                buffer.clear()

    except Exception as e:
        duration = time.monotonic() - t_start
        notes = f"FAILED - {type(e).__name__}: {str(e)[:300]}"
        logger.error(f"[{job_name}] {notes}")
        await _log_job(job_name, duration_seconds=duration, status="failed", notes=notes)
        return {"job": job_name, "status": "failed", "error": str(e)}

    # Clear the in-process lru_cache so subsequent lookups pick up fresh data
    try:
        from ..lib import carrier_lookup
        carrier_lookup.clear_cache()
    except Exception:
        pass

    duration = time.monotonic() - t_start
    notes = f"inserted={inserted}, invalid={invalid}"
    await _log_job(job_name, leads_processed=inserted, duration_seconds=duration,
                   status="success", notes=notes)
    return {
        "job":              job_name,
        "inserted":         inserted,
        "invalid":          invalid,
        "duration_seconds": round(duration, 3),
        "status":           "success",
    }

# ─────────────────────────────────────────────────────────────────────────────
# Job 12 — TCPA litigator list refresh (weekly, Sunday @ 04:00 UTC)
# Phase 4 Layer 3 Slice 3A. Pulls from get_active_tcpa_provider().fetch_latest_list().
# Dormant-safe: if the provider has no env vars set, returns an empty list and
# we no-op without touching tcpa_litigators. After UPSERT, computes a delta vs
# the pre-refresh snapshot and emails a weekly digest to the daily-report
# recipient via Resend.
# ─────────────────────────────────────────────────────────────────────────────

async def job_tcpa_refresh_weekly() -> dict:
    """
    Refresh the tcpa_litigators table from the active vendor and email the
    weekly delta digest. Cadence: Sunday 04:00 UTC.

    Empty list handling (Section 3.5 of the design doc):
      - empty -> empty: log "no-op (list not yet provisioned)" + skipped status
      - non-empty -> empty: WARNING, send investigate-empty email, do NOT
        delete existing rows, skip digest, return failed
    """
    from ..lib.tcpa_provider import get_active_tcpa_provider
    from ..lib.email_sender import send_email, is_configured as _email_configured

    job_name = "tcpa_refresh_weekly"
    logger.info(f"[{job_name}] Starting...")
    t_start = time.monotonic()
    db = get_db()

    # 1) Snapshot pre-refresh phones
    try:
        old_rows = (
            db.table("tcpa_litigators").select("phone").execute().data or []
        )
    except Exception as e:
        # Table missing = migration not run. Treat as failed but don't crash.
        duration = time.monotonic() - t_start
        notes = f"FAILED — tcpa_litigators read failed: {type(e).__name__}: {e}"
        logger.error(f"[{job_name}] {notes}")
        await _log_job(job_name, duration_seconds=duration, status="failed", notes=notes)
        return {"job": job_name, "status": "failed", "error": str(e)}

    old_phones = {r["phone"] for r in old_rows if r.get("phone")}

    # 2) Fetch latest list from active provider
    provider = get_active_tcpa_provider()
    try:
        new_list = await provider.fetch_latest_list()
    except Exception as e:
        duration = time.monotonic() - t_start
        notes = f"FAILED — provider.fetch_latest_list raised: {type(e).__name__}: {e}"
        logger.error(f"[{job_name}] {notes}")
        await _log_job(job_name, duration_seconds=duration, status="failed", notes=notes)
        return {"job": job_name, "status": "failed", "error": str(e)}

    new_phones = {row["phone"] for row in new_list if row.get("phone")}

    # 2a) Dormant / empty list handling
    if not new_list:
        if not old_phones:
            duration = time.monotonic() - t_start
            notes = (
                "SKIPPED — provider returned empty list and tcpa_litigators "
                "is also empty (list not yet provisioned; set "
                "TCPA_LIST_CSV_URL to activate)"
            )
            logger.info(f"[{job_name}] {notes}")
            await _log_job(job_name, duration_seconds=duration, status="skipped", notes=notes)
            return {"job": job_name, "status": "skipped", "reason": notes}

        # Empty payload but existing data: do NOT delete. Investigate.
        duration = time.monotonic() - t_start
        notes = (
            f"FAILED — provider returned empty list but tcpa_litigators has "
            f"{len(old_phones)} existing rows. Existing data preserved. "
            "Subject 'TCPA refresh returned empty — investigate' email sent."
        )
        logger.error(f"[{job_name}] {notes}")
        await _send_tcpa_empty_investigation_email(existing_count=len(old_phones))
        await _log_job(job_name, duration_seconds=duration, status="failed", notes=notes)
        return {"job": job_name, "status": "failed", "reason": notes}

    # 3) UPSERT all returned rows (preserves added_at via on_conflict)
    upserted = 0
    upsert_errors = 0
    now_iso = _now_iso()
    UPSERT_CHUNK = 1_000

    buffer: list[dict] = []
    for row in new_list:
        phone = row.get("phone")
        if not phone:
            continue
        payload = {
            "phone":             phone,
            "source":            provider.name,
            "name":              row.get("name"),
            "state":             row.get("state"),
            "case_count":        row.get("case_count"),
            "last_refreshed_at": now_iso,
            "metadata":          row.get("metadata") or {},
        }
        buffer.append(payload)
        if len(buffer) >= UPSERT_CHUNK:
            try:
                db.table("tcpa_litigators").upsert(buffer, on_conflict="phone").execute()
                upserted += len(buffer)
            except Exception as e:
                upsert_errors += len(buffer)
                logger.error(f"[{job_name}] upsert chunk failed: {e}")
            buffer.clear()

    if buffer:
        try:
            db.table("tcpa_litigators").upsert(buffer, on_conflict="phone").execute()
            upserted += len(buffer)
        except Exception as e:
            upsert_errors += len(buffer)
            logger.error(f"[{job_name}] final upsert chunk failed: {e}")
        buffer.clear()

    # 4) Compute delta
    added   = sorted(new_phones - old_phones)
    removed = sorted(old_phones - new_phones)

    # Build a lookup of added rows for the digest (phone -> row dict)
    new_by_phone = {row["phone"]: row for row in new_list if row.get("phone")}

    # 5) Persist last_refresh timestamp
    try:
        db.table("admin_settings").upsert(
            {"key": "tcpa_list_last_refresh_at", "value": now_iso, "updated_at": now_iso},
            on_conflict="key",
        ).execute()
    except Exception as e:
        logger.warning(f"[{job_name}] admin_settings last_refresh write failed: {e}")

    # 6) Send weekly digest
    digest_status = "skipped"
    digest_error: Optional[str] = None
    try:
        if _email_configured():
            digest_status, digest_error = await _send_tcpa_weekly_digest(
                added_phones=added,
                removed_phones=removed,
                added_rows_by_phone=new_by_phone,
                total_list_size=len(new_phones),
                provider_name=provider.name,
                refreshed_at_iso=now_iso,
            )
        else:
            logger.warning(f"[{job_name}] RESEND_API_KEY not set — digest skipped")
    except Exception as e:
        digest_error = str(e)
        digest_status = "failed"
        logger.error(f"[{job_name}] digest send failed: {e}")

    duration = time.monotonic() - t_start
    notes = (
        f"upserted={upserted}, upsert_errors={upsert_errors}, "
        f"added={len(added)}, removed={len(removed)}, "
        f"total={len(new_phones)}, digest_status={digest_status}"
    )
    if digest_error:
        notes += f", digest_error={digest_error[:120]}"

    status = "success" if upsert_errors == 0 else "partial"
    await _log_job(
        job_name,
        leads_processed=upserted,
        duration_seconds=duration,
        status=status,
        notes=notes,
    )
    return {
        "job":             job_name,
        "status":          status,
        "upserted":        upserted,
        "upsert_errors":   upsert_errors,
        "added":           len(added),
        "removed":         len(removed),
        "total_list_size": len(new_phones),
        "digest_status":   digest_status,
        "digest_error":    digest_error,
        "duration_seconds": round(duration, 3),
    }


# ── Weekly delta digest email — Slice 3A Step 7 ──────────────────────────────

async def _send_tcpa_weekly_digest(
    *,
    added_phones: list[str],
    removed_phones: list[str],
    added_rows_by_phone: dict,
    total_list_size: int,
    provider_name: str,
    refreshed_at_iso: str,
) -> tuple[str, Optional[str]]:
    """
    Build + send the weekly TCPA delta digest. Returns (status, error).
    'success' | 'failed' | 'skipped'. Reused recipient + sender as the
    daily report so we don't fan out new admin_settings keys.
    """
    from ..lib.email_sender import send_email

    db = get_db()

    # Recipient (same key as daily_cost_report)
    try:
        res = db.table("admin_settings").select("value").eq("key", "daily_cost_report_email").execute()
        recipient = (res.data[0].get("value") if res.data else "") or "sales@mobilewebmds.com"
    except Exception:
        recipient = "sales@mobilewebmds.com"
    recipient = (recipient or "").strip() or "sales@mobilewebmds.com"

    try:
        res = db.table("admin_settings").select("value").eq("key", "daily_cost_report_sender").execute()
        sender = (res.data[0].get("value") if res.data else "") or "KJLE Reports <kjle@kjreportz.com>"
    except Exception:
        sender = "KJLE Reports <kjle@kjreportz.com>"
    sender = (sender or "").strip() or "KJLE Reports <kjle@kjreportz.com>"

    today = date.today().isoformat()
    n_added   = len(added_phones)
    n_removed = len(removed_phones)
    subject = f"KJLE TCPA list refresh — {today} — +{n_added} added, -{n_removed} removed"

    # Compact body for the zero-change case
    if n_added == 0 and n_removed == 0:
        body = f"TCPA list refresh: no changes. Total list size: {total_list_size}."
        result = await send_email(to=recipient, subject=subject, body_text=body, from_addr=sender)
        return ("success" if result.get("ok") else "failed"), result.get("error")

    # Build the long-form digest. Next refresh is 7 days from the just-completed
    # refresh, not from now() — keeps the email accurate even if digest send is
    # delayed by a slow Resend round-trip.
    try:
        ref_dt = datetime.fromisoformat(refreshed_at_iso.replace("Z", "+00:00"))
        if ref_dt.tzinfo is None:
            ref_dt = ref_dt.replace(tzinfo=timezone.utc)
        next_refresh = (ref_dt + timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S UTC")
    except Exception:
        next_refresh = (datetime.now(timezone.utc) + timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S UTC")
    refreshed_at_human = refreshed_at_iso.replace("T", " ").split("+")[0].split(".")[0] + " UTC"

    lines = [
        "TCPA list refresh complete.",
        "",
        f"Total list size: {total_list_size}",
        f"Added this week: {n_added}",
        f"Removed this week: {n_removed}",
        "",
    ]

    if added_phones:
        lines.append("ADDED:")
        # Cap at 100 displayed so the email stays readable on big refreshes
        for ph in added_phones[:100]:
            row = added_rows_by_phone.get(ph) or {}
            name  = (row.get("name") or "").strip()
            state = (row.get("state") or "").strip()
            # ph is already E.164 (+1XXXXXXXXXX); don't prepend another '+'
            label = f"  {ph}"
            if name and state:
                label += f"  {name} ({state})"
            elif name:
                label += f"  {name}"
            elif state:
                label += f"  ({state})"
            lines.append(label)
        if len(added_phones) > 100:
            lines.append(f"  ... + {len(added_phones) - 100} more")
        lines.append("")

    if removed_phones:
        lines.append("REMOVED:")
        for ph in removed_phones[:100]:
            lines.append(f"  {ph}  (no longer on source list)")
        if len(removed_phones) > 100:
            lines.append(f"  ... + {len(removed_phones) - 100} more")
        lines.append("")

    # "Notable" pattern — v1 just notes which state had the most additions
    state_counts: dict = {}
    for ph in added_phones:
        st = ((added_rows_by_phone.get(ph) or {}).get("state") or "").strip().upper()
        if st:
            state_counts[st] = state_counts.get(st, 0) + 1
    if state_counts and n_added > 0:
        top_state, top_n = max(state_counts.items(), key=lambda kv: kv[1])
        if top_n >= 2:
            lines.append(
                f"Notable: {top_n}/{n_added} new additions from {top_state} — "
                f"{top_state} continues to lead litigation volume."
            )
            lines.append("")

    lines.append(f"Source: {provider_name}")
    lines.append(f"Last refresh: {refreshed_at_human}")
    lines.append(f"Next refresh: {next_refresh}")

    body = "\n".join(lines).rstrip() + "\n"
    result = await send_email(to=recipient, subject=subject, body_text=body, from_addr=sender)
    return ("success" if result.get("ok") else "failed"), result.get("error")


async def _send_tcpa_empty_investigation_email(*, existing_count: int) -> None:
    """
    Sent when the provider returned [] but tcpa_litigators is NOT empty.
    Indicates a vendor-side outage or credential expiry. Existing data is
    preserved; we just alert.
    """
    from ..lib.email_sender import send_email, is_configured

    if not is_configured():
        logger.warning("tcpa_refresh_weekly: RESEND_API_KEY not set; investigate-empty email skipped")
        return

    db = get_db()
    try:
        res = db.table("admin_settings").select("value").eq("key", "daily_cost_report_email").execute()
        recipient = (res.data[0].get("value") if res.data else "") or "sales@mobilewebmds.com"
    except Exception:
        recipient = "sales@mobilewebmds.com"
    recipient = (recipient or "").strip() or "sales@mobilewebmds.com"

    today = date.today().isoformat()
    subject = f"KJLE TCPA refresh returned empty — investigate ({today})"
    body = (
        "TCPA list refresh returned an EMPTY payload from the active provider, "
        f"but tcpa_litigators currently has {existing_count} existing rows.\n"
        "\n"
        "Existing data preserved (no delete). This typically indicates:\n"
        "  - Vendor outage / credential expiry\n"
        "  - CSV URL changed without notice\n"
        "  - Auth header / API key change\n"
        "\n"
        "Check TCPA_LIST_CSV_URL + TCPA_LIST_API_KEY env vars on Render. "
        "Re-trigger with POST /scheduler/run/tcpa_refresh_weekly after fix.\n"
    )
    try:
        await send_email(to=recipient, subject=subject, body_text=body)
    except Exception as e:
        logger.error(f"tcpa_refresh_weekly: investigate-empty email send failed: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# Job 13 — Nightly Website Audit / WebSignalz bulk-fill (00:30 UTC)
# Free httpx path — $0.00, no Firecrawl. Fills ~22 signals for leads where
# last_audited_at IS NULL, ordered by pain_score DESC (highest-value first).
# Fetches and processes in CHUNKS; no OFFSET — last_audited_at IS NULL predicate
# advances the cursor naturally after each chunk to avoid loading all rows at once.
# ─────────────────────────────────────────────────────────────────────────────

async def job_website_audit_nightly() -> dict:
    """
    Nightly bulk-fill of WebSignalz signals via the free httpx fetch path.

    - Fires at 05:30 UTC (moved from 00:30 — avoids typical Render deploy window 19:00-04:00 UTC)
    - Up to WEBSITE_AUDIT_NIGHTLY_LIMIT leads per run (default 15000), overridable via
      admin_settings key 'website_audit_nightly_limit'
    - Targets: website IS NOT NULL AND last_audited_at IS NULL, pain_score DESC
    - Fetches in chunks of WEBSITE_AUDIT_FETCH_CHUNK (default 2000), overridable via
      admin_settings key 'website_audit_fetch_chunk'; no OFFSET pagination — the
      last_audited_at IS NULL predicate advances the cursor after each chunk
    - Concurrent: asyncio.Semaphore(website_audit_concurrency, default 10) per chunk
    - Reuses _fetch_html_free + _parse_signals_full from website_audit.py (single source)
    - Unreachable sites: is_parked=True, website_has_ssl=False, last_audited_at=now()
    - Failures: last_audited_at=now() written so the lead is not retried forever
    - Reachable sites: full ~22 signals + last_audited_at written (mirrors batch-free endpoint)
    - Hard time ceiling: stops cleanly after WEBSITE_AUDIT_NIGHTLY_MAX_SECONDS (default 6h)
    - _log_job() fires on EVERY exit path via try/finally — including CancelledError/SIGTERM
    - Memory: peak RSS sampled after each chunk; safety valve breaks cleanly at
      WEBSITE_AUDIT_RSS_LIMIT_MB (default 1400 MB, overridable via admin_settings
      'website_audit_rss_limit_mb'); gc.collect() + del leads run after each chunk
    """
    job_name = "website_audit_nightly"
    logger.info(f"[{job_name}] Starting...")
    t_start      = time.monotonic()
    rss_start_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss

    nightly_limit  = int(await _get_admin_setting("website_audit_nightly_limit", WEBSITE_AUDIT_NIGHTLY_LIMIT))
    fetch_chunk    = int(await _get_admin_setting("website_audit_fetch_chunk", WEBSITE_AUDIT_FETCH_CHUNK))
    max_seconds    = float(await _get_admin_setting("website_audit_nightly_max_seconds", WEBSITE_AUDIT_NIGHTLY_MAX_SECONDS))
    concurrency    = int(await _get_admin_setting("website_audit_concurrency", WEBSITE_AUDIT_CONCURRENCY))
    respect_robots = str(await _get_admin_setting("website_audit_respect_robots", WEBSITE_AUDIT_RESPECT_ROBOTS)).strip().lower() in ("true", "1", "yes", "on")
    rss_limit_mb   = float(await _get_admin_setting("website_audit_rss_limit_mb", WEBSITE_AUDIT_RSS_LIMIT_MB))
    robots_cache: dict = {}

    db = get_db()

    audited          = 0
    unreachable      = 0
    failed           = 0
    robots_skipped   = 0
    total_seen       = 0
    db_writes        = 0
    chunks_processed = 0
    peak_rss_mb      = rss_start_kb / 1024

    lock = asyncio.Lock()
    sem  = asyncio.Semaphore(concurrency)

    # Checkpoint: write a "started" row immediately so we can detect OOM/SIGKILL
    # (which bypasses the finally block). If the next scheduler_log row for this
    # job is still "started", the process was killed before the finally block ran.
    await _log_job(
        job_name,
        leads_processed=0,
        duration_seconds=0.0,
        status="started",
        notes=(
            f"v=slice21, nightly_limit={nightly_limit}, max_seconds={max_seconds}, "
            f"concurrency={concurrency}, fetch_chunk={fetch_chunk}, "
            f"rss_start_mb={rss_start_kb / 1024:.1f}"
        ),
    )

    async def _do_one_lead(lead: dict) -> None:
        nonlocal audited, unreachable, failed, robots_skipped, total_seen, db_writes

        if time.monotonic() - t_start >= max_seconds:
            return

        lead_id = lead["id"]
        website = (lead.get("website") or "").strip()

        if not website:
            async with lock:
                unreachable += 1
                total_seen  += 1
            return

        if respect_robots:
            _rurl   = website if website.startswith(("http://", "https://")) else f"https://{website}"
            _parsed = urllib.parse.urlparse(_rurl)
            _host   = _parsed.netloc or _parsed.path.split("/")[0]
            if not await asyncio.wait_for(wa_check_robots_allowed(_host, _rurl, robots_cache), timeout=6.0):
                try:
                    db.table("leads").update({
                        "last_audited_at": datetime.now(timezone.utc).isoformat(),
                    }).eq("id", lead_id).execute()
                except Exception:
                    pass
                async with lock:
                    robots_skipped += 1
                    db_writes      += 1
                    total_seen     += 1
                return

        try:
            html, final_url, status_code, load_ms = await asyncio.wait_for(wa_fetch_html_free_with_status(website), timeout=35.0)

            if html is None:
                db.table("leads").update({
                    "is_parked":          True,
                    "website_has_ssl":    False,
                    "last_audited_at":    datetime.now(timezone.utc).isoformat(),
                    "website_status_code": status_code,  # None for connection failure; 4xx/5xx for server errors
                }).eq("id", lead_id).execute()
                async with lock:
                    unreachable += 1
                    db_writes   += 1
            else:
                # CPU-bound: 24+ regex passes on arbitrary HTML — belongs in a thread, not the event loop.
                signals = await asyncio.wait_for(
                    asyncio.to_thread(wa_parse_signals_full, html, final_url),
                    timeout=20.0,
                )
                # Name-website verification — zero new fetches, reuses already-fetched HTML
                biz_name  = (lead.get("business_name") or "").strip()
                nv, nm_sc = wa_verify_name_website(
                    biz_name,
                    wa_extract_title_text(html),
                    wa_extract_h1_text(html),
                    final_url,
                )
                signals["name_website_verified"] = nv
                signals["name_match_score"]      = nm_sc
                signals["website_status_code"]   = status_code  # 200 on success path
                if load_ms is not None:
                    signals["website_load_ms"] = load_ms
                safe_signals = {k: v for k, v in signals.items() if k in WA_FULL_AUDIT_COLUMNS}
                safe_signals["last_audited_at"] = datetime.now(timezone.utc).isoformat()
                db.table("leads").update(safe_signals).eq("id", lead_id).execute()
                async with lock:
                    audited   += 1
                    db_writes += 1

        except Exception as e:
            logger.error(f"[{job_name}] Lead {lead_id} failed: {type(e).__name__}: {e}")
            try:
                db.table("leads").update({
                    "last_audited_at": datetime.now(timezone.utc).isoformat(),
                }).eq("id", lead_id).execute()
            except Exception:
                pass
            async with lock:
                failed    += 1
                db_writes += 1

        async with lock:
            total_seen += 1

    async def _process_lead_gated(lead: dict) -> None:
        async with sem:
            await _do_one_lead(lead)

    try:
        while True:
            if time.monotonic() - t_start >= max_seconds:
                logger.info(f"[{job_name}] Time ceiling reached ({max_seconds}s) — stopping cleanly")
                break

            if total_seen >= nightly_limit:
                break

            chunk_size = min(fetch_chunk, nightly_limit - total_seen)

            try:
                leads = (
                    db.table("leads")
                    .select("id, website, business_name")
                    .eq("is_active", True)
                    .not_.is_("website", "null")
                    .is_("last_audited_at", "null")
                    .order("pain_score", desc=True)
                    .limit(chunk_size)
                    .execute()
                    .data or []
                )
            except Exception as e:
                logger.error(f"[{job_name}] Chunk query failed (chunk {chunks_processed + 1}): {e}")
                break

            if not leads:
                logger.info(f"[{job_name}] No more eligible leads — done")
                break

            db_writes_before = db_writes
            await asyncio.gather(*[_process_lead_gated(lead) for lead in leads], return_exceptions=True)
            chunks_processed += 1

            # Sample RSS after each chunk on Linux (ru_maxrss is kilobytes); track peak
            rss_kb     = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            rss_mb_now = rss_kb / 1024
            if rss_mb_now > peak_rss_mb:
                peak_rss_mb = rss_mb_now
            if peak_rss_mb > 400:
                logger.warning(
                    f"[{job_name}] peak_rss_mb={peak_rss_mb:.1f} exceeds 400 MB — "
                    f"approaching memory ceiling"
                )

            logger.info(
                f"[{job_name}] chunk {chunks_processed} done: "
                f"leads={len(leads)}, audited={audited}, unreachable={unreachable}, "
                f"failed={failed}, total_seen={total_seen}, rss_mb={rss_mb_now:.1f}"
            )
            # Checkpoint row: if OOM/SIGKILL hits mid-run, this shows how far we got.
            await _log_job(
                job_name,
                leads_processed=audited,
                duration_seconds=time.monotonic() - t_start,
                status="checkpoint",
                notes=(
                    f"chunk={chunks_processed}, audited={audited}, unreachable={unreachable}, "
                    f"failed={failed}, total_seen={total_seen}, rss_mb={rss_mb_now:.1f}"
                ),
            )

            if db_writes == db_writes_before:
                # All leads in chunk had blank websites — predicate won't advance; break to avoid spin
                logger.warning(
                    f"[{job_name}] Chunk {chunks_processed} returned {len(leads)} leads "
                    f"but 0 DB writes (blank-website leads?) — breaking to avoid infinite loop"
                )
                break

            # RSS safety valve: clean stop before OOM; job resumes next run via IS NULL predicate
            if peak_rss_mb > rss_limit_mb:
                logger.warning(
                    f"[{job_name}] website_audit_rss_high: peak_rss_mb={peak_rss_mb:.1f} > "
                    f"rss_limit_mb={rss_limit_mb:.0f} MB — stopping cleanly after chunk "
                    f"{chunks_processed} (job resumes next run; IS NULL predicate advances)"
                )
                break

            # Free chunk data before next iteration to prevent RSS accumulation across chunks
            del leads
            gc.collect()

    finally:
        duration = time.monotonic() - t_start
        status = (
            "partial" if failed > 0 and (audited + unreachable) > 0
            else ("failed" if failed > 0 and audited == 0 and unreachable == 0 else "success")
        )
        notes = (
            f"audited={audited}, unreachable={unreachable}, failed={failed}, "
            f"robots_skipped={robots_skipped}, total_seen={total_seen}, limit={nightly_limit}, "
            f"concurrency={concurrency}, duration={duration:.1f}s, "
            f"chunks_processed={chunks_processed}, peak_rss_mb={peak_rss_mb:.1f}"
        )
        await _log_job(
            job_name,
            leads_processed=audited,
            duration_seconds=duration,
            status=status,
            notes=notes,
        )

    result = {
        "job":              job_name,
        "audited":          audited,
        "unreachable":      unreachable,
        "failed":           failed,
        "robots_skipped":   robots_skipped,
        "total_seen":       total_seen,
        "duration_seconds": round(duration, 3),
        "status":           status,
    }
    logger.info(f"[{job_name}] Done. {result}")
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Job 17 — Nightly RDAP Domain-Expiry Check (07:00 UTC)
# Zero-cost: hits rdap.org public API. Fills domain_expires, domain_age_days,
# domain_expired, domain_expiring_soon for active leads with websites.
# These columns feed compute_pain_score_v1 (+25 domain_expired, +30
# domain_expiring_soon) but were never populated — this job fixes that.
# Candidate filter: domain_expires IS NULL AND domain_age_days IS NULL
# (both NULL = truly unseen). On RDAP failure, domain_age_days = -1 (sentinel)
# so the row is skipped on future runs and is_never retried forever.
# ─────────────────────────────────────────────────────────────────────────────

async def job_rdap_domain_check() -> dict:
    """
    Nightly bulk-fill of domain-expiry signals via rdap.org public API.

    - Fires at 07:00 UTC (clear of 05:30 audit, 07:30 pagespeed)
    - Up to rdap_nightly_limit leads per run (default 3000)
    - Targets: is_active AND website IS NOT NULL AND domain_expires IS NULL AND domain_age_days IS NULL
    - Concurrency: asyncio.Semaphore(rdap_concurrency, default 3) — RDAP servers rate-limit
    - On RDAP unavailable/404/parse-fail: write domain_age_days = -1 (sentinel = skip next run)
    - On expiration found: write domain_expires, domain_expired, domain_expiring_soon, domain_age_days
    - _log_job() fires on EVERY exit path via try/finally
    """
    job_name = "rdap_domain_check"
    logger.info(f"[HB] [{job_name}] Starting...")
    t_start = time.monotonic()

    run_limit   = int(await _get_admin_setting("rdap_nightly_limit",  RDAP_NIGHTLY_LIMIT))
    max_seconds = float(await _get_admin_setting("rdap_max_seconds",  RDAP_NIGHTLY_MAX_SECONDS))
    concurrency = int(await _get_admin_setting("rdap_concurrency",    RDAP_CONCURRENCY))

    db = get_db()

    processed       = 0
    filled          = 0
    sentinel_marked = 0
    failed          = 0
    total_seen      = 0
    chunks_processed = 0

    lock = asyncio.Lock()
    sem  = asyncio.Semaphore(concurrency)

    await _log_job(
        job_name,
        leads_processed=0,
        duration_seconds=0.0,
        status="started",
        notes=(
            f"run_limit={run_limit}, max_seconds={max_seconds}, "
            f"concurrency={concurrency}"
        ),
    )

    async def _do_one_lead(lead: dict) -> None:
        nonlocal processed, filled, sentinel_marked, failed, total_seen

        if time.monotonic() - t_start >= max_seconds:
            return

        lead_id = lead["id"]
        website = (lead.get("website") or "").strip()
        if not website:
            async with lock:
                total_seen += 1
            return

        # Extract registrable domain: strip scheme, leading www., path/query
        try:
            parsed = urllib.parse.urlparse(website if "://" in website else f"https://{website}")
            host   = parsed.netloc or parsed.path.split("/")[0]
            host   = host.split(":")[0].strip()  # drop port if present
            domain = host.lower()
            if domain.startswith("www."):
                domain = domain[4:]
            if not domain or "." not in domain:
                raise ValueError(f"unparseable domain: {domain!r}")
        except Exception as e:
            logger.warning(f"[{job_name}] Lead {lead_id} domain parse failed: {e}")
            try:
                db.table("leads").update({"domain_age_days": -1}).eq("id", lead_id).execute()
            except Exception:
                pass
            async with lock:
                sentinel_marked += 1
                total_seen += 1
            return

        rdap_url = f"https://rdap.org/domain/{domain}"

        # Jitter to avoid thundering herd across concurrent slots
        import random
        await asyncio.sleep(random.uniform(0.0, 0.5))

        try:
            async with httpx.AsyncClient(timeout=RDAP_HTTP_TIMEOUT, follow_redirects=True) as client:
                try:
                    resp = await client.get(rdap_url)
                except (httpx.TimeoutException, httpx.ConnectError):
                    # One retry on timeout/connect error
                    await asyncio.sleep(1.0)
                    resp = await client.get(rdap_url)

            if resp.status_code == 404:
                # NXDOMAIN / not found in RDAP — mark sentinel, don't retry
                db.table("leads").update({"domain_age_days": -1}).eq("id", lead_id).execute()
                async with lock:
                    sentinel_marked += 1
                    total_seen += 1
                return

            if resp.status_code >= 400:
                logger.warning(f"[{job_name}] Lead {lead_id} RDAP HTTP {resp.status_code} for {domain}")
                db.table("leads").update({"domain_age_days": -1}).eq("id", lead_id).execute()
                async with lock:
                    sentinel_marked += 1
                    total_seen += 1
                return

            data = resp.json()
            events = data.get("events") or []

            expiration_date   = None
            registration_date = None
            for ev in events:
                action = (ev.get("eventAction") or "").lower()
                ev_date_str = ev.get("eventDate") or ""
                if not ev_date_str:
                    continue
                try:
                    # ISO 8601 — may have timezone offset; parse to date only
                    ev_date = datetime.fromisoformat(ev_date_str.replace("Z", "+00:00")).date()
                except Exception:
                    continue
                if action == "expiration":
                    expiration_date = ev_date
                elif action == "registration":
                    registration_date = ev_date

            if expiration_date is None and registration_date is None:
                # RDAP returned data but no useful dates — mark sentinel
                db.table("leads").update({"domain_age_days": -1}).eq("id", lead_id).execute()
                async with lock:
                    sentinel_marked += 1
                    total_seen += 1
                return

            today = date.today()
            update: dict = {}

            if registration_date is not None:
                age_days = (today - registration_date).days
                update["domain_age_days"] = max(age_days, 0)
            else:
                # We have expiration but not registration — set age to 0 placeholder (not -1 sentinel)
                update["domain_age_days"] = 0

            if expiration_date is not None:
                update["domain_expires"]       = expiration_date.isoformat()
                update["domain_expired"]       = expiration_date < today
                update["domain_expiring_soon"] = (
                    not update["domain_expired"]
                    and expiration_date <= today + timedelta(days=RDAP_EXPIRING_SOON_DAYS)
                )

            db.table("leads").update(update).eq("id", lead_id).execute()
            async with lock:
                filled += 1
                total_seen += 1
            return

        except Exception as e:
            logger.error(f"[{job_name}] Lead {lead_id} ({domain}) error: {type(e).__name__}: {e}")
            try:
                db.table("leads").update({"domain_age_days": -1}).eq("id", lead_id).execute()
            except Exception:
                pass
            async with lock:
                sentinel_marked += 1
                total_seen += 1
            return

        finally:
            async with lock:
                processed += 1

    async def _process_lead_gated(lead: dict) -> None:
        async with sem:
            await _do_one_lead(lead)

    try:
        while True:
            if time.monotonic() - t_start >= max_seconds:
                logger.info(f"[HB] [{job_name}] Time ceiling reached ({max_seconds}s) — stopping cleanly")
                break

            if total_seen >= run_limit:
                break

            chunk_size = min(RDAP_FETCH_CHUNK, run_limit - total_seen)

            try:
                leads = (
                    db.table("leads")
                    .select("id, website")
                    .eq("is_active", True)
                    .not_.is_("website", "null")
                    .is_("domain_expires", "null")
                    .is_("domain_age_days", "null")
                    .order("pain_score", desc=True, nullsfirst=False)
                    .limit(chunk_size)
                    .execute()
                    .data or []
                )
            except Exception as e:
                logger.error(f"[{job_name}] Chunk query failed (chunk {chunks_processed + 1}): {e}")
                break

            if not leads:
                logger.info(f"[HB] [{job_name}] No more eligible leads — done")
                break

            await asyncio.gather(*[_process_lead_gated(lead) for lead in leads], return_exceptions=True)
            chunks_processed += 1

            logger.info(
                f"[HB] [{job_name}] chunk {chunks_processed} done: "
                f"leads={len(leads)}, filled={filled}, sentinel={sentinel_marked}, "
                f"total_seen={total_seen}"
            )
            await _log_job(
                job_name,
                leads_processed=filled,
                duration_seconds=time.monotonic() - t_start,
                status="checkpoint",
                notes=(
                    f"chunk={chunks_processed}, filled={filled}, "
                    f"sentinel_marked={sentinel_marked}, total_seen={total_seen}"
                ),
            )

            del leads
            gc.collect()

    finally:
        duration = time.monotonic() - t_start
        status = (
            "partial" if failed > 0 and filled > 0
            else ("failed" if failed > 0 and filled == 0 else "success")
        )
        notes = (
            f"filled={filled}, sentinel_marked={sentinel_marked}, failed={failed}, "
            f"total_seen={total_seen}, limit={run_limit}, "
            f"concurrency={concurrency}, duration={duration:.1f}s, "
            f"chunks_processed={chunks_processed}"
        )
        await _log_job(
            job_name,
            leads_processed=filled,
            duration_seconds=duration,
            status=status,
            notes=notes,
        )

    result = {
        "job":              job_name,
        "filled":           filled,
        "sentinel_marked":  sentinel_marked,
        "failed":           failed,
        "total_seen":       total_seen,
        "duration_seconds": round(duration, 3),
        "status":           status,
    }
    logger.info(f"[HB] [{job_name}] Done. {result}")
    return result


async def job_recompute_pain_backfill() -> dict:
    """
    Manual-trigger backfill: recomputes pain_score (v3) for active leads that
    either haven't been scored under v3 yet, or carry a broken-website signal
    (is_parked / no SSL / unreachable / 4xx+) that the v3 formula now weighs.

    - NOT on the APScheduler cron list — manual trigger only, via
      POST /kjle/v1/scheduler/run/recompute_pain_backfill
    - Targets: is_active = true
        AND (pain_score_version IS NULL OR pain_score_version < 3)
        AND (is_parked = true OR website_has_ssl = false OR website_reachable = false
             OR website_status_code >= 400)
    - Cursor pagination by id (id > last_id ORDER BY id LIMIT chunk) — no OFFSET
    - Chunk size from admin_settings 'recompute_pain_chunk' (default 500)
    - Per-run cap from admin_settings 'recompute_pain_limit' (default 100000)
    - Hard time ceiling from admin_settings 'recompute_pain_max_seconds' (default 3600)
    - DB-gentle: one chunk at a time, no concurrent fan-out
    - A chunk UPDATE that fails with 57014/timeout is logged and treated as
      non-fatal (that lead is skipped, the run continues)
    - _log_job() fires started/checkpoint(each chunk)/success rows, mirroring
      job_website_audit_nightly
    """
    job_name = "recompute_pain_backfill"
    logger.info(f"[{job_name}] Starting...")
    t_start = time.monotonic()

    chunk_size  = int(await _get_admin_setting("recompute_pain_chunk", 500))
    run_limit   = int(await _get_admin_setting("recompute_pain_limit", 100000))
    max_seconds = float(await _get_admin_setting("recompute_pain_max_seconds", 3600))

    # Lazy import — mirrors scripts/recompute_pain.py's sibling-path resolution
    import sys
    _scripts_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "scripts")
    if _scripts_dir not in sys.path:
        sys.path.insert(0, _scripts_dir)
    from ingest import compute_pain_score_v1  # type: ignore

    db = get_db()

    # Same fields the formula reads as scripts/recompute_pain.py's SELECT_FIELDS,
    # including the 4 broken-website columns + niche_slug.
    SELECT_FIELDS = ", ".join([
        "id", "niche_slug",
        # reputation
        "google_stars", "google_review_count", "g_maps_claimed",
        # seo
        "seo_schema_present", "mobile_friendly",
        "google_analytics", "google_pixel", "google_rank",
        # social
        "facebook_url", "instagram_url",
        "ads_facebook", "ads_adwords", "facebook_stars",
        # website
        "website", "uses_wordpress", "uses_shopify", "domain_expired",
        "is_parked", "website_has_ssl", "website_reachable", "website_status_code",
        # bizintel
        "domain_expiring_soon", "email_state",
    ])

    updated          = 0
    failed           = 0
    total_seen       = 0
    chunks_processed = 0
    last_id          = None

    await _log_job(
        job_name,
        leads_processed=0,
        duration_seconds=0.0,
        status="started",
        notes=f"chunk_size={chunk_size}, run_limit={run_limit}, max_seconds={max_seconds}",
    )

    try:
        while True:
            if time.monotonic() - t_start >= max_seconds:
                logger.info(f"[{job_name}] Time ceiling reached ({max_seconds}s) — stopping cleanly")
                break

            if total_seen >= run_limit:
                logger.info(f"[{job_name}] Run limit reached ({run_limit}) — stopping cleanly")
                break

            this_chunk = min(chunk_size, run_limit - total_seen)

            try:
                q = (
                    db.table("leads")
                    .select(SELECT_FIELDS)
                    .eq("is_active", True)
                    .not_.is_("last_audited_at", "null")
                    .or_("pain_score_version.is.null,pain_score_version.lt.3")
                    .order("id")
                    .limit(this_chunk)
                )
                if last_id is not None:
                    q = q.gt("id", last_id)
                leads = q.execute().data or []
            except Exception as e:
                logger.error(f"[{job_name}] Chunk query failed (chunk {chunks_processed + 1}): {e}")
                break

            if not leads:
                logger.info(f"[{job_name}] No more eligible leads — done")
                break

            for lead in leads:
                lead_id = lead["id"]
                last_id = lead_id
                try:
                    scores = compute_pain_score_v1(lead, lead.get("niche_slug") or "other")
                    payload = {
                        "pain_score":             scores["pain_score"],
                        "pain_score_website":     scores["pain_score_website"],
                        "pain_score_reputation":  scores["pain_score_reputation"],
                        "pain_score_seo":         scores["pain_score_seo"],
                        "pain_score_social":      scores["pain_score_social"],
                        "pain_score_bizintel":    scores["pain_score_bizintel"],
                        "pain_score_version":     scores["pain_score_version"],
                        "pain_score_computed_at": scores["pain_score_computed_at"],
                    }
                    try:
                        db.table("leads").update(payload).eq("id", lead_id).execute()
                        updated += 1
                    except Exception as e:
                        if any(p in repr(e) for p in ("57014", "timeout", "Timeout", "503", "504")):
                            logger.warning(f"[{job_name}] Lead {lead_id} UPDATE timed out (non-fatal, skipping): {e}")
                            failed += 1
                        else:
                            raise
                except Exception as e:
                    logger.error(f"[{job_name}] Lead {lead_id} failed: {type(e).__name__}: {e}")
                    failed += 1
                total_seen += 1

            chunks_processed += 1
            logger.info(
                f"[{job_name}] chunk {chunks_processed} done: "
                f"leads={len(leads)}, updated={updated}, failed={failed}, total_seen={total_seen}"
            )
            await _log_job(
                job_name,
                leads_processed=updated,
                duration_seconds=time.monotonic() - t_start,
                status="checkpoint",
                notes=(
                    f"chunk={chunks_processed}, updated={updated}, failed={failed}, "
                    f"total_seen={total_seen}, last_id={last_id}"
                ),
            )

    finally:
        duration = time.monotonic() - t_start
        status = (
            "partial" if failed > 0 and updated > 0
            else ("failed" if failed > 0 and updated == 0 else "success")
        )
        notes = (
            f"updated={updated}, failed={failed}, total_seen={total_seen}, "
            f"chunk_size={chunk_size}, run_limit={run_limit}, duration={duration:.1f}s, "
            f"chunks_processed={chunks_processed}"
        )
        await _log_job(
            job_name,
            leads_processed=updated,
            duration_seconds=duration,
            status=status,
            notes=notes,
        )

    result = {
        "job":              job_name,
        "updated":          updated,
        "failed":           failed,
        "total_seen":       total_seen,
        "duration_seconds": round(duration, 3),
        "status":           status,
    }
    logger.info(f"[{job_name}] Done. {result}")
    return result


# ─────────────────────────────────────────────────────────────────────────────
# PageSpeed helpers — used only by job_pagespeed_nightly
# ─────────────────────────────────────────────────────────────────────────────

_PAGESPEED_ENDPOINT = "https://www.googleapis.com/pagespeedonline/v5/runPagespeed"


async def _pagespeed_call(url: str, strategy: str, api_key: str):
    """
    One PageSpeed API call for the given strategy ('mobile' or 'desktop').
    Retries up to 3x on HTTP 500 with exponential backoff (30s → 60s → 120s, cap 180s).
    Returns (data_or_None, http_requests_made, all_retries_were_500).
    """
    backoff       = PAGESPEED_BACKOFF_INITIAL
    requests_made = 0
    last_was_500  = False

    for attempt in range(3):
        requests_made += 1
        try:
            async with httpx.AsyncClient(timeout=PAGESPEED_HTTP_TIMEOUT) as client:
                resp = await client.get(
                    _PAGESPEED_ENDPOINT,
                    params={
                        "url":      url,
                        "key":      api_key,
                        "strategy": strategy,
                        "category": "performance",
                    },
                )
            if resp.status_code == 500:
                last_was_500 = True
                logger.warning(
                    f"[pagespeed_nightly] 500 for {url}/{strategy} attempt {attempt + 1}"
                )
                if attempt < 2:
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, PAGESPEED_BACKOFF_MAX)
                continue

            last_was_500 = False
            resp.raise_for_status()
            return resp.json(), requests_made, False

        except httpx.HTTPStatusError as e:
            if e.response.status_code == 500:
                last_was_500 = True
                if attempt < 2:
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, PAGESPEED_BACKOFF_MAX)
                continue
            logger.warning(
                f"[pagespeed_nightly] HTTP {e.response.status_code} for {url}/{strategy}"
            )
            return None, requests_made, False

        except Exception as e:
            logger.warning(
                f"[pagespeed_nightly] error for {url}/{strategy}: {type(e).__name__}: {e}"
            )
            return None, requests_made, False

    return None, requests_made, last_was_500


def _pagespeed_parse_mobile(data: dict) -> dict:
    """Extract mobile pagespeed columns from Lighthouse JSON.
    FID proxy: total-blocking-time (TBT) — FID is deprecated in Lighthouse v10+.
    mobile_friendly: pagespeed_mobile >= 50 (Google 'Good' threshold heuristic).
    """
    lighthouse = data.get("lighthouseResult", {})
    audits     = lighthouse.get("audits", {})
    score      = lighthouse.get("categories", {}).get("performance", {}).get("score")

    mobile_score = round(float(score) * 100) if score is not None else None
    lcp_ms       = audits.get("largest-contentful-paint", {}).get("numericValue")
    cls_v        = audits.get("cumulative-layout-shift", {}).get("numericValue")
    tbt_ms       = audits.get("total-blocking-time", {}).get("numericValue")

    return {
        "pagespeed_mobile": mobile_score,
        "pagespeed_lcp":    round(float(lcp_ms) / 1000, 2) if lcp_ms is not None else None,
        "pagespeed_cls":    round(float(cls_v), 4)          if cls_v  is not None else None,
        "pagespeed_fid":    round(float(tbt_ms), 1)         if tbt_ms is not None else None,
        "mobile_friendly":  (mobile_score is not None and mobile_score >= 50),
    }


def _pagespeed_parse_desktop(data: dict) -> dict:
    """Extract desktop performance score from Lighthouse JSON."""
    score = (
        data.get("lighthouseResult", {})
            .get("categories", {})
            .get("performance", {})
            .get("score")
    )
    return {
        "pagespeed_desktop": round(float(score) * 100) if score is not None else None,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Job 14 — Nightly PageSpeed Enrichment / WebSignalz Phase 2 (02:30 UTC)
# Populates: pagespeed_mobile, pagespeed_desktop, pagespeed_lcp, pagespeed_cls,
#            pagespeed_fid, mobile_friendly, pagespeed_checked_at
# ─────────────────────────────────────────────────────────────────────────────

async def job_pagespeed_nightly() -> dict:
    """
    Nightly bulk-fill of PageSpeed Insights columns (WebSignalz Phase 2).

    - Fires at 02:30 UTC (clear: email_clean 00:00, stage3 01:00,
      website_audit 01:30, stale_cleanup 02:00, stage4 03:00)
    - Targets: website IS NOT NULL AND pagespeed_checked_at IS NULL, pain_score DESC
    - 'pagespeed_nightly_limit' leads/run (default 12000, 12k x 2 calls = 24k = daily cap)
    - Concurrent: asyncio.Semaphore(pagespeed_concurrency, default 12) per sub-batch
    - Rate ceiling: 240 API calls/minute (sliding window; conservative throttle)
    - Daily cap: PAGESPEED_DAILY_CAP (24000) shared across all concurrent tasks
    - 500 backoff: 30s -> 60s -> 120s, cap 180s; up to 3 retries per call;
      on exhaustion marks pagespeed_checked_at=now() with null scores and continues
    - 500-spike guard: >=20 consecutive all-500 outcomes -> 5-min recovery sleep (all tasks)
    - Time ceiling: 'pagespeed_nightly_max_seconds' default 21600 (6h)
    - FID proxy: total-blocking-time (TBT) -- FID deprecated in Lighthouse v10+
    - mobile_friendly: pagespeed_mobile >= 50
    - Skips cleanly when PAGESPEED_API_KEY not set
    - Writes scheduler_log row on completion
    """
    from ..config import settings

    job_name = "pagespeed_nightly"
    logger.info(f"[{job_name}] Starting...")
    t_start = time.monotonic()

    api_key = settings.PAGESPEED_API_KEY
    if not api_key:
        notes = "SKIPPED — PAGESPEED_API_KEY not set in environment"
        logger.warning(f"[{job_name}] {notes}")
        await _log_job(job_name, status="skipped", notes=notes)
        return {"job": job_name, "status": "skipped", "reason": notes}

    nightly_limit = int(await _get_admin_setting("pagespeed_nightly_limit", PAGESPEED_NIGHTLY_LIMIT))
    max_seconds   = float(await _get_admin_setting("pagespeed_nightly_max_seconds", PAGESPEED_NIGHTLY_MAX_SECONDS))
    concurrency   = int(await _get_admin_setting("pagespeed_concurrency", PAGESPEED_CONCURRENCY))
    sub_batch     = 200

    db = get_db()

    # ── Shared mutable counters (all mutations guarded by lock) ──────────────
    enriched     = 0  # both strategies returned data
    partial      = 0  # only one strategy returned data, or both null (site failed all retries)
    skipped      = 0  # empty/missing website
    failed       = 0  # unexpected exception; lead still marked checked
    total_seen   = 0
    total_calls  = 0
    consec_500s  = 0
    spike_active = False

    lock = asyncio.Lock()
    sem  = asyncio.Semaphore(concurrency)

    # spike gate: normally set (green); cleared during recovery sleep (red for all tasks)
    spike_clear = asyncio.Event()
    spike_clear.set()

    # sliding-window rate limiter: max 240 calls per 60-second window
    call_ts      = deque()
    call_ts_lock = asyncio.Lock()

    async def _rate_gate() -> None:
        """Block until a rate-limit token is available (ceiling: 240 calls/60 s)."""
        while True:
            async with call_ts_lock:
                now = time.monotonic()
                while call_ts and now - call_ts[0] > 60.0:
                    call_ts.popleft()
                if len(call_ts) < 240:
                    call_ts.append(now)
                    return
                sleep_secs = 60.0 - (now - call_ts[0]) + 0.05
            await asyncio.sleep(sleep_secs)

    async def _do_one_lead(lead: dict) -> None:
        nonlocal enriched, partial, skipped, failed, total_seen, total_calls, consec_500s, spike_active

        # bail immediately if we are already past the time ceiling
        if time.monotonic() - t_start >= max_seconds:
            return

        lead_id = lead["id"]
        website = (lead.get("website") or "").strip()

        if not website:
            async with lock:
                skipped    += 1
                total_seen += 1
            return

        url = website if website.startswith(("http://", "https://")) else f"https://{website}"

        try:
            # ── Mobile call ──────────────────────────────────────────────────
            await spike_clear.wait()
            async with lock:
                cap_hit = total_calls >= PAGESPEED_DAILY_CAP
            if cap_hit:
                return  # leave lead unchecked; re-eligible tomorrow

            await _rate_gate()
            mob_data, mob_calls, mob_all500 = await _pagespeed_call(url, "mobile", api_key)

            do_spike = False
            async with lock:
                total_calls += mob_calls
                if mob_all500:
                    consec_500s += 1
                    local_consec = consec_500s
                else:
                    consec_500s = 0
                    local_consec = 0
                if local_consec >= PAGESPEED_SPIKE_THRESHOLD and not spike_active:
                    spike_active = True
                    do_spike = True

            if do_spike:
                spike_clear.clear()
                logger.warning(
                    f"[{job_name}] 500-spike ({local_consec} consecutive calls) — "
                    f"sleeping {PAGESPEED_SPIKE_SLEEP}s then resuming"
                )
                await asyncio.sleep(PAGESPEED_SPIKE_SLEEP)
                async with lock:
                    consec_500s  = 0
                    spike_active = False
                spike_clear.set()

            # ── Desktop call ─────────────────────────────────────────────────
            await spike_clear.wait()
            async with lock:
                cap_hit = total_calls >= PAGESPEED_DAILY_CAP

            if cap_hit:
                # mobile already done; commit what we have and count as partial
                try:
                    upd: dict = {"pagespeed_checked_at": datetime.now(timezone.utc).isoformat()}
                    if mob_data:
                        upd.update(_pagespeed_parse_mobile(mob_data))
                    db.table("leads").update(upd).eq("id", lead_id).execute()
                except Exception:
                    pass
                async with lock:
                    partial    += 1
                    total_seen += 1
                return

            await _rate_gate()
            desk_data, desk_calls, desk_all500 = await _pagespeed_call(url, "desktop", api_key)

            do_spike = False
            async with lock:
                total_calls += desk_calls
                if desk_all500:
                    consec_500s += 1
                    local_consec = consec_500s
                else:
                    consec_500s = 0
                    local_consec = 0
                if local_consec >= PAGESPEED_SPIKE_THRESHOLD and not spike_active:
                    spike_active = True
                    do_spike = True

            if do_spike:
                spike_clear.clear()
                logger.warning(
                    f"[{job_name}] 500-spike ({local_consec} consecutive calls) — "
                    f"sleeping {PAGESPEED_SPIKE_SLEEP}s then resuming"
                )
                await asyncio.sleep(PAGESPEED_SPIKE_SLEEP)
                async with lock:
                    consec_500s  = 0
                    spike_active = False
                spike_clear.set()

            # ── DB write (always sets pagespeed_checked_at) ──────────────────
            update: dict = {"pagespeed_checked_at": datetime.now(timezone.utc).isoformat()}
            if mob_data:
                update.update(_pagespeed_parse_mobile(mob_data))
            if desk_data:
                update.update(_pagespeed_parse_desktop(desk_data))
            db.table("leads").update(update).eq("id", lead_id).execute()

            async with lock:
                if mob_data and desk_data:
                    enriched += 1
                else:
                    partial  += 1
                total_seen += 1

        except Exception as e:
            logger.error(f"[{job_name}] Lead {lead_id} failed: {type(e).__name__}: {e}")
            try:
                db.table("leads").update({
                    "pagespeed_checked_at": datetime.now(timezone.utc).isoformat(),
                }).eq("id", lead_id).execute()
            except Exception:
                pass
            async with lock:
                failed     += 1
                total_seen += 1

    async def _process_lead_gated(lead: dict) -> None:
        async with sem:
            await _do_one_lead(lead)

    # ── Main pagination loop ─────────────────────────────────────────────────
    offset = 0

    while True:
        if time.monotonic() - t_start >= max_seconds:
            logger.info(f"[{job_name}] Time ceiling reached ({max_seconds}s) — stopping cleanly")
            break

        async with lock:
            seen_snap  = total_seen
            calls_snap = total_calls

        if calls_snap >= PAGESPEED_DAILY_CAP:
            logger.info(f"[{job_name}] Daily API cap reached ({PAGESPEED_DAILY_CAP}) — stopping cleanly")
            break

        if seen_snap >= nightly_limit:
            break

        batch_size = min(sub_batch, nightly_limit - seen_snap)

        try:
            leads = (
                db.table("leads")
                .select("id, website")
                .eq("is_active", True)
                .not_.is_("website", "null")
                .is_("pagespeed_checked_at", "null")
                .order("pain_score", desc=True)
                .range(offset, offset + batch_size - 1)
                .execute()
                .data or []
            )
        except Exception as e:
            logger.error(f"[{job_name}] Sub-batch query failed at offset={offset}: {e}")
            break

        if not leads:
            logger.info(f"[{job_name}] No more eligible leads at offset={offset} — done")
            break

        # Dispatch sub-batch concurrently; gather completes before next batch is fetched
        await asyncio.gather(*[_process_lead_gated(lead) for lead in leads])

        offset += len(leads)

        if len(leads) < batch_size:
            break

    # ── Final stats ──────────────────────────────────────────────────────────
    duration = time.monotonic() - t_start
    cap_note  = " [daily cap reached]" if total_calls >= PAGESPEED_DAILY_CAP else ""
    status    = (
        "partial" if failed > 0 and (enriched + partial + skipped) > 0
        else ("failed" if failed > 0 and enriched == 0 and partial == 0 else "success")
    )
    notes = (
        f"enriched={enriched}, partial={partial}, skipped={skipped}, failed={failed}, "
        f"total_seen={total_seen}, api_calls={total_calls}{cap_note}, "
        f"limit={nightly_limit}, concurrency={concurrency}, duration={duration:.1f}s"
    )

    await _log_job(
        job_name,
        leads_processed=enriched + partial,
        duration_seconds=duration,
        status=status,
        notes=notes,
    )

    result = {
        "job":              job_name,
        "enriched":         enriched,
        "partial":          partial,
        "skipped":          skipped,
        "failed":           failed,
        "total_seen":       total_seen,
        "api_calls":        total_calls,
        "duration_seconds": round(duration, 3),
        "status":           status,
    }
    logger.info(f"[{job_name}] Done. {result}")
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Job 15 — Nightly Axe Scan Enqueue / WebSignalz Phase 3 (04:00 UTC)
# Top-up scan_jobs queue with leads where accessibility_scanned_at IS NULL.
# Only does cheap DB inserts; the VPS daemon (kjle-scan-daemon) handles scanning.
# ─────────────────────────────────────────────────────────────────────────────

async def job_axe_scan_nightly() -> dict:
    """
    Nightly top-up enqueue for the axe accessibility scanner (WebSignalz Phase 3).

    - Fires at 04:00 UTC. Overlaps pagespeed window but only does cheap DB inserts;
      the VPS daemon (kjle-scan-daemon, concurrency 4) does the actual scanning.
    - TOP-UP SEMANTICS: counts scan_jobs WHERE status='queued'. If queued >=
      AXE_QUEUE_TARGET, logs and exits — prevents unbounded queue growth.
      Otherwise enqueues (target - queued) leads.
    - Lead selection: accessibility_scanned_at IS NULL, ORDER BY pain_score DESC.
      Fetched in chunks of AXE_SCAN_FETCH_CHUNK (default 2000) — never loads all at once.
    - URL normalization: prefixes https:// if website does not start with http.
    - Priority 1 (LOW) — below on-demand client/PURL scans (priority 3-9).
    - Idempotency: skips leads that already have a queued or running scan_jobs row.
    - Hard time ceiling: AXE_SCAN_NIGHTLY_MAX_SECONDS (default 30 min).
    - _log_job fires on EVERY exit path via try/finally.
    """
    job_name = "axe_scan_nightly"
    logger.info(f"[{job_name}] Starting...")
    t_start = time.monotonic()

    target      = int(await _get_admin_setting("axe_queue_target", AXE_QUEUE_TARGET))
    max_seconds = float(await _get_admin_setting("axe_scan_nightly_max_seconds", AXE_SCAN_NIGHTLY_MAX_SECONDS))
    fetch_chunk = int(await _get_admin_setting("axe_scan_fetch_chunk", AXE_SCAN_FETCH_CHUNK))

    db = get_db()

    enqueued         = 0
    skipped          = 0
    chunks_processed = 0
    queue_before     = 0
    queue_after      = 0
    status           = "success"
    _queue_full      = False

    try:
        # Count currently queued jobs
        try:
            count_resp = (
                db.table("scan_jobs")
                .select("id", count="exact")
                .eq("status", "queued")
                .execute()
            )
            queue_before = count_resp.count or 0
        except Exception as e:
            logger.error(f"[{job_name}] Queue count failed: {e}")
            status = "failed"
            queue_before = 0

        if queue_before >= target:
            logger.info(f"[{job_name}] Queue already full ({queue_before} >= {target}) — exiting")
            _queue_full = True
            status = "skipped_queue_full"
        else:
            slots = target - queue_before
            logger.info(f"[{job_name}] queue_before={queue_before}, target={target}, slots_to_fill={slots}")

            # Load active scan set ONCE before the loop. Bounded by queue target (~5000 rows)
            # so no URL-length problem. NULL lead_ids (on-demand/PURL scans) are filtered out.
            already_active: set = set()
            do_loop = True
            try:
                active_resp = (
                    db.table("scan_jobs")
                    .select("lead_id")
                    .in_("status", ["queued", "running"])
                    .execute()
                )
                already_active = {
                    str(r["lead_id"])
                    for r in (active_resp.data or [])
                    if r.get("lead_id") is not None
                }
            except Exception as e:
                logger.error(
                    f"[{job_name}] Startup active-set query failed: {e} "
                    f"— aborting to avoid duplicates"
                )
                status = "failed"
                do_loop = False

            offset = 0
            max_iterations = 100
            iteration = 0

            while do_loop and enqueued < slots:
                if time.monotonic() - t_start >= max_seconds:
                    logger.info(f"[{job_name}] Time ceiling reached ({max_seconds}s) — stopping cleanly")
                    break

                iteration += 1
                if iteration > max_iterations:
                    logger.warning(
                        f"[{job_name}] Max-iterations guard triggered ({max_iterations}) "
                        f"— stopping to prevent runaway DB reads (regression signal)"
                    )
                    if status == "success":
                        status = "partial"
                    break

                chunk_size = min(fetch_chunk, slots - enqueued)

                try:
                    leads = (
                        db.table("leads")
                        .select("id, website")
                        .eq("is_active", True)
                        .not_.is_("website", "null")
                        .neq("website", "")
                        .is_("accessibility_scanned_at", "null")
                        .order("pain_score", desc=True)
                        .range(offset, offset + chunk_size - 1)
                        .execute()
                        .data or []
                    )
                except Exception as e:
                    logger.error(f"[{job_name}] Chunk query failed (chunk {chunks_processed + 1}): {e}")
                    status = "partial"
                    break

                if not leads:
                    logger.info(f"[{job_name}] No more eligible leads — done")
                    break

                chunks_processed += 1
                offset += len(leads)

                rows_to_insert = []
                for lead in leads:
                    if str(lead["id"]) in already_active:
                        skipped += 1
                        continue
                    website = (lead.get("website") or "").strip()
                    if not website:
                        skipped += 1
                        continue
                    if not website.startswith("http"):
                        website = f"https://{website}"
                    rows_to_insert.append({
                        "url":      website,
                        "lead_id":  lead["id"],
                        "priority": 1,
                    })

                inserted_this_chunk = 0
                if rows_to_insert:
                    try:
                        db.table("scan_jobs").insert(rows_to_insert).execute()
                        inserted_this_chunk = len(rows_to_insert)
                        enqueued += inserted_this_chunk
                        # Belt-and-braces: track newly enqueued leads to prevent double-enqueue
                        for row in rows_to_insert:
                            already_active.add(str(row["lead_id"]))
                    except Exception as e:
                        logger.error(f"[{job_name}] Insert failed (chunk {chunks_processed}): {e}")
                        if status == "success":
                            status = "partial"
                        break

                logger.info(
                    f"[{job_name}] chunk {chunks_processed}: "
                    f"leads={len(leads)}, inserted={inserted_this_chunk}, "
                    f"skipped_chunk={len(leads) - inserted_this_chunk}, enqueued_total={enqueued}"
                )

            # Count queue after enqueue
            try:
                after_resp = (
                    db.table("scan_jobs")
                    .select("id", count="exact")
                    .eq("status", "queued")
                    .execute()
                )
                queue_after = after_resp.count or 0
            except Exception:
                queue_after = queue_before + enqueued

    finally:
        duration = time.monotonic() - t_start
        notes = (
            f"enqueued={enqueued}, queue_before={queue_before}, queue_after={queue_after}, "
            f"target={target}, chunks_processed={chunks_processed}, duration={duration:.1f}s"
        )
        await _log_job(
            job_name,
            leads_processed=enqueued,
            duration_seconds=duration,
            status=status,
            notes=notes,
        )

    result = {
        "job":              job_name,
        "enqueued":         enqueued,
        "skipped":          skipped,
        "queue_before":     queue_before,
        "queue_after":      queue_after,
        "target":           target,
        "chunks_processed": chunks_processed,
        "duration_seconds": round(duration, 3),
        "status":           status,
    }
    logger.info(f"[{job_name}] Done. {result}")
    return result


# ─────────────────────────────────────────────────────────────────────────────
# JOB DISPATCH MAP — maps name → async callable
# ─────────────────────────────────────────────────────────────────────────────

async def job_pipeline_watchdog_hourly():
    job_name = "pipeline_watchdog_hourly"
    t0 = time.time()
    try:
        out = await _hw_run_watchdog(digest=False)
        overall = out.get("result", {}).get("overall", "?")
        await _log_job(job_name, duration_seconds=time.time() - t0, status="success",
                       notes=f"overall={overall}")
        return out
    except Exception as e:
        await _log_job(job_name, duration_seconds=time.time() - t0, status="failed",
                       notes=str(e))
        raise


async def job_pipeline_watchdog_digest():
    job_name = "pipeline_watchdog_digest"
    t0 = time.time()
    try:
        out = await _hw_run_watchdog(digest=True)
        overall = out.get("result", {}).get("overall", "?")
        await _log_job(job_name, duration_seconds=time.time() - t0, status="success",
                       notes=f"overall={overall} digest=True")
        return out
    except Exception as e:
        await _log_job(job_name, duration_seconds=time.time() - t0, status="failed",
                       notes=str(e))
        raise


# ─────────────────────────────────────────────────────────────────────────────
# job_tz_backfill_nightly — drain leads.timezone NULL rows
# ─────────────────────────────────────────────────────────────────────────────

async def job_tz_backfill_nightly() -> dict:
    """
    Drain leads.timezone = NULL for active US leads using tz_backfill.
    Keyset-paginates by id within a ~120s wall budget per run; the 3-hourly
    tz_backfill_catchup trigger (same function) drains the backlog over 1-2
    days hands-off. Idempotent.
    """
    from ..lib.tz_backfill import run_tz_backfill

    job_name = "tz_backfill_nightly"
    logger.info(f"[{job_name}] Starting...")
    t_start = time.monotonic()
    db = get_db()

    result = run_tz_backfill(db, budget_seconds=120.0)
    elapsed = time.monotonic() - t_start
    summary = (
        f"tz_backfill complete: assigned={result['assigned']}, skipped={result['skipped']}, "
        f"pages={result['pages']}, remaining={result['remaining']}, elapsed={elapsed:.1f}s"
    )
    logger.info(f"[{job_name}] {summary}")
    await _log_job(job_name, leads_processed=result["assigned"], duration_seconds=elapsed,
                   status="failed" if result.get("error") and not result["assigned"] else "success",
                   notes=summary)
    return {"job": job_name, "assigned": result["assigned"], "skipped": result["skipped"],
            "pages": result["pages"], "remaining": result["remaining"],
            "elapsed_seconds": round(elapsed, 1)}


# ─────────────────────────────────────────────────────────────────────────────
# job_refresh_leads_email_stats — write leads email metrics to stats_cache
# ─────────────────────────────────────────────────────────────────────────────

async def job_refresh_leads_email_stats() -> dict:
    """
    Write leads email-clean throughput/backlog stats into stats_cache so the
    job_heartbeat.py probe can read from cache instead of running a full-table
    COUNT on 1.26M rows every 15 minutes (was up to 200s per run).
    Keys written:
      'leads_email_clean_stats' — {throughput_1440m, backlog, last_output_at}
    """
    job_name = "refresh_leads_email_stats"
    db = get_db()
    now_iso = datetime.now(timezone.utc).isoformat()

    cutoff_1440 = (datetime.now(timezone.utc) - timedelta(minutes=1440)).isoformat()
    cutoff_60   = (datetime.now(timezone.utc) - timedelta(minutes=60)).isoformat()

    try:
        # Build stats using multiple small targeted queries rather than one
        # monster aggregate. Each query uses existing partial indexes.
        rows_1440 = (
            db.table("leads")
            .select("id", count="exact")
            .not_.is_("email", "null").neq("email", "")
            .gt("email_cleaned_at", cutoff_1440)
            .limit(1)
            .execute()
        )
        throughput_1440 = rows_1440.count or 0

        rows_60 = (
            db.table("leads")
            .select("id", count="exact")
            .not_.is_("email", "null").neq("email", "")
            .gt("email_cleaned_at", cutoff_60)
            .limit(1)
            .execute()
        )
        throughput_60 = rows_60.count or 0

        # last_output_at: most recent email_cleaned_at
        last_rows = (
            db.table("leads")
            .select("email_cleaned_at")
            .not_.is_("email_cleaned_at", "null")
            .order("email_cleaned_at", desc=True)
            .limit(1)
            .execute()
        )
        last_output_at = (last_rows.data or [{}])[0].get("email_cleaned_at")

        stats_data = {
            "throughput_1440m": throughput_1440,
            "throughput_60m":   throughput_60,
            "last_output_at":   last_output_at,
            "refreshed_at":     now_iso,
        }

        db.table("stats_cache").upsert(
            {"key": "leads_email_clean_stats", "data": stats_data, "refreshed_at": now_iso},
            on_conflict="key",
        ).execute()

        logger.info(
            f"[{job_name}] updated stats_cache: throughput_1440={throughput_1440}, "
            f"throughput_60={throughput_60}"
        )
        return {"job": job_name, "status": "ok", **stats_data}
    except Exception as exc:
        logger.error(f"[{job_name}] failed: {exc}", exc_info=True)
        return {"job": job_name, "status": "error", "error": str(exc)[:200]}


JOB_FUNCTIONS = {
    "classify_segments":    job_classify_segments,
    "enrich_stage1":        job_enrich_stage1,
    "cost_digest":          job_cost_digest,
    "stale_cleanup":        job_stale_cleanup,
    "email_clean_nightly":      job_email_clean_nightly,
    "email_clean_midday":       job_email_clean_midday,
    "email_clean_poll_batches": job_email_clean_poll_batches,
    "enrich_stage3_nightly":    job_enrich_stage3_nightly,
    # STUBBED 2026-07-19 (Jim): Firecrawl deep-enrichment obsolete post pain-scoring redesign — owner/services/areas unused. Left intact but unscheduled. Re-enable by uncommenting.
    # "enrich_stage4_nightly": job_enrich_stage4_nightly,
    "daily_cost_report":    job_daily_cost_report,
    "fed_dnc_refresh_monthly": job_fed_dnc_refresh_monthly,
    "nanpa_refresh_monthly":   job_nanpa_refresh_monthly,
    "tcpa_refresh_weekly":     job_tcpa_refresh_weekly,
    "website_audit_nightly":        job_website_audit_nightly,
    "pagespeed_nightly":            job_pagespeed_nightly,
    "axe_scan_nightly":             job_axe_scan_nightly,
    "provider_classify_nightly":    job_provider_classify_nightly,
    "recompute_pain_backfill":      job_recompute_pain_backfill,
    "rdap_domain_check":            job_rdap_domain_check,
    "pipeline_watchdog_hourly":     job_pipeline_watchdog_hourly,
    "pipeline_watchdog_digest":     job_pipeline_watchdog_digest,
}


# ─────────────────────────────────────────────────────────────────────────────
# setup_scheduler — called from main.py lifespan
# ─────────────────────────────────────────────────────────────────────────────

def setup_scheduler() -> AsyncIOScheduler:
    """
    Creates and configures the APScheduler AsyncIOScheduler.
    Registers all 5 jobs. Returns the scheduler (caller must call .start() and .shutdown()).
    """
    scheduler = AsyncIOScheduler(timezone="UTC")

    # Job 1: classify_segments — every 6 hours, phased to :05 past the hour.
    # Previously a bare IntervalTrigger(hours=6), which phases off app-boot
    # time and had drifted onto the same :34-:36 minute as email_clean_poll_batches.
    # Concurrent heavy UPDATEs on `leads` at that shared minute caused repeated
    # statement_timeout failures (2026-09-12 incident). CronTrigger pins the
    # minute so it can't drift back.
    scheduler.add_job(
        job_classify_segments,
        trigger=CronTrigger(hour="0,6,12,18", minute=5),
        id="classify_segments",
        name="Auto-Classify Segments",
        replace_existing=True,
        misfire_grace_time=300,
    )

    # Job 2: enrich_stage1 -- DISABLED: replaced by workers/enrich_daemon/daemon.py
    # The standalone always-on daemon processes the backlog concurrently (25 parallel
    # fetches vs serial) and uses enrichment_locked for race safety. Disabling here
    # prevents double-processing; the daemon is the sole Stage-1 writer.
    # scheduler.add_job(
    #     job_enrich_stage1,
    #     trigger=IntervalTrigger(hours=12),
    #     id="enrich_stage1",
    #     name="Auto-Enrich Stage 1",
    #     replace_existing=True,
    #     misfire_grace_time=600,
    # )

    # Job 3: cost_digest — daily at 08:00 UTC
    scheduler.add_job(
        job_cost_digest,
        trigger=CronTrigger(hour=8, minute=0),
        id="cost_digest",
        name="Daily Cost Digest",
        replace_existing=True,
        misfire_grace_time=1800,
    )

    # Job 4: stale_cleanup — daily at 02:00 UTC
    scheduler.add_job(
        job_stale_cleanup,
        trigger=CronTrigger(hour=2, minute=0),
        id="stale_cleanup",
        name="Stale Lead Cleanup",
        replace_existing=True,
        misfire_grace_time=1800,
    )

    # Job 5: email_clean_nightly (V2) — daily at 00:00 UTC (midnight)
    # Submits N x 25K-email batches via POST /api/v1/batches. Defaults to 4
    # batches/night (configurable via admin_settings). Prioritizes HOT > WARM
    # > COLD > unclassified, pain_score DESC.
    scheduler.add_job(
        job_email_clean_nightly,
        trigger=CronTrigger(hour=0, minute=0),
        id="email_clean_nightly",
        name="Nightly Email Clean Submit (Truelist v2)",
        replace_existing=True,
        misfire_grace_time=3600,  # 1-hour grace window
    )

    # Job 5a: email_clean_midday — second daily run at 12:00 UTC (12h offset).
    # Same logic as Job 5; row-level batch-id exclusion prevents double-submit.
    scheduler.add_job(
        job_email_clean_midday,
        trigger=CronTrigger(hour=12, minute=0),
        id="email_clean_midday",
        name="Midday Email Clean Submit (Truelist v2, 2nd daily run)",
        replace_existing=True,
        misfire_grace_time=3600,
        max_instances=1,
        coalesce=True,
    )

    # Job 5b: email_clean_poll_batches — every 30 minutes
    # Companion poller to the nightly submitter. Picks up in-flight
    # truelist_batches rows, persists state, and ingests annotated CSV
    # once Truelist marks a batch `completed`. Idempotent — also runs as
    # the webhook-fallback when /webhooks/truelist/batch-complete misses.
    scheduler.add_job(
        job_email_clean_poll_batches,
        trigger=IntervalTrigger(minutes=30),
        id="email_clean_poll_batches",
        name="Truelist Batch Poller (30min)",
        replace_existing=True,
        misfire_grace_time=900,
    )

    # Job 6 (enrich_stage3_nightly) and Job 7 (enrich_stage4_nightly) are
    # DELIVERABLE-TRIGGERED ONLY — not registered here. Trigger manually via
    # POST /scheduler/run/enrich_stage3_nightly or enrich_stage4_nightly.
    # Both jobs respect the admin_settings kill-switch
    # (stage3_nightly_enabled / stage4_nightly_enabled) and cost_guard caps.

    # Job 8: daily_cost_report — daily at 16:00 UTC (09:00 PDT / 08:00 PST)
    # Rolling 24h cost + pipeline digest emailed via Resend
    scheduler.add_job(
        job_daily_cost_report,
        trigger=CronTrigger(hour=16, minute=0),
        id="daily_cost_report",
        name="Daily Cost Report Email",
        replace_existing=True,
        misfire_grace_time=1800,
    )

    # Job 10: fed_dnc_refresh_monthly — 1st of every month @ 04:00 UTC
    # Rebuilds fed_dnc_list from /opt/fed_dnc_latest.zip. Until Jim's FCC
    # registration (submitted 2026-05-24) is approved, this job logs a
    # warning and exits skipped — does NOT fail.
    scheduler.add_job(
        job_fed_dnc_refresh_monthly,
        trigger=CronTrigger(day=1, hour=4, minute=0),
        id="fed_dnc_refresh_monthly",
        name="Federal DNC List Refresh (monthly)",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Job 11: nanpa_refresh_monthly — 1st of every month @ 04:30 UTC
    # Rebuilds nanpa_blocked_prefixes from /opt/nanpa_latest.csv. Same
    # first-run posture as the FCC job — missing file warns and skips.
    scheduler.add_job(
        job_nanpa_refresh_monthly,
        trigger=CronTrigger(day=1, hour=4, minute=30),
        id="nanpa_refresh_monthly",
        name="NANPA Invalid Prefix Refresh (monthly)",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Job 12: tcpa_refresh_weekly — Sunday @ 04:00 UTC (Phase 4 Layer 3 Slice 3A)
    # Mirrors the active TCPA litigator-list vendor into tcpa_litigators and
    # emails a weekly delta digest. Dormant-safe when TCPA_LIST_CSV_URL is
    # unset — no crash, no false positives.
    scheduler.add_job(
        job_tcpa_refresh_weekly,
        trigger=CronTrigger(day_of_week="sun", hour=4, minute=0),
        id="tcpa_refresh_weekly",
        name="TCPA Litigator List Refresh (weekly)",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Job 13: website_audit_nightly — daily at 05:30 UTC
    # Free httpx bulk-fill of WebSignalz signals (~22) for leads where
    # last_audited_at IS NULL. Moved from 00:30 to 05:30 (Slice 19) to land
    # after the typical WebSignalz slice deploy window (observed 19:00-04:00 UTC),
    # which was killing the job mid-run via Render SIGTERM + scheduler.shutdown().
    # 05:30 is clear of: email_clean (00:00), stale_cleanup (02:00), axe_scan (04:00).
    scheduler.add_job(
        job_website_audit_nightly,
        trigger=CronTrigger(hour=5, minute=30),
        id="website_audit_nightly",
        name="Nightly Website Audit (WebSignalz bulk-fill, free)",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Job 14: pagespeed_nightly — daily at 07:30 UTC (WebSignalz Phase 2)
    # Keyed PageSpeed Insights bulk-fill: mobile+desktop scores + LCP/CLS/TBT.
    # Moved from 02:30 to 07:30 (Slice 19) — same reason as website_audit above.
    # Overlaps website_audit window (05:30-11:30) but they are independent jobs
    # and the DB + network load is acceptable. 07:30 clear of all other daily crons.
    scheduler.add_job(
        job_pagespeed_nightly,
        trigger=CronTrigger(hour=7, minute=30),
        id="pagespeed_nightly",
        name="Nightly PageSpeed Enrichment (WebSignalz Phase 2)",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Job 15: axe_scan_nightly — daily at 04:00 UTC (WebSignalz Phase 3)
    # Cheap DB inserts only — top-up scan_jobs queue with unscanned leads.
    # The VPS daemon (kjle-scan-daemon) does the actual axe scanning.
    # 04:00 overlaps pagespeed window but adds negligible CPU/memory load.
    scheduler.add_job(
        job_axe_scan_nightly,
        trigger=CronTrigger(hour=4, minute=0),
        id="axe_scan_nightly",
        name="Nightly Axe Scan Enqueue (WebSignalz Phase 3)",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Job 16: provider_classify_nightly — daily at 03:30 UTC
    # TIER-1 string-match classifier for new valid leads with email_provider='unknown'.
    # No DNS, no external calls. 03:30 is clear of all other daily crons:
    # email_clean=0:00, stale_cleanup=2:00, axe_scan=4:00, website_audit=5:30,
    # pagespeed=7:30, cost_digest=8:00, daily_cost_report=16:00.
    scheduler.add_job(
        job_provider_classify_nightly,
        trigger=CronTrigger(hour=3, minute=30),
        id="provider_classify_nightly",
        name="Nightly Email Provider Classify (TIER-1)",
        replace_existing=True,
        misfire_grace_time=1800,
    )

    # Job 17: rdap_domain_check — daily at 07:00 UTC
    # Zero-cost RDAP fill: populates domain_expires, domain_age_days,
    # domain_expired, domain_expiring_soon for active leads with websites.
    # 07:00 is clear of all daily crons (audit=05:30, pagespeed=07:30).
    # max_instances=1, coalesce=True: only one run at a time; misfired
    # runs collapse to one so a deploy gap never causes double-run.
    scheduler.add_job(
        job_rdap_domain_check,
        trigger=CronTrigger(hour=7, minute=0),
        id="rdap_domain_check",
        name="Nightly RDAP Domain-Expiry Check",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )

    # Job 18: pipeline_watchdog_hourly — every hour at :20
    # Snapshots pipeline health and alerts on first-red transition. Pinned to
    # :20 to avoid colliding with email_clean_poll_batches (:00/:30) and
    # classify_segments (:05). misfire_grace_time=600 so a brief deploy gap
    # doesn't cause a double-fire; max_instances=1 + coalesce prevents
    # concurrent runs if a prior check is still waiting on the DB.
    scheduler.add_job(
        job_pipeline_watchdog_hourly,
        trigger=CronTrigger(minute=20),
        id="pipeline_watchdog_hourly",
        name="Pipeline Health Watchdog (hourly)",
        replace_existing=True,
        misfire_grace_time=600,
        max_instances=1,
        coalesce=True,
    )

    # Job 19: pipeline_watchdog_digest — daily at 08:45 America/Los_Angeles
    # Sends the full health digest email at 8:45 AM Pacific so the owner sees
    # it at the start of the work day. misfire_grace_time=1800 handles a brief
    # service restart around that window.
    scheduler.add_job(
        job_pipeline_watchdog_digest,
        trigger=CronTrigger(hour=8, minute=45, timezone="America/Los_Angeles"),
        id="pipeline_watchdog_digest",
        name="Pipeline Health Digest (daily 08:45 America/Los_Angeles)",
        replace_existing=True,
        misfire_grace_time=1800,
        max_instances=1,
        coalesce=True,
    )

    # Job 20: tz_backfill_nightly — daily at 05:00 UTC
    # Drains leads.timezone=NULL for active US leads. Runs between axe_scan
    # (04:00) and website_audit (05:30); 50-min cap (KJLE_SCHEDULER_FIX,
    # 2026-11-19 — was 10 min) so it finishes well clear of 05:30.
    # Idempotent: becomes a no-op once all rows are filled.
    scheduler.add_job(
        job_tz_backfill_nightly,
        trigger=CronTrigger(hour=5, minute=0),
        id="tz_backfill_nightly",
        name="Nightly Timezone Backfill",
        replace_existing=True,
        misfire_grace_time=1800,
        max_instances=1,
        coalesce=True,
    )

    # Job 20b: tz_backfill_catchup — every 3 hours, offset from the 05:00
    # nightly slot (KJLE_SCHEDULER_FIX, 2026-11-19). Same function/cap as the
    # nightly run — hours chosen (1,4,7,...) so neither this nor the nightly
    # run ever starts while the other's 50-min window could still be active.
    # No-ops (one cheap count query, no chunk work) once remaining=0.
    scheduler.add_job(
        job_tz_backfill_nightly,
        trigger=CronTrigger(hour="1,4,7,10,13,16,19,22", minute=0),
        id="tz_backfill_catchup",
        name="Timezone Backfill Catch-up (every 3h)",
        replace_existing=True,
        misfire_grace_time=1800,
        max_instances=1,
        coalesce=True,
    )

    # Job 21: refresh_leads_email_stats — every 25 minutes
    # Writes leads email-clean throughput/backlog into stats_cache so the
    # job_heartbeat.py probe_leads_nightly_clean can read cached metrics
    # instead of running a full-table COUNT (was up to 200s).
    # 25-min interval fits between the 30-min email_clean_poll_batches runs.
    scheduler.add_job(
        job_refresh_leads_email_stats,
        trigger=IntervalTrigger(minutes=25),
        id="refresh_leads_email_stats",
        name="Refresh Leads Email Stats Cache (25min)",
        replace_existing=True,
        misfire_grace_time=300,
        max_instances=1,
        coalesce=True,
    )

    logger.info(f"⏰ APScheduler configured: {len(scheduler.get_jobs())} jobs registered")
    return scheduler


# ─────────────────────────────────────────────────────────────────────────────
# GET /scheduler/status
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/scheduler/status")
async def get_scheduler_status():
    """
    Returns all 5 job definitions with last_ran, next_run, and last_status
    pulled from the scheduler_log table.
    """
    db = get_db()

    jobs_out = []
    for job_name, definition in JOB_DEFINITIONS.items():
        recent = (
            db.table(SCHEDULER_LOG_TABLE)
            .select("ran_at, status, duration_seconds, notes")
            .eq("job_name", job_name)
            .order("ran_at", desc=True)
            .limit(1)
            .execute()
            .data or []
        )
        last = recent[0] if recent else {}

        jobs_out.append({
            "job_name":              job_name,
            "description":           definition["description"],
            "schedule":              definition["schedule"],
            "last_ran":              last.get("ran_at"),
            "last_status":           last.get("status"),
            "last_duration_seconds": last.get("duration_seconds"),
            "last_notes":            last.get("notes"),
        })

    return {
        "status": "success",
        "jobs":   jobs_out,
    }


# ─────────────────────────────────────────────────────────────────────────────
# GET /scheduler/build-marker  — deploy verification endpoint
# Returns 404 on old code, 200 + marker on new code. Poll this to confirm deploy.
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/scheduler/build-marker")
async def get_build_marker():
    return {"marker": "v=slice21", "commit": "1c5fce8"}


# ─────────────────────────────────────────────────────────────────────────────
# POST /scheduler/run/{job_name}
# ─────────────────────────────────────────────────────────────────────────────

@router.post("/scheduler/run/{job_name}")
async def run_job_manually(job_name: str, background: bool = False):
    """
    Manually trigger a scheduled job by name.

    Default: runs synchronously and returns the job result.
    Pass ?background=true to fire-and-forget — useful for jobs that may
    exceed the Render ingress timeout (e.g. classify_segments on the full
    549K row table). Poll /scheduler/status afterward to see completion.

    Valid names: classify_segments, enrich_stage1, cost_digest,
    stale_cleanup, email_clean_nightly, enrich_stage3_nightly,
    enrich_stage4_nightly.
    """
    if job_name not in JOB_FUNCTIONS:
        raise HTTPException(
            status_code=404,
            detail=(
                f"Job '{job_name}' not found. "
                f"Valid jobs: {sorted(JOB_FUNCTIONS.keys())}"
            ),
        )

    logger.info(f"Manual trigger: {job_name} (background={background})")

    if background:
        async def _runner():
            try:
                await JOB_FUNCTIONS[job_name]()
            except Exception as e:
                logger.exception(f"Background job {job_name} crashed: {e}")
        asyncio.create_task(_runner())
        return {
            "status":       "accepted",
            "triggered_by": "manual",
            "mode":         "background",
            "message":      f"Job '{job_name}' started in background. Poll /scheduler/status for completion.",
        }

    result = await JOB_FUNCTIONS[job_name]()
    return {
        "status":       "success",
        "triggered_by": "manual",
        "result":       result,
    }


# ─────────────────────────────────────────────────────────────────────────────
# GET /scheduler/log
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/scheduler/log")
async def get_scheduler_log(
    job_name: Optional[str] = Query(None, description="Filter by job name"),
    limit: int = Query(20, ge=1, le=200),
):
    """
    Returns recent scheduler_log entries sorted by ran_at desc.
    """
    db = get_db()

    query = (
        db.table(SCHEDULER_LOG_TABLE)
        .select("*")
        .order("ran_at", desc=True)
        .limit(limit)
    )

    if job_name:
        if job_name not in JOB_FUNCTIONS:
            raise HTTPException(
                status_code=422,
                detail=f"Unknown job_name '{job_name}'. Valid: {sorted(JOB_FUNCTIONS.keys())}",
            )
        query = query.eq("job_name", job_name)

    rows = query.execute().data or []

    return {
        "status": "success",
        "filters": {"job_name": job_name, "limit": limit},
        "count":  len(rows),
        "log":    rows,
    }
