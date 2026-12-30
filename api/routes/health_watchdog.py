"""
KJLE — Pipeline Watchdog
File: api/routes/health_watchdog.py

GET  /kjle/v1/health/overview      — public, no auth (CORS handled by app-level middleware)
POST /kjle/v1/health/run-watchdog  — x-api-key protected
"""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import HTMLResponse

from ..database import get_db
from ..lib.email_sender import send_email

logger = logging.getLogger(__name__)

router = APIRouter()

SCHEDULER_LOG_TABLE = "scheduler_log"
ALERT_RECIPIENT     = "jharricts@gmail.com"
API_SECRET_KEY      = os.environ.get("API_SECRET_KEY", "kjle-prod-2026-secret")


def verify_api_key(x_api_key: str = Header(...)):
    if x_api_key != API_SECRET_KEY:
        raise HTTPException(status_code=401, detail="Invalid API key")


# ─────────────────────────────────────────────────────────────────────────────
# Expected Jobs Registry
# campaign_sync_hourly and enrich_stage1 intentionally excluded (disabled).
# ─────────────────────────────────────────────────────────────────────────────

EXPECTED_JOBS = {
    "classify_segments":         {"label": "Classify Segments",           "max_age_hours": 7,   "allow_skipped": False},
    "email_clean_nightly":       {"label": "Email Clean (Nightly)",       "max_age_hours": 26,  "allow_skipped": False},
    "email_clean_poll_batches":  {"label": "Email Clean (Poll Batches)",  "max_age_hours": 2,   "allow_skipped": False},
    "stale_cleanup":             {"label": "Stale Cleanup",               "max_age_hours": 26,  "allow_skipped": False},
    "cost_digest":               {"label": "Cost Digest",                 "max_age_hours": 26,  "allow_skipped": False},
    "daily_cost_report":         {"label": "Daily Cost Report",           "max_age_hours": 26,  "allow_skipped": False},
    "website_audit_nightly":     {"label": "Website Audit (Nightly)",     "max_age_hours": 26,  "allow_skipped": False},
    "pagespeed_nightly":         {"label": "PageSpeed (Nightly)",         "max_age_hours": 26,  "allow_skipped": False},
    "axe_scan_nightly":          {"label": "Axe Scan (Nightly)",          "max_age_hours": 26,  "allow_skipped": False},
    "provider_classify_nightly": {"label": "Provider Classify (Nightly)", "max_age_hours": 26,  "allow_skipped": False},
    "rdap_domain_check":         {"label": "RDAP Domain Check",           "max_age_hours": 26,  "allow_skipped": False},
    "fed_dnc_refresh_monthly":   {"label": "FED DNC Refresh (Monthly)",   "max_age_hours": 744, "allow_skipped": True},
    "nanpa_refresh_monthly":     {"label": "NANPA Refresh (Monthly)",     "max_age_hours": 744, "allow_skipped": True},
    "tcpa_refresh_weekly":       {"label": "TCPA Refresh (Weekly)",       "max_age_hours": 192, "allow_skipped": True},
}


# ─────────────────────────────────────────────────────────────────────────────
# Internal helpers
# ─────────────────────────────────────────────────────────────────────────────

def _parse_ts(val) -> Optional[datetime]:
    if not val:
        return None
    if isinstance(val, datetime):
        return val if val.tzinfo else val.replace(tzinfo=timezone.utc)
    try:
        return datetime.fromisoformat(str(val).replace("Z", "+00:00"))
    except Exception:
        return None


def _hours_ago(dt: Optional[datetime]) -> Optional[float]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds() / 3600


# ─────────────────────────────────────────────────────────────────────────────
# Health computation
# ─────────────────────────────────────────────────────────────────────────────

