#!/usr/bin/env python3
"""
job_heartbeat.py — KJLE outcome-based job health monitor.

Runs every 15 min via kjle-heartbeat.timer (single-instance via flock).
For each enabled row in job_health:
  - Probes live Supabase metrics (throughput, backlog, last_output_at)
  - Updates status, throughput_window, backlog, last_output_at,
    last_checked_at, detail, updated_at
  - On STALLED/DEGRADED: SMS Jim via Brain /notify, brain_log,
    restart the systemd unit at most once per hour

Alert and restart are both rate-limited to 1/hour/job via
last_alert_at and last_auto_action columns.
"""

import json
import logging
import os
import subprocess
import sys
from datetime import datetime, timezone

import httpx
import psycopg2
import psycopg2.extras
from dotenv import load_dotenv

load_dotenv("/opt/kjle/.env")

DATABASE_URL = os.environ["DATABASE_URL"]
BRAIN_URL    = "https://jim-brain-production.up.railway.app"
BRAIN_KEY    = "jim-brain-kje-2026-kingjames"

LOG_FILE = "/tmp/kjle-heartbeat.log"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger(__name__)


# ── DB connection ─────────────────────────────────────────────────────────────

def get_conn():
    conn = psycopg2.connect(DATABASE_URL, connect_timeout=15)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("SET statement_timeout = 0")
    return conn


# ── Time helpers ──────────────────────────────────────────────────────────────

def now_utc():
    return datetime.now(timezone.utc)


def seconds_since(ts):
    """Seconds elapsed since ts (datetime or ISO string). None if ts is None."""
    if ts is None:
        return None
    if isinstance(ts, str):
        ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (now_utc() - ts).total_seconds()


def _iso(dt):
    if dt is None:
        return None
    if isinstance(dt, datetime):
        return dt.isoformat()
    return dt


# ── Brain comms ───────────────────────────────────────────────────────────────

def brain_notify(message: str, severity: str = "warn"):
    try:
        r = httpx.post(
            f"{BRAIN_URL}/notify",
            headers={"x-brain-key": BRAIN_KEY, "Content-Type": "application/json"},
            json={"severity": severity, "message": message[:500], "channel": "sms"},
            timeout=12.0,
        )
        if r.status_code not in (200, 207):
            log.warning(f"brain_notify HTTP {r.status_code}: {r.text[:200]}")
    except Exception as e:
        log.warning(f"brain_notify failed: {e}")


def brain_log_entry(message: str, tags: list | None = None):
    try:
        r = httpx.post(
            f"{BRAIN_URL}/log",
            headers={"x-brain-key": BRAIN_KEY, "Content-Type": "application/json"},
            json={"content": message, "tags": tags or ["heartbeat"]},
            timeout=12.0,
        )
        if r.status_code >= 400:
            log.warning(f"brain_log HTTP {r.status_code}: {r.text[:200]}")
    except Exception as e:
        log.warning(f"brain_log failed: {e}")


# ── Per-job probes ────────────────────────────────────────────────────────────

def probe_contacts_cleaner(conn, row: dict) -> dict:
    window_min = int(row.get("window_minutes") or 60)
    stall_min  = int(row.get("stall_minutes")  or 120)
    with conn.cursor() as cur:
        cur.execute("""
            SELECT
              COUNT(*) FILTER (WHERE email_cleaned_at > now() - (%s * interval '1 minute'))
                AS throughput,
              COUNT(*) FILTER (WHERE email_status = 'unvalidated'
                                 AND (email_trust IS NULL OR email_trust <> 'catch_all'))
                AS backlog,
              MAX(email_cleaned_at) AS last_output_at
            FROM contacts
        """, (window_min,))
        throughput, backlog, last_output_at = cur.fetchone()
    throughput = int(throughput or 0)
    backlog    = int(backlog    or 0)

    secs_idle = seconds_since(last_output_at)
    stalled = throughput == 0 and backlog > 0 and (
        secs_idle is None or secs_idle > stall_min * 60
    )
    status = "stalled" if stalled else ("healthy" if backlog == 0 else "ok")
    return {
        "status":            status,
        "throughput_window": throughput,
        "backlog":           backlog,
        "last_output_at":    _iso(last_output_at),
        "detail":            f"throughput={throughput} last {window_min}m, backlog={backlog}",
    }


