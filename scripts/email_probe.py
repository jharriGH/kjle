#!/usr/bin/env python3
"""Email-capture probe: drives real GMaps rows through the EXACT feeder path
(/csv/upload -> /csv/import with feeder.FM) against the live kjle-api, using a
unique marker source_file, then reports landed vs with-email.

Usage:
  email_probe.py run  <csv> [n=200] [--fresh]   # upload+import, report
  email_probe.py clean                          # delete all EMAILFIX_PROBE_* rows
--fresh : only use rows whose fingerprint is NOT already in leads (isolates
          the "dropped before insert" hypothesis from the conflict-skip one).
Secrets are read from the env / Brain vault / .env and never printed.
"""
import csv, io, os, re, sys, time, hashlib, importlib.util
import requests, psycopg2

csv.field_size_limit(sys.maxsize)
spec = importlib.util.spec_from_file_location("feeder", "/opt/kjle/scripts/leadsays_feeder/feeder.py")
feeder = importlib.util.module_from_spec(spec)
sys.modules["feeder"] = feeder
spec.loader.exec_module(feeder)


def dburl():
    for ln in open("/opt/kjle/.env"):
        if ln.startswith("DATABASE_URL="):
            return ln.split("=", 1)[1].strip().strip('"').strip("'")
    raise SystemExit("no DATABASE_URL")


def fp(phone, name):
    d = re.sub(r"\D", "", phone or "")
    if len(d) == 11 and d[0] == "1":
        d = d[1:]
    if len(d) != 10:
        return None
    n = re.sub(r"[^a-z0-9]", "", (name or "").lower())
    return hashlib.sha256(f"{d}:{n}".encode()).hexdigest()[:32]


def run(path, n, fresh, nullmode=False):
    conn = psycopg2.connect(dburl(), connect_timeout=15)
    cur = conn.cursor()
    rd = csv.DictReader(open(path, newline="", encoding="utf-8-sig", errors="replace"))
    header = rd.fieldnames
    cand = []
    for row in rd:
        e = (row.get("email") or "").strip()
        f = fp(row.get("phone"), row.get("name"))
        if "@" in e and f:
            cand.append((f, row))
        if len(cand) >= (n * 8 if (fresh or nullmode) else n):
            break
    fps = [c[0] for c in cand]
    cur.execute("select fingerprint, (email is not null and email<>'') from leads where fingerprint = any(%s)", (fps,))
    exist = dict(cur.fetchall())
    if fresh:
        cand = [c for c in cand if c[0] not in exist][:n]
    if nullmode:  # existing lead with blank email, incoming row has one
        cand = [c for c in cand if c[0] in exist and not exist[c[0]]][:n]
    pre_exist = sum(1 for f, _ in cand if f in exist)
    pre_exist_email = sum(1 for f, _ in cand if exist.get(f))
    marker = f"EMAILFIX_PROBE_{int(time.time())}.csv"
    rows = [[r.get(h, "") for h in header] for _, r in cand]
    print(f"marker={marker} sent={len(rows)} (all have valid-looking email) "
          f"fingerprint_already_in_leads={pre_exist} of_which_existing_has_email={pre_exist_email}")
    key = feeder.vault("API_SECRET_KEY_NEXT")
    imported, dups = feeder.upload_chunk(key, rows, header, marker)
    print(f"api: imported={imported} duplicates={dups}")
    if nullmode:
        cur.execute("select count(*) from leads where fingerprint=any(%s) and email is not null and email<>''", ([f for f, _ in cand],))
        print(f"NULLMODE sent={len(cand)} existing_null_email_leads_now_with_email={cur.fetchone()[0]}")
    cur.execute("select count(*), count(*) filter (where email is not null and email<>'') "
                "from leads where source_file=%s", (marker,))
    landed, with_email = cur.fetchone()
    print(f"RESULT landed={landed} landed_with_email={with_email}")
    if pre_exist and not nullmode:
        sent_fps = [f for f, _ in cand]
        cur.execute("select count(*) filter (where email is not null and email<>'') from leads where fingerprint=any(%s)", (sent_fps,))
        print(f"email now present across all sent fingerprints={cur.fetchone()[0]} of {len(sent_fps)}")
    conn.close()


def clean():
    conn = psycopg2.connect(dburl(), connect_timeout=15)
    cur = conn.cursor()
    cur.execute("delete from leads where source_file like 'EMAILFIX_PROBE_%'")
    print("deleted", cur.rowcount)
    conn.commit()
    conn.close()


if __name__ == "__main__":
    if sys.argv[1] == "clean":
        clean()
    else:
        a = [x for x in sys.argv[2:] if not x.startswith("--")]
        run(a[0], int(a[1]) if len(a) > 1 else 200, "--fresh" in sys.argv, "--nullmode" in sys.argv)