def compute_health() -> dict:
    db    = get_db()
    items = []

    # Per-job checks — reads from the same scheduler_log source as /scheduler/status
    for job_name, cfg in EXPECTED_JOBS.items():
        label      = cfg["label"]
        max_age_h  = cfg["max_age_hours"]
        allow_skip = cfg["allow_skipped"]

        try:
            rows = (
                db.table(SCHEDULER_LOG_TABLE)
                .select("ran_at, status, duration_seconds, notes")
                .eq("job_name", job_name)
                .order("ran_at", desc=True)
                .limit(1)
                .execute()
                .data or []
            )
        except Exception as e:
            logger.warning(f"[watchdog] scheduler_log query failed for {job_name}: {e}")
            rows = []

        last        = rows[0] if rows else {}
        last_ran    = last.get("ran_at")
        last_status = last.get("status")
        last_dt     = _parse_ts(last_ran)
        age_h       = _hours_ago(last_dt)

        if not last:
            color, detail = "red", "no run found"
        elif last_status == "failed":
            color, detail = "red", "last_status=failed"
        elif age_h is not None and age_h > max_age_h:
            color  = "red"
            detail = f"stale: {age_h:.1f}h ago (max {max_age_h}h)"
        elif last_status == "partial":
            color, detail = "yellow", "last_status=partial"
        elif last_status == "skipped" and not allow_skip:
            color, detail = "yellow", "skipped (allow_skipped=false)"
        else:
            color  = "green"
            detail = f"ok ({age_h:.1f}h ago)" if age_h is not None else "ok"

        items.append({
            "name":        job_name,
            "label":       label,
            "color":       color,
            "last_ran":    last_ran,
            "last_status": last_status,
            "detail":      detail,
        })

    # Stage health via pipeline_stage_health() RPC — one retry on failure or null/empty
    stage: dict = {}
    stages_unavailable = False
    for _attempt in range(2):
        try:
            raw = db.rpc("pipeline_stage_health", {}).execute().data
            if isinstance(raw, list) and raw:
                stage = raw[0] or {}
            elif isinstance(raw, dict) and raw:
                stage = raw
            else:
                raise ValueError("null/empty response from pipeline_stage_health")
            break  # success
        except Exception as e:
            logger.warning(f"[watchdog] pipeline_stage_health attempt {_attempt + 1} failed: {e}")
            if _attempt == 0:
                time.sleep(3)
    else:
        # both attempts failed or returned null/empty — stages unreadable
        stages_unavailable = True

    ec_at              = _parse_ts(stage.get("last_email_clean_at"))
    enr_at             = _parse_ts(stage.get("last_enriched_at"))
    cls_at             = _parse_ts(stage.get("last_classified_at"))
    backlog            = int(stage.get("backlog_unenriched")  or 0)
    backlog_enrichable = int(stage.get("backlog_enrichable")  or 0)
    stuck_batches      = int(stage.get("stuck_batches")       or 0)
    uc                 = int(stage.get("backlog_uncleaned")   or 0)
    pending            = int(stage.get("pending_batch")       or 0)
    s_ready            = int(stage.get("send_ready")          or 0)

    ec_h  = _hours_ago(ec_at)
    enr_h = _hours_ago(enr_at)
    cls_h = _hours_ago(cls_at)

    if stages_unavailable:
        # RPC failed — report unknown so a transient read error never causes a false red.
        # "unknown" items are excluded from red_count and never flip overall to red.
        items.extend([
            {
                "name":        "stage_email_clean",
                "label":       "Stage: Email Clean",
                "color":       "unknown",
                "last_ran":    None,
                "last_status": None,
                "detail":      "stage data unavailable (RPC failed after retry)",
            },
            {
                "name":        "stage_enrichment",
                "label":       "Stage: Enrichment",
                "color":       "unknown",
                "last_ran":    None,
                "last_status": None,
                "detail":      "stage data unavailable (RPC failed after retry)",
            },
            {
                "name":        "stage_classify",
                "label":       "Stage: Classify",
                "color":       "unknown",
                "last_ran":    None,
                "last_status": None,
                "detail":      "stage data unavailable (RPC failed after retry)",
            },
        ])
    else:
        # email_clean stage: RED only if stuck_batches > 0 (completed batches not ingested >2h).
        # last_email_clean_at is kept as informational context only — "caught up" pipelines
        # can go 26h+ between clean runs without any real issue.
        if stuck_batches > 0:
            ec_color  = "red"
            ec_detail = f"stuck_batches={stuck_batches} (completed TrueList batches not ingested >2h)"
        else:
            ec_last = f"{ec_h:.1f}h ago" if ec_h is not None else "never"
            ec_color, ec_detail = "green", f"ok (stuck_batches=0, last_email_clean_at={ec_last})"

        # enrichment stage: RED only if backlog_enrichable > 0 AND last_enriched_at older than 6h.
        # backlog_enrichable = unenriched leads that HAVE a website; daemon-idle when 0.
        if backlog_enrichable > 0 and (enr_at is None or (enr_h is not None and enr_h > 6)):
            enr_color  = "red"
            enr_detail = (
                f"daemon stalled: backlog_enrichable={backlog_enrichable}, last_enriched {enr_h:.1f}h ago"
                if enr_h is not None
                else f"daemon stalled: backlog_enrichable={backlog_enrichable}, no enrichment run"
            )
        else:
            enr_color, enr_detail = "green", f"ok (backlog_enrichable={backlog_enrichable})"

        # classify stage: last_classified_at (segment_updated_at) is never populated by the
        # RPC, so a null value means data is unavailable — not that classify is broken.
        # When null, derive health from the classify_segments job result already in items.
        if cls_at is None:
            cls_job = next((i for i in items if i["name"] == "classify_segments"), None)
            if cls_job and cls_job["color"] == "green":
                cls_color  = "green"
                cls_detail = "ok (segment_data unavailable; classify_segments job green)"
            elif cls_job and cls_job["color"] == "yellow":
                cls_color  = "yellow"
                cls_detail = "segment_data unavailable; classify_segments job yellow"
            else:
                cls_color  = "red"
                cls_detail = "last_classified_at null and classify_segments job not green"
        elif cls_h is not None and cls_h > 12:
            cls_color  = "red"
            cls_detail = f"last_classified_at {cls_h:.1f}h ago (max 12h)"
        else:
            cls_color, cls_detail = "green", f"ok ({cls_h:.1f}h ago)"

        items.extend([
            {
                "name":        "stage_email_clean",
                "label":       "Stage: Email Clean",
                "color":       ec_color,
                "last_ran":    stage.get("last_email_clean_at"),
                "last_status": None,
                "detail":      ec_detail,
            },
            {
                "name":        "stage_enrichment",
                "label":       "Stage: Enrichment",
                "color":       enr_color,
                "last_ran":    stage.get("last_enriched_at"),
                "last_status": None,
                "detail":      enr_detail,
            },
            {
                "name":        "stage_classify",
                "label":       "Stage: Classify",
                "color":       cls_color,
                "last_ran":    stage.get("last_classified_at"),
                "last_status": None,
                "detail":      cls_detail,
            },
        ])

    # Per-BATCH pipeline integrity (scripts/pipeline_integrity.py -> pipeline_integrity_runs).
    # Catches a whole-pipeline stall for a source_file even when every job is individually alive.
    integrity_stalled: list = []
    try:
        run = (
            db.table("pipeline_integrity_runs")
            .select("ran_at, batches, stalled_count")
            .order("ran_at", desc=True)
            .limit(1)
            .execute()
            .data or []
        )
        if not run:
            ic, idet, iran = "red", "pipeline integrity check has never run", None
        else:
            iran  = run[0].get("ran_at")
            age_h = _hours_ago(_parse_ts(iran))
            n_st  = int(run[0].get("stalled_count") or 0)
            if age_h is not None and age_h > 30:
                ic, idet = "red", f"integrity check stale: last run {age_h:.1f}h ago (max 30h)"
            elif n_st > 0:
                ic, idet = "red", f"{n_st} batch(es) STALLED of {run[0].get('batches')} (see KJLE PIPELINE INTEGRITY ALERT)"
            else:
                ic, idet = "green", f"ok (0 stalled of {run[0].get('batches')} batches, {age_h:.1f}h ago)"
        if run and int(run[0].get("stalled_count") or 0) > 0:
            integrity_stalled = (
                db.table("pipeline_batch_progress")
                .select("source_file, stuck_stage, stuck_rows, stuck_age_h")
                .eq("stalled", True)
                .order("stuck_rows", desc=True)
                .limit(15)
                .execute()
                .data or []
            )
    except Exception as e:
        logger.warning(f"[watchdog] pipeline integrity read failed: {e}")
        ic, idet, iran = "unknown", "integrity data unavailable", None
    items.append({
        "name": "pipeline_integrity", "label": "Pipeline Integrity (per-batch)",
        "color": ic, "last_ran": iran, "last_status": None, "detail": idet,
    })

    # "unknown" items are intentionally excluded from both counts — they must not
    # contribute to red or flip overall. overall is derived from jobs only when
    # stages_unavailable, because all stage items will be "unknown" in that case.
    red_count    = sum(1 for i in items if i["color"] == "red")
    yellow_count = sum(1 for i in items if i["color"] == "yellow")
    overall      = "red" if red_count else ("yellow" if yellow_count else "green")

    return {
        "overall":          overall,
        "red_count":        red_count,
        "yellow_count":     yellow_count,
        "stages_available": not stages_unavailable,
        "items":            items,
        "integrity_stalled": integrity_stalled,
        "stage_numbers": {
            "backlog_unenriched": backlog,
            "backlog_uncleaned":  uc,
            "pending_batch":      pending,
            "send_ready":         s_ready,
        },
    }