def probe_contacts_classify(conn, row: dict) -> dict:
    stall_min        = int(row.get("stall_minutes") or 120)
    prev_backlog     = int(row.get("backlog") or 0)
    prev_last_output = row.get("last_output_at")
    # Detect first-ever run: last_checked_at is NULL means no prior snapshot exists.
    # Without a prior reading throughput_window is meaningless — never flag stalled.
    has_prior_reading = row.get("last_checked_at") is not None

    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM contacts WHERE email_trust IS NULL")
        backlog = int(cur.fetchone()[0] or 0)

    throughput_window = max(0, prev_backlog - backlog)

    if throughput_window > 0:
        last_output_at_iso = now_utc().isoformat()
    else:
        last_output_at_iso = _iso(prev_last_output)

    if not has_prior_reading:
        # First run — can't compute meaningful delta; never trigger stalled/restart.
        status = "healthy" if backlog == 0 else "ok"
    else:
        secs_idle = seconds_since(last_output_at_iso)
        stalled = backlog > 0 and throughput_window == 0 and (
            secs_idle is None or secs_idle > stall_min * 60
        )
        status = "stalled" if stalled else ("healthy" if backlog == 0 else "ok")

    return {
        "status":            status,
        "throughput_window": throughput_window,
        "backlog":           backlog,
        "last_output_at":    last_output_at_iso,
        "detail":            f"backlog={backlog}, delta_vs_prev={throughput_window}",
    }


