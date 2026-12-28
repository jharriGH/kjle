#!/usr/bin/env python3
"""KJLE LeadSays auto-feeder: crawl leadsays.com plan folders, download CSVs
(resumable), dedupe against leads.source_file + local manifest, and upload
them to the KLE ingest API in paced chunks.

Run:  python3 -I /opt/kjle/scripts/leadsays_feeder/feeder.py [--status] [--dry-run]

Credentials: Brain vault only (kjle/LEADSAYS_USER, kjle/LEADSAYS_PASS,
kjle/API_SECRET_KEY_NEXT). Nothing secret is ever logged.

Kill switch (any one pauses the feeder, which exits 0 immediately):
  - env LEADSAYS_FEEDER_PAUSED=1
  - file  <STATE>/PAUSE   (touch it; rm it to resume)

Tunables (env): LS_ROWS_PER_RUN (8000), LS_CHUNK_SIZE (2000), LS_MAX_DL_PER_RUN (3),
LS_CHUNK_SLEEP (3.0), LS_MIN_FREE_GB (5), LS_INBOX_MAX_FILES (6), LS_STATE_DIR.
"""
import csv, fcntl, io, json, os, re, sys, time
from datetime import datetime, timezone
from urllib.parse import quote, unquote

import requests

STATE = os.environ.get("LS_STATE_DIR", os.path.expanduser("~/leadsays_feeder"))
INBOX = os.path.join(STATE, "inbox")
MANIFEST = os.path.join(STATE, "manifest.json")
LOGFILE = os.path.join(STATE, "feeder.log")
PAUSE_FILE = os.path.join(STATE, "PAUSE")

ROWS_PER_RUN = int(os.environ.get("LS_ROWS_PER_RUN", "8000"))
CHUNK_SIZE = int(os.environ.get("LS_CHUNK_SIZE", "2000"))
MAX_DL_PER_RUN = int(os.environ.get("LS_MAX_DL_PER_RUN", "3"))
CHUNK_SLEEP = float(os.environ.get("LS_CHUNK_SLEEP", "3.0"))
MIN_FREE_GB = float(os.environ.get("LS_MIN_FREE_GB", "5"))
INBOX_MAX_FILES = int(os.environ.get("LS_INBOX_MAX_FILES", "6"))

BASE = "https://leadsays.com"
BRAIN = "https://jim-brain-production.up.railway.app"
API_BASE = "https://kjle-api.onrender.com/kjle/v1"

# Required folder order. The last two only after everything before is exhausted.
FOLDERS = [
    "3.2M Google Maps Data",
    "10.2 M Search Engines Leads",
    "4.5M E-Commerce Stores",
    "2.8M Crunchbase_companies",
    "10,1M Company Using X Technology",
    "1.4M Twitter-X Database",
    "370M Sales nav Linkedin",
    "415M People Datalabs Database",
]

# Same mapping the nightly uploader uses (columns present in LeadSays CSVs).
FM = {"name": "business_name", "phone": "phone", "email": "email", "Email Address": "email",
      "website": "website", "category": "niche_slug", "address": "address", "city": "city",
      "region": "state", "zip": "zip", "googlestars": "google_stars",
      "googlereviewscount": "google_review_count", "g_maps_claimed": "g_maps_claimed",
      "facebook": "facebook_url", "instagram": "instagram_url", "linkedin": "linkedin_url",
      "mobilefriendly": "mobile_friendly", "seo_schema": "seo_schema_present"}

os.makedirs(INBOX, exist_ok=True)
csv.field_size_limit(sys.maxsize)