# ─────────────────────────────────────────────────────────────────────────────
# GET /kjle/v1/health/overview — public, no auth
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/health/panel", response_class=HTMLResponse)
async def health_panel():
    """System Health UI panel. Public, no auth."""
    html_path = Path(__file__).parent.parent / "static" / "health_panel.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"), media_type="text/html")


@router.get("/health/overview")
async def health_overview():
    """Live pipeline status panel feed. Public. No secrets in payload."""
    return compute_health()



def check_ingestion_email_yield(db) -> dict:
    """Ingestion email-capture watchdog (pure DB count, no external calls).

    Over the last 24h: created = leads by created_at, with_email = those with a
    non-empty email. RED if created >= 2000 AND rate < 20%, else healthy. Upserts
    job_health row job_key='ingestion_email_yield'. Guards against the class of bug
    where a CSV mapping silently blanks every ingested email.
    """
    from datetime import timedelta

    job_key = "ingestion_email_yield"
    now = datetime.now(timezone.utc)
    since = (now - timedelta(hours=24)).isoformat()
    out = {"job_key": job_key, "status": "unknown", "created": None,
           "with_email": None, "rate": None, "detail": "", "transitioned_red": False}
    try:
        try:
            from ..database import get_db_batch
            cdb = get_db_batch()
        except Exception:
            cdb = db
        created = cdb.table("leads").select("id", count="exact").gte(
            "created_at", since).limit(1).execute().count or 0
        with_email = cdb.table("leads").select("id", count="exact").gte(
            "created_at", since).not_.is_("email", "null").neq(
            "email", "").limit(1).execute().count or 0
        rate = (with_email / created) if created else 0.0
        status = "red" if (created >= 2000 and rate < 0.20) else "healthy"
        detail = f"created={created} with_email={with_email} rate={rate * 100:.1f}%"
        out.update(status=status, created=created, with_email=with_email,
                   rate=rate, detail=detail)
    except Exception as e:
        logger.error(f"[watchdog] ingestion_email_yield count failed: {e}")
        out.update(status="unknown", detail=f"check_error: {str(e)[:200]}")
        return out

    try:
        prior = (db.table("job_health").select("status").eq("job_key", job_key)
                 .limit(1).execute().data or [])
        prior_status = prior[0].get("status") if prior else None
        out["transitioned_red"] = out["status"] == "red" and prior_status != "red"
        ts = now.isoformat()
        db.table("job_health").upsert({
            "job_key":         job_key,
            "display_name":    "Ingestion \u2014 Email Capture Rate",
            "category":        "ingestion",
            "enabled":         True,
            "status":          out["status"],
            "detail":          out["detail"],
            "last_checked_at": ts,
            "updated_at":      ts,
        }, on_conflict="job_key").execute()
    except Exception as e:
        logger.error(f"[watchdog] ingestion_email_yield job_health upsert failed: {e}")
        out["detail"] += f" (job_health write failed: {str(e)[:120]})"
    return out