def probe_leads_nightly_clean(conn, row: dict) -> dict:
    window_min   = int(row.get("window_minutes") or 1440)
    min_expected = int(row.get("min_expected")   or 1000)

    # Fast path: read from stats_cache (written by job_refresh_leads_email_stats
    # every 25 min). Avoids full-table COUNT on 1.26M leads (was up to 200s).
    # Cache row is fresh if refreshed_at < 45 min ago; fall back to live if stale.
    throughput = None
    backlog = None
    last_output_at = None
    used_cache = False

    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT data, refreshed_at FROM stats_cache WHERE key = 'leads_email_clean_stats' LIMIT 1"
            )
            cache_row = cur.fetchone()
        if cache_row:
            data, refreshed_at = cache_row
            # Accept cache if refreshed in the last 45 minutes
            age_s = seconds_since(refreshed_at)
            if age_s is not None and age_s < 2700:
                # data is a dict (psycopg2 returns jsonb as dict)
                if isinstance(data, str):
                    import json as _json
                    data = _json.loads(data)
                # Use the right window key
                throughput     = int(data.get("throughput_1440m", 0) if window_min >= 1440 else data.get("throughput_60m", 0))
                last_output_at = data.get("last_output_at")
                used_cache = True
                log.debug(f"[probe_leads_nightly_clean] cache hit age={age_s:.0f}s")
    except Exception as e:
        log.warning(f"[probe_leads_nightly_clean] stats_cache read failed (falling back to live): {e}")

    # Backlog: always live — it's a small indexed query on email_status='unvalidated'
    # (much cheaper than the aggregate COUNT above)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM leads WHERE email IS NOT NULL AND email <> '' AND email_status = 'unvalidated'"
            )
            backlog = int(cur.fetchone()[0] or 0)
    except Exception as e:
        log.warning(f"[probe_leads_nightly_clean] backlog query failed: {e}")
        backlog = 0

    # Live fallback if cache miss/stale
    if throughput is None:
        try:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT
                      COUNT(*) FILTER (WHERE email_cleaned_at > now() - (%s * interval '1 minute'))
                        AS throughput,
                      MAX(email_cleaned_at) AS last_output_at
                    FROM leads
                    WHERE email IS NOT NULL AND email <> ''
                """, (window_min,))
                throughput, last_output_at = cur.fetchone()
            throughput = int(throughput or 0)
            log.info(f"[probe_leads_nightly_clean] live fallback used (cache miss/stale)")
        except Exception as e:
            log.error(f"[probe_leads_nightly_clean] live fallback failed: {e}")
            throughput = 0

    stalled = throughput < min_expected and backlog > 0
    status = "stalled" if stalled else ("healthy" if backlog == 0 else "ok")
    cache_flag = " (cache)" if used_cache else " (live)"
    return {
        "status":            status,
        "throughput_window": throughput,
        "backlog":           backlog,
        "last_output_at":    _iso(last_output_at),
        "detail":            f"throughput={throughput}{cache_flag} last {window_min}m (min={min_expected}), backlog={backlog}",
    }


def probe_leads_ingest(conn, row: dict) -> dict:
    window_min = int(row.get("window_minutes") or 1440)
    with conn.cursor() as cur:
        cur.execute("""
            SELECT id FROM truelist_batches
            WHERE submitted_by = 'nightly_cron'
              AND status = 'ingested'
              AND notes ILIKE '%%processed=0%%'
              AND submitted_at > now() - (%s * interval '1 minute')
        """, (window_min,))
        zero_batches = [r[0] for r in cur.fetchall()]

        cur.execute("""
            SELECT id FROM truelist_batches
            WHERE status IN ('processing', 'pending')
              AND submitted_at < now() - interval '6 hours'
        """)
        stuck_batches = [r[0] for r in cur.fetchall()]

    degraded = bool(zero_batches or stuck_batches)
    offender_parts = []
    if zero_batches:
        offender_parts.append(f"processed=0: {zero_batches[:5]}")
    if stuck_batches:
        offender_parts.append(f"stuck>6h: {stuck_batches[:5]}")

    return {
        "status":            "degraded" if degraded else "ok",
        "throughput_window": None,
        "backlog":           None,
        "last_output_at":    None,
        "detail":            "; ".join(offender_parts) if offender_parts else "all batches healthy",
    }


def probe_chatbot_reaudit(conn, row: dict) -> dict:
    window_min = int(row.get("window_minutes") or 60)
    stall_min  = int(row.get("stall_minutes")  or 120)
    with conn.cursor() as cur:
        cur.execute("""
            SELECT
              COUNT(*) FILTER (WHERE status = 'done'
                                 AND finished_at > now() - (%s * interval '1 minute'))
                AS throughput,
              COUNT(*) FILTER (WHERE status = 'queued') AS backlog,
              MAX(finished_at) FILTER (WHERE status = 'done') AS last_output_at
            FROM scan_jobs
        """, (window_min,))
        throughput, backlog, last_output_at = cur.fetchone()
    throughput = int(throughput or 0)
    backlog    = int(backlog    or 0)

    secs_idle = seconds_since(last_output_at)
    stalled = throughput == 0 and backlog > 0 and (
        secs_idle is None or secs_idle > stall_min * 60
    )
    status = "stalled" if stalled else ("healthy" if backlog == 0 else "ok")
    return {
        "status":            status,
        "throughput_window": throughput,
        "backlog":           backlog,
        "last_output_at":    _iso(last_output_at),
        "detail":            f"throughput={throughput} last {window_min}m, queued={backlog}",
    }


# kjle-scan-daemon was migrated to VPS2 on 2026-12-30. Check it there, never VPS1.
_SCAN_DAEMON_VPS2 = "root@23.254.178.181"


def probe_scan_daemon(conn, row: dict) -> dict:
    """
    Unhealthy when: kjle-scan-daemon is not active, OR queued_total>0 and
    last_output_at is older than 3*stall_minutes (default stall_minutes=5 → 15min).
    Scanner migrated to VPS2 (23.254.178.181) 2026-12-30 — check is-active via SSH.
    """
    stall_min = int(row.get("stall_minutes") or 5)

    unit_active = False
    unit_state  = "unknown"
    try:
        result = subprocess.run(
            ["ssh", "-o", "StrictHostKeyChecking=no",
             _SCAN_DAEMON_VPS2, "systemctl", "is-active", "kjle-scan-daemon"],
            capture_output=True, text=True, timeout=20,
        )
        unit_state  = result.stdout.strip()
        unit_active = unit_state == "active"
    except Exception as e:
        log.warning(f"ssh VPS2 is-active kjle-scan-daemon: {e}")

    with conn.cursor() as cur:
        cur.execute("""
            SELECT
              COUNT(*) FILTER (WHERE status = 'queued') AS queued_total,
              COUNT(*) FILTER (WHERE status = 'running') AS running_total,
              MAX(finished_at) FILTER (WHERE status = 'done') AS last_output_at
            FROM scan_jobs
        """)
        queued_total, running_total, last_output_at = cur.fetchone()

    queued_total  = int(queued_total  or 0)
    running_total = int(running_total or 0)
    secs_idle     = seconds_since(last_output_at)

    stall_threshold_s = stall_min * 60 * 3
    daemon_stalled    = queued_total > 0 and (secs_idle is None or secs_idle > stall_threshold_s)

    if not unit_active:
        status = "stalled"
        detail = f"kjle-scan-daemon unit_state={unit_state!r} (not active), queued={queued_total}"
    elif daemon_stalled:
        status = "stalled"
        detail = (
            f"queued={queued_total}, idle={int(secs_idle or 0)}s "
            f"> {stall_min*3}min threshold, unit=active"
        )
    else:
        status = "healthy" if queued_total == 0 else "ok"
        detail = f"queued={queued_total}, running={running_total}, unit={unit_state}"

    return {
        "status":            status,
        "throughput_window": running_total,
        "backlog":           queued_total,
        "last_output_at":    _iso(last_output_at),
        "detail":            detail,
    }


def probe_enrich_daemon(conn, row: dict) -> dict:
    """
    Healthy when: kjle-enrich-daemon is active AND (backlog==0 OR enriched in
    last window > 0). Stalled when: unit not active OR backlog > 0 and no
    progress in stall_minutes.
    """
    stall_min = int(row.get("stall_minutes") or 10)

    unit_active = False
    unit_state  = "unknown"
    try:
        result = subprocess.run(
            ["systemctl", "is-active", "kjle-enrich-daemon"],
            capture_output=True, text=True, timeout=10,
        )
        unit_state  = result.stdout.strip()
        unit_active = unit_state == "active"
    except Exception as e:
        log.warning(f"systemctl is-active kjle-enrich-daemon: {e}")

    window_min = int(row.get("window_minutes") or 60)
    with conn.cursor() as cur:
        cur.execute("""
            SELECT
              COUNT(*) FILTER (
                WHERE enrichment_stage = 0
                  AND is_active = TRUE
                  AND pain_score >= 0
                  AND website IS NOT NULL
                  AND website <> ''
              ) AS backlog,
              COUNT(*) FILTER (
                WHERE enrichment_stage = 1
                  AND last_enriched_at > now() - (%s * interval '1 minute')
              ) AS throughput,
              MAX(last_enriched_at) FILTER (WHERE enrichment_stage = 1) AS last_output_at
            FROM leads
        """, (window_min,))
        backlog, throughput, last_output_at = cur.fetchone()

    backlog    = int(backlog    or 0)
    throughput = int(throughput or 0)
    secs_idle  = seconds_since(last_output_at)

    stall_threshold_s = stall_min * 60
    daemon_stalled    = backlog > 0 and throughput == 0 and (
        secs_idle is None or secs_idle > stall_threshold_s
    )

    if not unit_active:
        status = "stalled"
        detail = f"kjle-enrich-daemon unit_state={unit_state!r} (not active), backlog={backlog}"
    elif daemon_stalled:
        status = "stalled"
        detail = (
            f"backlog={backlog}, throughput={throughput} last {window_min}m, "
            f"idle={int(secs_idle or 0)}s > {stall_min}min, unit=active"
        )
    else:
        status = "healthy" if backlog == 0 else "ok"
        detail = f"backlog={backlog}, throughput={throughput} last {window_min}m, unit={unit_state}"

    return {
        "status":            status,
        "throughput_window": throughput,
        "backlog":           backlog,
        "last_output_at":    _iso(last_output_at),
        "detail":            detail,
    }


PROBES = {
    "contacts_cleaner":    probe_contacts_cleaner,
    "contacts_classify":   probe_contacts_classify,
    "leads_nightly_clean": probe_leads_nightly_clean,
    "leads_ingest":        probe_leads_ingest,
    "chatbot_reaudit":     probe_chatbot_reaudit,
    "scan_daemon":         probe_scan_daemon,
    "enrich_daemon":       probe_enrich_daemon,
}


# ── API HTTP health probes ─────────────────────────────────────────────────────

API_ENDPOINTS = [
    {
        "job_key":      "api_health_kjle_api",
        "display_name": "KJLE API (kjle-api.onrender.com)",
        "url":          "https://kjle-api.onrender.com/kjle/v1/health",
    },
    {
        "job_key":      "api_health_kjle_sender",
        "display_name": "KJLE Sender (kjle-sender.onrender.com)",
        "url":          "https://kjle-sender.onrender.com/sender/v1/health",
    },
]


def _probe_api_endpoint(url: str) -> dict:
    """Non-fatal HTTP GET. Returns status/detail dict."""
    try:
        r = httpx.get(url, timeout=10.0, follow_redirects=True)
        if r.status_code == 200:
            return {"status": "ok", "detail": "HTTP 200"}
        return {"status": "down", "detail": f"HTTP {r.status_code}"}
    except Exception as e:
        return {"status": "down", "detail": f"exception: {str(e)[:200]}"}


def run_api_health_probes(conn, now):
    """HTTP-probe each API endpoint; upsert job_health rows; alert on down."""
    for ep in API_ENDPOINTS:
        job_key      = ep["job_key"]
        display_name = ep["display_name"]
        url          = ep["url"]

        print(f"[HB] probing {url}")
        result = _probe_api_endpoint(url)
        status = result["status"]
        detail = result["detail"]

        log.info(f"  {job_key}: {status}  {detail}")

        # Read existing row for transition / alert-rate checks
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT status, last_alert_at FROM job_health WHERE job_key = %s",
                (job_key,),
            )
            existing = cur.fetchone()

        prev_status = (existing or {}).get("status")

        # Upsert — insert on first run, update on subsequent runs
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO job_health
                    (job_key, display_name, category, status, detail,
                     last_checked_at, updated_at, enabled)
                VALUES (%s, %s, 'api', %s, %s, %s, %s, TRUE)
                ON CONFLICT (job_key) DO UPDATE SET
                    status          = EXCLUDED.status,
                    detail          = EXCLUDED.detail,
                    last_checked_at = EXCLUDED.last_checked_at,
                    updated_at      = EXCLUDED.updated_at
                """,
                (job_key, display_name, status, detail, now, now),
            )

        # Alert on down, rate-limited to 1/hour — mirrors main-loop alert pattern
        if status == "down":
            prev_alert_at     = (existing or {}).get("last_alert_at")
            secs_since_alert  = seconds_since(prev_alert_at)
            alert_due         = secs_since_alert is None or secs_since_alert >= 3600

            if alert_due:
                msg = (
                    f"KJLE API DOWN: {display_name} — {detail} "
                    f"(was: {prev_status or 'unknown'}, url={url})"
                )
                brain_notify(msg, severity="warn")
                brain_log_entry(
                    f"heartbeat alert: {msg}",
                    tags=["heartbeat", job_key, "down"],
                )
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE job_health SET last_alert_at = %s WHERE job_key = %s",
                        (now, job_key),
                    )
                log.info(f"  alert sent for {job_key}")
                print(f"[HB] ALERT sent: {job_key} is DOWN")