def log(msg):
    line = f"[{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')}Z] {msg}"
    print(line, flush=True)
    try:
        with open(LOGFILE, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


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
    return {"files": {}, "rows_uploaded": 0}


def save_manifest(m):
    tmp = MANIFEST + ".tmp"
    with open(tmp, "w") as f:
        json.dump(m, f, indent=1)
    os.replace(tmp, MANIFEST)


def norm(name):
    """Normalise a filename / source_file value so ledger comparisons are stable."""
    n = os.path.basename(name).lower()
    n = re.sub(r"_c\d+\.csv$", ".csv", n)
    return n


def db_ledger():
    """Set of normalised source_file values already in leads (best effort)."""
    try:
        env = {}
        with open("/opt/kjle/.env") as f:
            for ln in f:
                if "=" in ln and not ln.startswith("#"):
                    k, v = ln.rstrip("\n").split("=", 1)
                    env[k] = v.strip().strip('"').strip("'")
        import psycopg2
        c = psycopg2.connect(env["DATABASE_URL"], connect_timeout=15)
        cur = c.cursor()
        cur.execute("select distinct source_file from leads where source_file is not null")
        s = {norm(r[0]) for r in cur.fetchall()}
        c.close()
        return s
    except Exception as e:  # ledger is advisory; manifest + API dedupe still protect us
        log(f"WARN db ledger unavailable ({type(e).__name__}); using manifest only")
        return set()


# ---------------------------------------------------------------- leadsays
def login():
    user, pw = vault("LEADSAYS_USER"), vault("LEADSAYS_PASS")
    s = requests.Session()
    s.headers["User-Agent"] = "kjle-feeder/1.0"
    r = s.get(f"{BASE}/app/login.php", timeout=30)
    m = re.search(r'name="csrf" value="([0-9a-f]+)"', r.text)
    if not m:
        raise RuntimeError("login csrf token not found")
    r = s.post(f"{BASE}/app/login.php", data={"csrf": m.group(1), "email": user, "password": pw},
               timeout=30)
    if "login.php" in r.url:
        raise RuntimeError("leadsays login failed")
    return s


def list_dir(s, path, depth=0):
    """Return [(relpath, size_hint)] of CSV files under path (recursive, depth<=3)."""
    r = s.get(f"{BASE}/app/downloads.php?path={quote(path)}", timeout=60)
    r.raise_for_status()
    out = []
    for href in re.findall(r'href="(/app/file\.php\?path=[^"]+)"', r.text):
        p = unquote(href.split("path=", 1)[1]).replace("&amp;", "&")
        if p.lower().endswith(".csv"):
            out.append(p)
        else:
            log(f"skip non-csv {p}")
    if depth < 3:
        for href in re.findall(r'href="/app/downloads\.php\?path=([^"]+)"', r.text):
            p = unquote(href).replace("&amp;", "&")
            if p.startswith(path + "/") and p != path:
                out.extend(list_dir(s, p, depth + 1))
    return sorted(set(out))


def local_name(relpath):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", relpath.replace("/", "__"))


def download(s, relpath, dest):
    """Resumable download via Range into dest.part, then atomic rename."""
    part = dest + ".part"
    have = os.path.getsize(part) if os.path.exists(part) else 0
    hdr = {"Range": f"bytes={have}-"} if have else {}
    url = f"{BASE}/app/file.php?path={quote(relpath, safe='')}"
    with s.get(url, headers=hdr, stream=True, timeout=(30, 120)) as r:
        if r.status_code == 416:  # already complete
            os.replace(part, dest)
            return os.path.getsize(dest)
        r.raise_for_status()
        mode = "ab" if (have and r.status_code == 206) else "wb"
        with open(part, mode) as f:
            for blk in r.iter_content(1 << 20):
                f.write(blk)
    if os.path.getsize(part) < 50:
        raise RuntimeError("downloaded file suspiciously small")
    os.replace(part, dest)
    return os.path.getsize(dest)


# ---------------------------------------------------------------- upload
def upload_chunk(api_key, rows, header, fname):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    H = {"x-api-key": api_key}
    r = requests.post(f"{API_BASE}/csv/upload", headers=H,
                      files={"file": (fname, buf.getvalue().encode("utf-8"), "text/csv")}, timeout=120)
    if r.status_code != 200:
        raise RuntimeError(f"upload {r.status_code}: {r.text[:120]}")
    j = r.json()
    if "ingestion_paused" in json.dumps(j):
        raise RuntimeError("INGESTION_PAUSED")
    uid = j.get("upload_id")
    if not uid:
        raise RuntimeError(f"no upload_id: {str(j)[:120]}")
    r2 = requests.post(f"{API_BASE}/csv/import/{uid}", headers={**H, "Content-Type": "application/json"},
                       json={"field_mapping": FM}, timeout=300)
    if r2.status_code != 200:
        raise RuntimeError(f"import {r2.status_code}: {r2.text[:120]}")
    d = r2.json()
    if d.get("status") == "ingestion_paused":
        raise RuntimeError("INGESTION_PAUSED")
    return d.get("imported", 0), d.get("duplicates", 0)


def upload_files(m, api_key):
    budget = ROWS_PER_RUN
    pending = [k for k, v in m["files"].items() if v["state"] in ("downloaded", "uploading")]
    pending.sort(key=lambda k: m["files"][k].get("order", 99))
    for key in pending:
        if budget <= 0:
            break
        e = m["files"][key]
        path = os.path.join(INBOX, e["local"])
        if not os.path.exists(path):
            e["state"] = "new"
            continue
        e["state"] = "uploading"
        with open(path, newline="", encoding="utf-8", errors="replace") as f:
            rd = csv.reader(f)
            header = next(rd)
            idx, buf, finished = 0, [], True
            nxt = e.get("next_chunk", 0)

            def flush():
                nonlocal budget
                imp, dup = upload_chunk(api_key, buf, header, f"{os.path.basename(e['relpath'])}_c{idx + 1}.csv")
                e["imported"] = e.get("imported", 0) + imp
                e["duplicates"] = e.get("duplicates", 0) + dup
                e["next_chunk"] = idx + 1
                m["rows_uploaded"] += imp
                budget -= len(buf)
                log(f"  chunk {idx + 1} rows={len(buf)} imported={imp} dupes={dup}")
                save_manifest(m)
                time.sleep(CHUNK_SLEEP)

            try:
                for row in rd:
                    buf.append(row)
                    if len(buf) >= CHUNK_SIZE:
                        if idx >= nxt:
                            if budget <= 0:
                                finished = False
                                break
                            flush()
                        idx, buf = idx + 1, []
                if finished and buf and idx >= nxt:
                    flush()
            except RuntimeError as ex:
                if "INGESTION_PAUSED" in str(ex):
                    log("ABORT: ingestion_paused returned by API")
                    save_manifest(m)
                    return "paused"
                e["last_error"] = str(ex)[:200]
                e["errors"] = e.get("errors", 0) + 1
                log(f"  ERROR {e['relpath']}: {ex}")
                save_manifest(m)
                continue
        if finished:
            e["state"] = "done"
            e["finished_at"] = datetime.now(timezone.utc).isoformat()
            os.remove(path)  # keep inbox bounded; manifest remembers it forever
            log(f"DONE {e['relpath']} imported={e.get('imported', 0)} dupes={e.get('duplicates', 0)}")
        save_manifest(m)
    return "ok"


# ---------------------------------------------------------------- main
def status(m):
    c = {}
    for v in m["files"].values():
        c[v["state"]] = c.get(v["state"], 0) + 1
    print(json.dumps({"states": c, "rows_uploaded": m["rows_uploaded"],
                      "paused": os.path.exists(PAUSE_FILE) or os.environ.get("LEADSAYS_FEEDER_PAUSED") == "1"}))


def main():
    m = load_manifest()
    if "--status" in sys.argv:
        return status(m)
    if os.environ.get("LEADSAYS_FEEDER_PAUSED") == "1" or os.path.exists(PAUSE_FILE):
        log("PAUSED (kill switch) - exiting")
        return
    lock = open(os.path.join(STATE, ".lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("another run in progress - exiting")
        return
    dry = "--dry-run" in sys.argv
    api_key = vault("API_SECRET_KEY_NEXT")  # new master (rotation 2026-12)
    # 1. upload anything already downloaded first (drain before fetching more)
    if not dry and upload_files(m, api_key) == "paused":
        return
    # 2. download more if inbox has room
    inbox_n = sum(1 for v in m["files"].values() if v["state"] in ("downloaded", "uploading"))
    free_gb = os.statvfs(INBOX).f_bavail * os.statvfs(INBOX).f_frsize / 1e9
    if inbox_n >= INBOX_MAX_FILES or free_gb < MIN_FREE_GB:
        log(f"inbox full or disk low (inbox={inbox_n}, free={free_gb:.1f}GB) - no new downloads")
        return
    ledger = db_ledger()
    s = login()
    got = 0
    for order, folder in enumerate(FOLDERS):
        if order >= 6 and any(v["state"] != "done" and v.get("order", 99) < 6 for v in m["files"].values()):
            break  # LinkedIn / PDL only after all earlier folders are fully processed
        files = list_dir(s, folder)
        # state "new" = reset for re-fetch (e.g. email-recovery re-feed): bypasses the ledger
        # and goes first. Safe because the ingest fills blank emails on fingerprint conflict
        # and never overwrites a populated one.
        refeed = [p for p in files if m["files"].get(p, {}).get("state") == "new"]
        new = refeed + [p for p in files if m["files"].get(p, {}).get("state") is None
                        and norm(p) not in ledger]
        for p in files:  # record already-ingested files so they are never retried
            if p not in m["files"] and norm(p) in ledger:
                m["files"][p] = {"state": "done", "order": order, "note": "in leads.source_file"}
        log(f"{folder}: {len(files)} files, {len(new)} new")
        for p in new:
            if got >= MAX_DL_PER_RUN or inbox_n + got >= INBOX_MAX_FILES:
                break
            local = local_name(p)
            if dry:
                log(f"DRY would download {p}")
                got += 1
                continue
            try:
                size = download(s, p, os.path.join(INBOX, local))
            except Exception as ex:
                log(f"download failed {p}: {type(ex).__name__} {str(ex)[:100]}")
                continue
            prev = m["files"].get(p, {})
            m["files"][p] = {"state": "downloaded", "relpath": p, "local": local, "order": order,
                             "bytes": size, "next_chunk": 0,
                             "downloaded_at": datetime.now(timezone.utc).isoformat()}
            if prev.get("state") == "new":  # keep audit trail of the reset
                m["files"][p].update({k: prev[k] for k in ("refeed_reset_at", "prior_imported", "prior_finished_at")
                                      if k in prev})
                m["files"][p]["refeed"] = True
            got += 1
            save_manifest(m)
            log(f"downloaded {p} ({size / 1e6:.1f} MB)")
            time.sleep(2)
        save_manifest(m)
        if got >= MAX_DL_PER_RUN:
            break
        if any(v["state"] != "done" for v in m["files"].values() if v.get("order") == order) or new:
            break  # finish this folder before opening the next
    # 3. use remaining row budget on what we just fetched
    if not dry:
        upload_files(m, api_key)
    status(m)


if __name__ == "__main__":
    main()