def check_scan_fields_yield(db) -> dict:
    """Enrich-daemon field-scan yield (pure DB counts, no external calls).

    Last 24h: scanned = leads with scan_fields_at in window; found = whatsapp / messenger
    present on those leads, and emails harvested (email_harvested_at in window).
    RED if scanned > 0 but found ~ 0 (<0.5% of scanned, min 20 scanned so a tiny sample
    cannot flip it); YELLOW if nothing was scanned in 24h (scanner idle/not running);
    else healthy. Upserts job_health row job_key='scan_fields_yield'.
    """
    from datetime import timedelta

    job_key = "scan_fields_yield"
    now = datetime.now(timezone.utc)
    since = (now - timedelta(hours=24)).isoformat()
    out = {"job_key": job_key, "status": "unknown", "scanned": None, "whatsapp": None,
           "messenger": None, "emails": None, "detail": ""}
    try:
        try:
            from ..database import get_db_batch
            cdb = get_db_batch()
        except Exception:
            cdb = db

        def _cnt(q):
            return q.limit(1).execute().count or 0
        base = lambda: cdb.table("leads").select("id", count="exact").gte("scan_fields_at", since)
        scanned = _cnt(base())
        wa = _cnt(base().not_.is_("whatsapp", "null"))
        msg = _cnt(base().not_.is_("messenger", "null"))
        emails = _cnt(cdb.table("leads").select("id", count="exact").gte("email_harvested_at", since))
        found = wa + msg + emails
        if scanned == 0:
            status = "yellow"
        elif scanned >= 20 and (found / scanned) < 0.005:
            status = "red"
        else:
            status = "healthy"
        out.update(status=status, scanned=scanned, whatsapp=wa, messenger=msg, emails=emails,
                   detail=f"scanned={scanned} whatsapp={wa} messenger={msg} emails={emails}")
    except Exception as e:
        logger.error(f"[watchdog] scan_fields_yield count failed: {e}")
        out.update(status="unknown", detail=f"check_error: {str(e)[:200]}")
        return out

    try:
        ts = now.isoformat()
        db.table("job_health").upsert({
            "job_key":         job_key,
            "display_name":    "Enrich Daemon \u2014 Field Scan Yield (24h)",
            "category":        "enrichment",
            "enabled":         True,
            "status":          out["status"],
            "detail":          out["detail"],
            "last_checked_at": ts,
            "updated_at":      ts,
        }, on_conflict="job_key").execute()
    except Exception as e:
        logger.error(f"[watchdog] scan_fields_yield job_health upsert failed: {e}")
        out["detail"] += f" (job_health write failed: {str(e)[:120]})"
    return out