# ── Systemd unit restart (rate-limited to 1/hour) ─────────────────────────────

# Units that live on a remote host — NEVER restart these on VPS1.
# kjle-scan-daemon + contactenginez-worker both migrated to VPS2 (23.254.178.181) 2026-12-30.
_NO_LOCAL_RESTART = frozenset({"kjle-scan-daemon", "contactenginez-worker"})


def maybe_restart(row: dict, conn) -> str | None:
    unit = (row.get("systemd_unit") or "").strip()
    if not unit:
        return None

    if unit in _NO_LOCAL_RESTART:
        note = f"restart skipped: {unit} runs on VPS2 (23.254.178.181), not restarting on VPS1"
        log.info(f"[heartbeat] {note}")
        return note

    secs = seconds_since(row.get("last_auto_action"))
    if secs is not None and secs < 3600:
        return f"restart suppressed (last restart {int(secs/60)}m ago, escalating)"

    try:
        result = subprocess.run(
            ["sudo", "systemctl", "restart", unit],
            capture_output=True, text=True, timeout=30,
        )
        note = f"restarted {unit} (rc={result.returncode})"
        if result.returncode != 0:
            note += f" stderr={result.stderr.strip()[:150]}"
        log.info(f"[heartbeat] {note}")
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE job_health SET last_auto_action = %s WHERE job_key = %s",
                (now_utc(), row["job_key"]),
            )
        return note
    except Exception as e:
        log.error(f"[heartbeat] restart {unit} failed: {e}")
        return f"restart_failed: {e}"


