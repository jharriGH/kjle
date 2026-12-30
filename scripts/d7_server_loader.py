#!/usr/bin/env python3
"""Server-side, resumable, paced loader for /opt/kjle_csvs/highest_reach-D7_Bulk_CSV_*.csv.

Uses the same chunked /csv/upload + /csv/import path as scripts/leadsays_feeder/feeder.py.
Email columns (email / Email Address, case-insensitive) are always mapped to "email".
ON CONFLICT fingerprint + fill-blank-email-on-conflict make re-processing safe.

Run:  python3 -I /opt/kjle/scripts/d7_server_loader.py [--status] [--only SUBSTR] [--max-files N]
Kill switch: touch <STATE>/PAUSE.  Tunables: D7_CHUNK_SIZE (2000), D7_CHUNK_SLEEP (3.0),
D7_STATE_DIR (~/d7_loader), D7_SRC_DIR (/opt/kjle_csvs).
Secrets: Brain vault only (kjle/API_SECRET_KEY_NEXT); never printed.
"""
import csv, fcntl, glob, io, json, os, sys, time
from datetime import datetime, timezone

import requests

SRC = os.environ.get("D7_SRC_DIR", "/opt/kjle_csvs")
STATE = os.environ.get("D7_STATE_DIR", os.path.expanduser("~/d7_loader"))
MANIFEST = os.path.join(STATE, "manifest.json")
LOGFILE = os.path.join(STATE, "loader.log")
PAUSE_FILE = os.path.join(STATE, "PAUSE")
CHUNK = int(os.environ.get("D7_CHUNK_SIZE", "2000"))
SLEEP = float(os.environ.get("D7_CHUNK_SLEEP", "3.0"))
BRAIN = "https://jim-brain-production.up.railway.app"
API_BASE = "https://kjle-api.onrender.com/kjle/v1"

# Same mapping as the feeder; email variants are added per-file from the real header.
BASE_FM = {"name": "business_name", "phone": "phone", "website": "website",
           "category": "niche_slug", "address": "address", "city": "city", "region": "state",
           "zip": "zip", "googlestars": "google_stars", "googlereviewscount": "google_review_count",
           "g_maps_claimed": "g_maps_claimed", "facebook": "facebook_url",
           "instagram": "instagram_url", "linkedin": "linkedin_url",
           "mobilefriendly": "mobile_friendly", "seo_schema": "seo_schema_present"}

os.makedirs(STATE, exist_ok=True)
csv.field_size_limit(sys.maxsize)


def log(msg):
    line = f"[{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S}Z] {msg}"
    print(line, flush=True)
    with open(LOGFILE, "a") as f:
        f.write(line + "\n")


def vault(key):
    r = requests.get(f"{BRAIN}/vault/kjle/{key}/reveal",
                     headers={"x-brain-key": os.environ["BRAIN_KEY"]}, timeout=20)
    r.raise_for_status()
    d = r.json()
    return d.get("value") or d.get("secret")


def load_manifest():
    if os.path.exists(MANIFEST):
        with open(MANIFEST) as f:
            return json.load(f)
    return {"files": {}}


def save_manifest(m):
    tmp = MANIFEST + ".tmp"
    with open(tmp, "w") as f:
        json.dump(m, f, indent=1)
    os.replace(tmp, MANIFEST)


def build_fm(header):
    fm = {}
    for h in header:
        k = h.strip()
        if k.lower() in ("email", "email address", "e-mail"):
            fm[h] = "email"
        elif k.lower() in BASE_FM:
            fm[h] = BASE_FM[k.lower()]
    if "email" not in fm.values():
        raise RuntimeError("no email column in header")
    return fm