def _email_yield_digest_section(ey: dict) -> str:
    label = {"red": "RED", "healthy": "GREEN"}.get(ey.get("status"), "UNKNOWN")
    return f"\nIngestion Email Capture (24h): {label} - {ey.get('detail')}\n"


# ─────────────────────────────────────────────────────────────────────────────
# Email-recovery progress watchdog (job_health row 'email_recovery_health')
# ─────────────────────────────────────────────────────────────────────────────

RECOVERY_JOB_KEY          = "email_recovery_health"
RECOVERY_SNAPSHOT_KEY     = "email_recovery_snapshots"   # admin_settings JSON: [{ts, count}]
RECOVERY_ACTIVE_KEY       = "email_recovery_refeed_active"  # admin_settings: "false" ends check (b)
RECOVERY_THROUGHPUT_MIN   = 50     # cleaned in last 28h below this == ~0
RECOVERY_WINDOW_H         = 28
RECOVERY_BASELINE_MIN_H   = 20     # baseline snapshot must be at least this old
RECOVERY_CHECK_EVERY_H    = 6      # throttle when called from the hourly watchdog
RECOVERY_BACKLOG_KEY      = "email_recovery_backlog_history"  # admin_settings JSON: [{ts, backlog}] one per day
RECOVERY_GROWTH_DAYS      = 2      # RED after this many consecutive daily backlog increases
RECOVERY_BACKLOG_MIN_H    = 20     # min spacing between daily backlog samples


def _admin_get(db, key: str, default=None):
    try:
        r = db.table("admin_settings").select("value").eq("key", key).limit(1).execute()
        rows = r.data or []
        return rows[0].get("value") if rows else default
    except Exception as e:
        logger.warning(f"[watchdog] admin_settings read {key} failed: {e}")
        return default


def _admin_put(db, key: str, value: str) -> None:
    db.table("admin_settings").upsert(
        {"key": key, "value": value, "updated_at": datetime.now(timezone.utc).isoformat()},
        on_conflict="key").execute()


def backlog_growth_streak(samples: list) -> int:
    """Consecutive strict increases at the tail of a chronological list of daily
    backlog samples. [10, 20, 30] -> 2; [10, 20, 15] -> 0."""
    n = 0
    for i in range(len(samples) - 1, 0, -1):
        if samples[i] > samples[i - 1]:
            n += 1
        else:
            break
    return n


def evaluate_email_recovery(throughput: int, backlog: int, recovered: Optional[int],
                            refeed_active: bool, growth_streak: int = 0) -> tuple:
    """Pure decision logic. Returns (status, reasons).
    (a) stalled cleaning: throughput ~0 over 28h while an uncleaned backlog exists.
    (b) flatlined recovery: no emails backfilled vs the ~24h-old baseline while the
        re-feed is still in progress. recovered=None -> no baseline yet (never red on b)."""
    reasons = []
    if throughput < RECOVERY_THROUGHPUT_MIN and backlog > 0:
        reasons.append("cleaning stalled")
    if refeed_active and recovered is not None and recovered <= 0:
        reasons.append("recovery flatlined")
    if refeed_active and growth_streak >= RECOVERY_GROWTH_DAYS:
        reasons.append(f"backlog growing {growth_streak} consecutive daily checks")
    return ("red" if reasons else "healthy"), reasons