# ── KJSupportz key-liveness probe (once per day) ─────────────────────────────

def probe_key_liveness():
    """
    Hits KJSupportz /admin/key_liveness once per calendar day.
    Gate: marker file /tmp/kjle-keyprobe-YYYYMMDD. Skip if it exists.
    Alerts Jim only on any_dead==true. Inconclusive (5xx/timeout) is silent.
    Never echoes credentials or full provider error bodies.
    """
    api_key = os.environ.get("KJSUPPORTZ_API_SECRET_KEY", "")
    if not api_key:
        log.warning("[key_liveness] KJSUPPORTZ_API_SECRET_KEY not set — skipping probe")
        return

    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    marker = f"/tmp/kjle-keyprobe-{today}"
    if os.path.exists(marker):
        log.info("[key_liveness] daily marker present — skipping")
        return

    url = "https://kjsupportz-api.onrender.com/kjsupportz/v1/admin/key_liveness"
    try:
        r = httpx.get(
            url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=20.0,
        )
    except Exception as e:
        log.warning(f"[key_liveness] request error: {e}")
        brain_log_entry(
            f"key_liveness inconclusive: request exception {str(e)[:200]}",
            tags=["key_liveness", "inconclusive"],
        )
        # Create marker so a transient error doesn't re-run every 15 min all day
        open(marker, "w").close()
        return

    if r.status_code >= 500:
        snippet = r.text[:200]
        log.warning(f"[key_liveness] server error {r.status_code}: {snippet}")
        brain_log_entry(
            f"key_liveness inconclusive: HTTP {r.status_code} {snippet}",
            tags=["key_liveness", "inconclusive"],
        )
        open(marker, "w").close()
        return

    if r.status_code == 401 or r.status_code == 403:
        # Auth failure means the key itself may be dead
        brain_log_entry(
            f"key_liveness alert: HTTP {r.status_code} — bearer rejected by admin endpoint",
            tags=["key_liveness", "alert"],
        )
        brain_notify(
            "KJSupportz key-liveness probe: admin bearer rejected (HTTP "
            f"{r.status_code}) — key may be dead or rotated",
            severity="warn",
        )
        open(marker, "w").close()
        return

    try:
        body = r.json()
    except Exception:
        snippet = r.text[:200]
        brain_log_entry(
            f"key_liveness inconclusive: non-JSON response HTTP {r.status_code} {snippet}",
            tags=["key_liveness", "inconclusive"],
        )
        open(marker, "w").close()
        return

    any_dead = body.get("any_dead", False)

    if any_dead:
        dead_providers = body.get("dead_providers", [])
        providers_str = ", ".join(str(p) for p in dead_providers) if dead_providers else "unknown"
        brain_log_entry(
            f"key_liveness alert: any_dead=true, dead_providers=[{providers_str}]",
            tags=["key_liveness", "alert"],
        )
        brain_notify(
            f"KJSupportz DEAD API KEY(S): {providers_str} — check Render env vars. DO NOT auto-rotate.",
            severity="warn",
        )
        log.warning(f"[key_liveness] DEAD KEY(S): {providers_str}")
    else:
        brain_log_entry(
            "key_liveness ok: all_ok=true, no dead providers",
            tags=["key_liveness", "ok"],
        )
        log.info("[key_liveness] all ok")

    open(marker, "w").close()