def upload_chunk(api_key, rows, header, fname, fm):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    H = {"x-api-key": api_key}
    last = None
    for attempt in range(4):
        try:
            r = requests.post(f"{API_BASE}/csv/upload", headers=H,
                              files={"file": (fname, buf.getvalue().encode("utf-8"), "text/csv")}, timeout=120)
            if r.status_code in (502, 503, 504, 429):
                raise RuntimeError(f"upload {r.status_code}")
            if r.status_code != 200:
                raise RuntimeError(f"upload {r.status_code}: {r.text[:120]}")
            j = r.json()
            if "ingestion_paused" in json.dumps(j):
                raise RuntimeError("INGESTION_PAUSED")
            uid = j.get("upload_id")
            if not uid:
                raise RuntimeError(f"no upload_id: {str(j)[:120]}")
            r2 = requests.post(f"{API_BASE}/csv/import/{uid}",
                               headers={**H, "Content-Type": "application/json"},
                               json={"field_mapping": fm}, timeout=300)
            if r2.status_code in (502, 503, 504, 429):
                raise RuntimeError(f"import {r2.status_code}")
            if r2.status_code != 200:
                raise RuntimeError(f"import {r2.status_code}: {r2.text[:120]}")
            d = r2.json()
            if d.get("status") == "ingestion_paused":
                raise RuntimeError("INGESTION_PAUSED")
            return d.get("imported", 0), d.get("duplicates", 0)
        except (requests.RequestException, RuntimeError) as ex:
            if "INGESTION_PAUSED" in str(ex) or (isinstance(ex, RuntimeError) and "50" not in str(ex)[:10]
                                                 and "429" not in str(ex)[:10]):
                raise
            last = ex
            time.sleep(15 * (attempt + 1))
    raise RuntimeError(f"retries exhausted: {str(last)[:100]}")


def process(m, api_key, path):
    name = os.path.basename(path)
    e = m["files"].setdefault(name, {"state": "new", "next_chunk": 0, "imported": 0, "duplicates": 0, "rows": 0})
    e["state"] = "uploading"
    stem = name[:-4]
    with open(path, newline="", encoding="utf-8", errors="replace") as f:
        rd = csv.reader(f)
        header = next(rd)
        fm = build_fm(header)
        nxt, idx, buf = e.get("next_chunk", 0), 0, []

        def flush():
            if idx >= nxt:
                imp, dup = upload_chunk(api_key, buf, header, f"{stem}_c{idx + 1}.csv", fm)
                e["imported"] += imp
                e["duplicates"] += dup
                e["rows"] += len(buf)
                e["next_chunk"] = idx + 1
                save_manifest(m)
                log(f"  {name} chunk {idx + 1} rows={len(buf)} imported={imp} dupes={dup}")
                time.sleep(SLEEP)

        for row in rd:
            buf.append(row)
            if len(buf) >= CHUNK:
                flush()
                idx, buf = idx + 1, []
                if os.path.exists(PAUSE_FILE):
                    raise RuntimeError("PAUSED")
        if buf:
            flush()
    e["state"] = "done"
    e["finished_at"] = datetime.now(timezone.utc).isoformat()
    e.pop("last_error", None)
    save_manifest(m)
    log(f"DONE {name} imported={e['imported']} dupes={e['duplicates']}")


def status(m):
    c, imp = {}, 0
    for v in m["files"].values():
        c[v["state"]] = c.get(v["state"], 0) + 1
        imp += v.get("imported", 0)
    print(json.dumps({"states": c, "imported": imp, "total_files": len(glob.glob(f"{SRC}/highest_reach-D7_Bulk_CSV_*.csv"))}))


def main():
    m = load_manifest()
    if "--status" in sys.argv:
        return status(m)
    lock = open(os.path.join(STATE, ".lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("another run in progress - exiting")
        return
    only = sys.argv[sys.argv.index("--only") + 1].lower() if "--only" in sys.argv else None
    maxf = int(sys.argv[sys.argv.index("--max-files") + 1]) if "--max-files" in sys.argv else 10**9
    api_key = vault("API_SECRET_KEY_NEXT")
    files = sorted(glob.glob(f"{SRC}/highest_reach-D7_Bulk_CSV_*.csv"))
    # the 3 files that failed on Jim's uploader go first
    prio = ("gift_shops", "health_stores", "marketing_agency")
    files.sort(key=lambda p: (0 if any(k in os.path.basename(p).lower() for k in prio) else 1, p))
    n = 0
    for p in files:
        if n >= maxf or os.path.exists(PAUSE_FILE):
            break
        name = os.path.basename(p)
        if only and only not in name.lower():
            continue
        if m["files"].get(name, {}).get("state") == "done":
            continue
        try:
            process(m, api_key, p)
            n += 1
        except RuntimeError as ex:
            if "INGESTION_PAUSED" in str(ex) or "PAUSED" == str(ex):
                log(f"ABORT: {ex}")
                save_manifest(m)
                return
            m["files"][name]["last_error"] = str(ex)[:200]
            m["files"][name]["state"] = "error"
            m["files"][name]["errors"] = m["files"][name].get("errors", 0) + 1
            log(f"ERROR {name}: {ex}")
            save_manifest(m)
    status(m)


if __name__ == "__main__":
    main()