def check_email_recovery_health(db, force: bool = True, now: Optional[datetime] = None) -> dict:
    """Upserts job_health 'email_recovery_health'. Pure DB counts, no external calls.
    Throughput = leads with email_cleaned_at in the last 28h. Backlog = active leads with
    an email and email_cleaned_at IS NULL. Recovered = growth, since a ~24h-old baseline,
    in the number of leads (created before the baseline) that now carry an email."""
    from datetime import timedelta
    import json as _json

    now = now or datetime.now(timezone.utc)
    out = {"job_key": RECOVERY_JOB_KEY, "status": "unknown", "throughput": None,
           "backlog": None, "recovered_24h": None, "detail": "", "transitioned_red": False,
           "skipped": False}

    prior = {}
    try:
        pr = (db.table("job_health").select("status,detail,last_checked_at").eq("job_key", RECOVERY_JOB_KEY)
              .limit(1).execute().data or [])
        prior = pr[0] if pr else {}
    except Exception as e:
        logger.warning(f"[watchdog] email_recovery_health prior read failed: {e}")
    if not force:
        last = _parse_ts(prior.get("last_checked_at"))
        if last and (now - last) < timedelta(hours=RECOVERY_CHECK_EVERY_H):
            out.update(status=prior.get("status") or "unknown", skipped=True, detail="throttled")
            return out

    try:
        try:
            from ..database import get_db_batch
            cdb = get_db_batch()
        except Exception:
            cdb = db

        def _cnt(q):
            return q.limit(1).execute().count or 0

        since = (now - timedelta(hours=RECOVERY_WINDOW_H)).isoformat()
        throughput = _cnt(cdb.table("leads").select("id", count="exact").gte("email_cleaned_at", since))
        backlog = _cnt(cdb.table("leads").select("id", count="exact").eq("is_active", True)
                       .not_.is_("email", "null").neq("email", "").is_("email_cleaned_at", "null"))

        history = []
        try:
            history = _json.loads(_admin_get(db, RECOVERY_SNAPSHOT_KEY, "[]") or "[]")
        except Exception:
            history = []
        baseline = None
        for h in sorted(history, key=lambda x: x.get("ts", ""), reverse=True):
            t = _parse_ts(h.get("ts"))
            if t and (now - t) >= timedelta(hours=RECOVERY_BASELINE_MIN_H):
                baseline = (t, int(h.get("count") or 0))
                break
        recovered = None
        if baseline:
            cur = _cnt(cdb.table("leads").select("id", count="exact").lt("created_at", baseline[0].isoformat())
                       .not_.is_("email", "null").neq("email", ""))
            recovered = cur - baseline[1]
        stamps = [t for t in (_parse_ts(h.get("ts")) for h in history) if t]
        if not stamps or (now - max(stamps)) >= timedelta(hours=RECOVERY_BASELINE_MIN_H):
            cnt_now = _cnt(cdb.table("leads").select("id", count="exact").lt("created_at", now.isoformat())
                           .not_.is_("email", "null").neq("email", ""))
            history.append({"ts": now.isoformat(), "count": cnt_now})
            try:
                _admin_put(db, RECOVERY_SNAPSHOT_KEY, _json.dumps(history[-8:]))
            except Exception as e:
                logger.warning(f"[watchdog] recovery snapshot write failed: {e}")

        active = str(_admin_get(db, RECOVERY_ACTIVE_KEY, "true")).strip().lower() in ("true", "1", "yes")

        # Daily backlog samples -> consecutive-growth streak (backlog outpacing cleaning).
        bl_hist = []
        try:
            bl_hist = _json.loads(_admin_get(db, RECOVERY_BACKLOG_KEY, "[]") or "[]")
            if not isinstance(bl_hist, list):
                bl_hist = []
        except Exception:
            bl_hist = []
        bl_stamps = [t for t in (_parse_ts(h.get("ts")) for h in bl_hist) if t]
        if not bl_stamps or (now - max(bl_stamps)) >= timedelta(hours=RECOVERY_BACKLOG_MIN_H):
            bl_hist.append({"ts": now.isoformat(), "backlog": backlog})
            bl_hist = bl_hist[-8:]
            try:
                _admin_put(db, RECOVERY_BACKLOG_KEY, _json.dumps(bl_hist))
            except Exception as e:
                logger.warning(f"[watchdog] backlog history write failed: {e}")
        samples = [int(h.get("backlog") or 0) for h in sorted(bl_hist, key=lambda x: x.get("ts", ""))]
        growth = backlog_growth_streak(samples)

        status, reasons = evaluate_email_recovery(throughput, backlog, recovered, active, growth)
        rec_txt = "baseline-pending" if recovered is None else str(recovered)
        detail = (f"clean_throughput_last_{RECOVERY_WINDOW_H}h={throughput} uncleaned_backlog={backlog} "
                  f"emails_recovered_24h={rec_txt}")
        if reasons:
            detail += " | " + "; ".join(reasons)
        out.update(status=status, throughput=throughput, backlog=backlog,
                   recovered_24h=recovered, detail=detail)
    except Exception as e:
        logger.error(f"[watchdog] email_recovery_health count failed: {e}")
        out.update(status="unknown", detail=f"check_error: {str(e)[:200]}")
        return out

    out["transitioned_red"] = out["status"] == "red" and prior.get("status") != "red"
    # Growth reason newly appearing while already red for another reason must still alert.
    if (out["status"] == "red" and "backlog growing" in out["detail"]
            and "backlog growing" not in str(prior.get("detail") or "")):
        out["transitioned_red"] = True
    try:
        ts = now.isoformat()
        db.table("job_health").upsert({
            "job_key": RECOVERY_JOB_KEY, "display_name": "Email Recovery - Clean + Backfill Progress",
            "category": "ingestion", "enabled": True, "status": out["status"],
            "detail": out["detail"], "last_checked_at": ts, "updated_at": ts,
        }, on_conflict="job_key").execute()
    except Exception as e:
        logger.error(f"[watchdog] email_recovery_health job_health upsert failed: {e}")
        out["detail"] += f" (job_health write failed: {str(e)[:120]})"
    return out