# ── AVA bridge health probe (debounced — alerts only on state transition) ───

AVA_BRIDGE_HEALTH_URL = "http://127.0.0.1:8089/health"
AVA_BRIDGE_STATE_FILE = "/tmp/kjle-ava-bridge-state.json"


def probe_ava_bridge_health() -> str:
    """
    GET AVA_BRIDGE_HEALTH_URL every heartbeat tick (~15 min).
    PASS = HTTP 200 and body contains "status":"ok".
    State persisted in AVA_BRIDGE_STATE_FILE so Jim is alerted only on
    the DOWN transition and the recovery transition — never every tick.
    """
    try:
        r = httpx.get(AVA_BRIDGE_HEALTH_URL, timeout=5.0)
        body_ok = r.status_code == 200 and '"status":"ok"' in r.text.replace(" ", "")
        detail = f"HTTP {r.status_code}" if body_ok else f"HTTP {r.status_code} body={r.text[:150]!r}"
    except Exception as e:
        body_ok = False
        detail = f"exception: {str(e)[:200]}"

    new_state = "ok" if body_ok else "down"

    prev_state = "ok"
    if os.path.exists(AVA_BRIDGE_STATE_FILE):
        try:
            with open(AVA_BRIDGE_STATE_FILE) as f:
                prev_state = json.load(f).get("state", "ok")
        except Exception:
            prev_state = "ok"

    log.info(f"  ava_bridge: {new_state}  {detail}")

    if new_state != prev_state:
        if new_state == "down":
            msg = (
                "AVA BRIDGE DOWN — ava-proxy :8089 health check failed on racknerd; "
                "telehealth warm-path dials are failing"
            )
            brain_notify(msg, severity="critical")
            brain_log_entry(f"heartbeat alert: {msg} ({detail})", tags=["heartbeat", "ava_bridge", "down"])
            print("[HB] ALERT sent: ava_bridge is DOWN")
        else:
            msg = "AVA BRIDGE RECOVERED — ava-proxy :8089 health check is passing again on racknerd"
            brain_notify(msg, severity="info")
            brain_log_entry(f"heartbeat recovery: {msg}", tags=["heartbeat", "ava_bridge", "recovery"])
            print("[HB] RECOVERY: ava_bridge back to ok")

    try:
        with open(AVA_BRIDGE_STATE_FILE, "w") as f:
            json.dump({"state": new_state, "checked_at": now_utc().isoformat()}, f)
    except Exception as e:
        log.warning(f"ava_bridge state write failed: {e}")

    return new_state


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    log.info(f"=== job_heartbeat start (pid={os.getpid()}) ===")
    conn = get_conn()

    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("SELECT * FROM job_health WHERE enabled = TRUE ORDER BY job_key")
        jobs = [dict(r) for r in cur.fetchall()]

    if not jobs:
        log.warning("No enabled rows in job_health — nothing to probe")
        conn.close()
        return

    log.info(f"Probing {len(jobs)} job(s)")
    now = now_utc()
    summary_parts = []

    for row in jobs:
        job_key  = row["job_key"]
        probe_fn = PROBES.get(job_key)
        if probe_fn is None:
            log.warning(f"No probe registered for job_key={job_key!r} — skipping")
            continue

        try:
            metrics = probe_fn(conn, row)
        except Exception as e:
            log.error(f"probe {job_key} raised: {e}", exc_info=True)
            metrics = {
                "status": "unknown", "throughput_window": None, "backlog": None,
                "last_output_at": None, "detail": f"probe_error: {e}",
            }

        status = metrics["status"]
        detail = metrics.get("detail") or ""
        log.info(f"  {job_key}: {status}  {detail}")
        summary_parts.append(f"{job_key}={status}")

        # Build UPDATE — only set last_output_at if probe returned one
        update: dict = {
            "status":            status,
            "throughput_window": metrics.get("throughput_window"),
            "backlog":           metrics.get("backlog"),
            "last_checked_at":   now,
            "detail":            detail,
            "updated_at":        now,
        }
        if metrics.get("last_output_at") is not None:
            update["last_output_at"] = metrics["last_output_at"]

        set_clause = ", ".join(f"{k} = %s" for k in update)
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE job_health SET {set_clause} WHERE job_key = %s",
                list(update.values()) + [job_key],
            )

        # Alert + auto-restart on stalled / degraded
        if status in ("stalled", "degraded"):
            secs_since_alert = seconds_since(row.get("last_alert_at"))
            alert_due = secs_since_alert is None or secs_since_alert >= 3600

            if alert_due:
                msg = f"KJLE {job_key} is {status.upper()}: {detail[:220]}"
                brain_notify(msg, severity="warn")
                brain_log_entry(f"heartbeat alert: {msg}", tags=["heartbeat", job_key, status])
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE job_health SET last_alert_at = %s WHERE job_key = %s",
                        (now, job_key),
                    )
                log.info(f"  alert sent for {job_key}")

            if status == "stalled":
                restart_note = maybe_restart(row, conn)
                if restart_note:
                    with conn.cursor() as cur:
                        cur.execute(
                            "UPDATE job_health SET detail = %s WHERE job_key = %s",
                            (f"{detail} | {restart_note}", job_key),
                        )

    # HTTP health probes (web-layer outage detection)
    print(f"[HB] running API health probes")
    run_api_health_probes(conn, now)

    # Key-liveness probe (once per day, independent of job checks)
    try:
        probe_key_liveness()
    except Exception as e:
        log.error(f"probe_key_liveness raised: {e}", exc_info=True)

    # AVA bridge health probe (every tick; alerts only on state transition)
    try:
        ava_status = probe_ava_bridge_health()
        summary_parts.append(f"ava_bridge={ava_status}")
    except Exception as e:
        log.error(f"probe_ava_bridge_health raised: {e}", exc_info=True)
        summary_parts.append("ava_bridge=probe_error")

    summary = ", ".join(summary_parts)
    log.info(f"=== job_heartbeat done: {summary} ===")
    print(f"[HB] done: {summary}")
    brain_log_entry(f"heartbeat run complete: {summary}", tags=["heartbeat"])
    conn.close()


if __name__ == "__main__":
    main()
