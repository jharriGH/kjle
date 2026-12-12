#!/usr/bin/env python3
"""
pipeline_integrity.py — KJLE per-batch pipeline integrity check (nightly).

Closes the gap where per-JOB liveness stayed green while a whole batch stalled
mid-pipeline (e.g. email cleaning silently stalling for a month).

Each run:
  1. refresh_pipeline_batch_progress()  -> public.pipeline_batch_progress (per source_file)
  2. refresh_provider_niche_summary()   -> public.provider_niche_summary
  3. read STALLED batches; insert a pipeline_integrity_runs row
  4. if any STALLED: brain_log (tags kjle,watchdog,pipeline-integrity) and upsert the
     Brain card 'KJLE PIPELINE INTEGRITY ALERT' (project kjle). If none: the card is
     upserted as ALL CLEAR so it never shows a stale alert.
The daily health digest (api/routes/health_watchdog.py) reads the tables written here
and shows RED when the latest run has stalled batches or the check itself is stale.

Cron (VPS, 10:30 UTC daily):
  30 10 * * * /usr/bin/python3 /opt/kjle/scripts/pipeline_integrity.py >> /home/ccrunner/logs/pipeline_integrity.log 2>&1
"""
import json
import os
import re
import sys
from datetime import datetime, timezone

import httpx
import psycopg2
import psycopg2.extras
from dotenv import load_dotenv

load_dotenv("/opt/kjle/.env")

DATABASE_URL = os.environ["DATABASE_URL"]
BRAIN_URL = os.environ.get("BRAIN_URL", "https://jim-brain-production.up.railway.app")
ALERT_TITLE = "KJLE PIPELINE INTEGRITY ALERT"


def _brain_key() -> str:
    key = os.environ.get("BRAIN_KEY")
    if key:
        return key
    # Cron has no injected env: reuse the constant already used by job_heartbeat.py.
    try:
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "job_heartbeat.py")).read()
        m = re.search(r'^BRAIN_KEY\s*=\s*"([^"]+)"', src, re.M)
        return m.group(1) if m else ""
    except Exception:
        return ""


def brain_post(path: str, payload: dict) -> bool:
    key = _brain_key()
    if not key:
        print("WARN: no BRAIN_KEY available; skipping Brain write", flush=True)
        return False
    try:
        r = httpx.post(f"{BRAIN_URL}{path}", headers={"x-brain-key": key, "Content-Type": "application/json"},
                       json=payload, timeout=20.0)
        if r.status_code >= 400:
            print(f"WARN: brain {path} HTTP {r.status_code}: {r.text[:200]}", flush=True)
            return False
        return True
    except Exception as e:
        print(f"WARN: brain {path} failed: {e}", flush=True)
        return False


def build_card(stalled: list, total_batches: int) -> str:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    if not stalled:
        return (f"STATUS: ALL CLEAR\nCHECKED: {now}\nBATCHES TRACKED: {total_batches}\n"
                "No batch is past SLA at any pipeline stage.")
    lines = [f"STATUS: RED - {len(stalled)} STALLED batch(es) of {total_batches}",
             f"CHECKED: {now}",
             "SLA: rows >24h old, >=25 rows missing the stage and completion below threshold "
             "(enrich/clean/validate 90%, provider-classify 60%).",
             "", "source_file | stuck stage | stuck rows | oldest age (h) | %enr/%clean/%valid/%prov"]
    for r in stalled:
        lines.append(f"{r['source_file']} | {r['stuck_stage']} | {r['stuck_rows']} | {r['stuck_age_h']} | "
                     f"{r['pct_enriched']}/{r['pct_cleaned']}/{r['pct_validated']}/{r['pct_provider_classified']}")
    lines += ["", "Read: SELECT * FROM pipeline_batch_progress WHERE stalled ORDER BY stuck_rows DESC; "
              "live: v_pipeline_batch_progress."]
    return "\n".join(lines)


def main() -> int:
    conn = psycopg2.connect(DATABASE_URL, connect_timeout=15)
    conn.autocommit = True
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SET statement_timeout = 0")
    cur.execute("SELECT public.refresh_pipeline_batch_progress() AS n")
    batches = cur.fetchone()["n"]
    cur.execute("SELECT public.refresh_provider_niche_summary() AS n")
    verticals = cur.fetchone()["n"]
    cur.execute("""SELECT source_file, stuck_stage, stuck_rows, stuck_age_h, pct_enriched, pct_cleaned,
                          pct_validated, pct_provider_classified
                   FROM public.pipeline_batch_progress WHERE stalled
                   ORDER BY stuck_rows DESC, stuck_age_h DESC""")
    stalled = [dict(r, stuck_rows=int(r["stuck_rows"] or 0),
                    stuck_age_h=float(r["stuck_age_h"] or 0),
                    **{k: (float(r[k]) if r[k] is not None else None)
                       for k in ("pct_enriched", "pct_cleaned", "pct_validated", "pct_provider_classified")})
               for r in cur.fetchall()]

    alerted = False
    if stalled:
        by_stage = {}
        for r in stalled:
            by_stage[r["stuck_stage"]] = by_stage.get(r["stuck_stage"], 0) + 1
        top = "; ".join(f"{r['source_file']}[{r['stuck_stage']}:{r['stuck_rows']} rows,{r['stuck_age_h']:.0f}h]"
                        for r in stalled[:5])
        alerted = brain_post("/log", {
            "content": f"KJLE Pipeline Integrity: {len(stalled)} STALLED batch(es) of {batches}. "
                       f"By stage: {by_stage}. Top: {top}",
            "tags": ["kjle", "watchdog", "pipeline-integrity"]})
    brain_post("/cards", {"title": ALERT_TITLE, "project": "kjle", "content": build_card(stalled, batches),
                          "category": "alert"})

    cur.execute("INSERT INTO public.pipeline_integrity_runs (batches, stalled_count, stalled, alerted) "
                "VALUES (%s,%s,%s,%s)",
                (batches, len(stalled), json.dumps(stalled[:50]), alerted))
    print(f"{datetime.now(timezone.utc).isoformat()} batches={batches} verticals={verticals} "
          f"stalled={len(stalled)} alerted={alerted}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