def _recovery_digest_section(er: dict) -> str:
    label = {"red": "RED", "healthy": "GREEN"}.get(er.get("status"), "UNKNOWN")
    return f"\nEmail Recovery: {label} - {er.get('detail')}\n"


def _integrity_digest_section(stalled: list) -> str:
    if not stalled:
        return "\nPipeline Integrity (per batch): GREEN - no stalled batches\n"
    lines = "\n".join(
        f"  - {r['source_file']}: stuck at {r['stuck_stage']}, {r['stuck_rows']} rows, oldest {float(r['stuck_age_h'] or 0):.0f}h"
        for r in stalled
    )
    return f"\nPipeline Integrity (per batch): RED - STALLED batches (top {len(stalled)}):\n{lines}\n"


def _provider_niche_digest_section(db) -> str:
    """Compact provider x niche running total from provider_niche_summary (nightly refresh)."""
    try:
        rows = (
            db.table("provider_niche_summary")
            .select("vertical,total,contact_forms,google_workspace,office365,self_hosted,gmail_consumer,personal_other,unknown_other,refreshed_at")
            .order("total", desc=True)
            .execute()
            .data or []
        )
    except Exception as e:
        logger.warning(f"[watchdog] provider_niche_summary read failed: {e}")
        return "\nProvider x Niche: unavailable\n"
    if not rows:
        return "\nProvider x Niche: no data yet\n"
    keys = ("total", "contact_forms", "google_workspace", "office365", "self_hosted",
            "gmail_consumer", "personal_other", "unknown_other")
    tot = {k: sum(int(r.get(k) or 0) for r in rows) for k in keys}
    hdr = f"{'vertical':<26}{'total':>8}{'form':>8}{'gws':>8}{'o365':>8}{'self':>8}{'gmail':>8}{'pers':>7}{'unk':>8}"
    def fmt(name, r):
        return (f"{name[:25]:<26}{int(r['total']):>8}{int(r['contact_forms']):>8}{int(r['google_workspace']):>8}"
                f"{int(r['office365']):>8}{int(r['self_hosted']):>8}{int(r['gmail_consumer']):>8}"
                f"{int(r['personal_other']):>7}{int(r['unknown_other']):>8}")
    body = "\n".join(fmt(r["vertical"], r) for r in rows)
    return (f"\nProvider x Niche (active leads, refreshed {str(rows[0].get('refreshed_at'))[:16]} UTC):\n"
            f"{hdr}\n{body}\n{fmt('ALL', tot)}\n")

# ─────────────────────────────────────────────────────────────────────────────
# Core watchdog logic — called by the POST endpoint and the scheduler jobs
# ─────────────────────────────────────────────────────────────────────────────

async def run_watchdog(digest: bool = False) -> dict:
    """Compute health, insert snapshot, send alerts. Returns the full result dict."""
    db = get_db()

    email_yield  = check_ingestion_email_yield(db)
    recovery     = check_email_recovery_health(db, force=digest)
    scan_yield   = check_scan_fields_yield(db)
    result       = compute_health()
    overall      = result["overall"]
    red_count    = result["red_count"]
    yellow_count = result["yellow_count"]
    items        = result["items"]

    # Read most-recent prior snapshot for alert-transition detection
    try:
        prior_rows = (
            db.table("pipeline_health_snapshots")
            .select("red_count")
            .order("captured_at", desc=True)
            .limit(1)
            .execute()
            .data or []
        )
    except Exception as e:
        logger.warning(f"[watchdog] prior snapshot query failed: {e}")
        prior_rows = []

    prior_red = int((prior_rows[0].get("red_count") or 0)) if prior_rows else 0

    # Insert new snapshot row; capture id so we can flip alerted=True if emails go out
    snapshot_id: Optional[str] = None
    try:
        ins = db.table("pipeline_health_snapshots").insert({
            "overall":      overall,
            "red_count":    red_count,
            "yellow_count": yellow_count,
            "details":      result,
            "alerted":      False,
        }).execute()
        snapshot_id = ((ins.data or [{}])[0] or {}).get("id")
    except Exception as e:
        logger.error(f"[watchdog] snapshot insert failed: {e}")

    emails_sent = []

    # ALERT: first-red transition only (prior_red == 0 and now red)
    if overall == "red" and prior_red == 0:
        red_items = [i for i in items if i["color"] == "red"]
        lines = "\n".join(
            f"  - {i['label']}: last_ran={i['last_ran'] or 'never'}, "
            f"last_status={i['last_status'] or 'n/a'} ({i['detail']})"
            for i in red_items
        )
        body = (
            f"KJLE Pipeline ALERT — {red_count} issue(s) detected\n\n"
            f"RED items:\n{lines}\n\n"
            "Check /kjle/v1/health/overview for full details."
        )
        res = await send_email(
            to=ALERT_RECIPIENT,
            subject=f"\U0001f534 KJLE ALERT: {red_count} issue(s) detected",
            body_text=body,
        )
        emails_sent.append({"type": "alert", "ok": res.get("ok"), "id": res.get("id")})

    # ALERT: ingestion email-yield flipped to red (separate from pipeline overall)
    if email_yield.get("transitioned_red"):
        res = await send_email(
            to=ALERT_RECIPIENT,
            subject="\U0001f534 KJLE ALERT: ingestion email capture collapsed",
            body_text=(
                "KJLE ingestion email-yield is RED: "
                f"{email_yield['detail']} (last 24h).\n"
                "Leads are loading without emails - check CSV field mapping / feeder."
            ),
        )
        emails_sent.append({"type": "email_yield_alert", "ok": res.get("ok"), "id": res.get("id")})

    # ALERT: email recovery stalled / flatlined (email only, NOT SMS)
    if recovery.get("transitioned_red"):
        res = await send_email(
            to=ALERT_RECIPIENT,
            subject="\U0001f534 KJLE ALERT: email recovery stalled or backlog growing",
            body_text=(
                "KJLE email recovery is RED: "
                f"{recovery['detail']}.\n"
                "Either nightly TrueList cleaning stopped with a backlog remaining, or the "
                "Dec re-feed is no longer backfilling emails, or the uncleaned backlog has grown "
                "for 2+ consecutive daily checks (recovery outpacing cleaning). Check scheduler status "
                "(email_clean_nightly / poll_batches) and the feeder."
            ),
        )
        emails_sent.append({"type": "email_recovery_alert", "ok": res.get("ok"), "id": res.get("id")})

    # DIGEST: always send when digest=True
    if digest:
        stage_n = result["stage_numbers"]
        lines = "\n".join(
            f"  [{i['color'].upper():6}] {i['label']}: "
            f"last_ran={i['last_ran'] or 'never'} — {i['detail']}"
            for i in items
        )
        body = (
            f"KJLE Daily Health Digest — overall: {overall.upper()}\n\n"
            f"Jobs + Stages:\n{lines}\n\n"
            f"Pipeline numbers:\n"
            f"  backlog_unenriched : {stage_n['backlog_unenriched']}\n"
            f"  backlog_uncleaned  : {stage_n['backlog_uncleaned']}\n"
            f"  pending_batch      : {stage_n['pending_batch']}\n"
            f"  send_ready         : {stage_n['send_ready']}\n"
            + _integrity_digest_section(result.get("integrity_stalled") or [])
            + _email_yield_digest_section(email_yield)
            + _recovery_digest_section(recovery)
            + _provider_niche_digest_section(db)
        )
        res = await send_email(
            to=ALERT_RECIPIENT,
            subject=f"KJLE Daily Health — {overall}",
            body_text=body,
        )
        emails_sent.append({"type": "digest", "ok": res.get("ok"), "id": res.get("id")})

    # Mark snapshot alerted=True if any email was sent
    alerted = bool(emails_sent)
    if alerted and snapshot_id:
        try:
            db.table("pipeline_health_snapshots").update({"alerted": True}).eq(
                "id", snapshot_id
            ).execute()
        except Exception as e:
            logger.warning(f"[watchdog] snapshot alerted update failed: {e}")

    return {
        "result":      result,
        "email_yield": email_yield,
        "email_recovery": recovery,
        "scan_fields_yield": scan_yield,
        "emails_sent": emails_sent,
        "alerted":     alerted,
    }


# ─────────────────────────────────────────────────────────────────────────────
# POST /kjle/v1/health/run-watchdog — x-api-key protected
# ─────────────────────────────────────────────────────────────────────────────

@router.post("/health/run-watchdog")
async def run_watchdog_endpoint(
    digest: bool = Query(False, description="If true, always send a full digest email"),
    _auth: str = Depends(verify_api_key),
):
    return await run_watchdog(digest=digest)
