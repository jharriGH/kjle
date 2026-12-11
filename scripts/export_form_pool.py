#!/usr/bin/env python3
"""Ranked export of the contact-form pool (OEz card 4750, item b).

Pool: leads.website_has_contact_form = true AND is_active AND NOT do_not_contact.
Ranked by pain_score desc within vertical; priority verticals first
(Construction/Contractors, Retail, Real Estate, Medical/Health, Restaurant/Food),
then everything else. Writes BOTH CSV and JSON (array) and prints the row count.

Usage: DATABASE_URL=... python3 scripts/export_form_pool.py [out_dir]
Default out_dir: /opt/kjle/exports/form_pool   (files: form_pool_ranked.csv/.json)
Read-only. Streams via a server-side cursor (constant memory).
"""
import csv
import json
import os
import sys
from datetime import datetime, timezone

import psycopg2

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from api.lib.contact_frequency import VERTICAL_NICHES, VERTICAL_ORDER  # noqa: E402

COLS = ["kjle_lead_id", "website", "vertical", "category", "pain_score", "city", "state",
        "website_status", "website_checked_at", "last_liveness_signal", "rank_in_vertical"]


def build_sql() -> str:
    whens, prio = [], []
    for i, v in enumerate(VERTICAL_ORDER):
        nl = ",".join("'" + n + "'" for n in VERTICAL_NICHES[v])
        whens.append(f"WHEN niche_slug IN ({nl}) THEN '{v}'")
        prio.append(f"WHEN niche_slug IN ({nl}) THEN {i}")
    return f"""
WITH pool AS (
  SELECT id, website, niche_slug, pain_score, city, state, website_status, website_checked_at,
         CASE {' '.join(whens)} ELSE COALESCE(NULLIF(niche_slug,''),'unclassified') END AS vertical,
         CASE {' '.join(prio)} ELSE 99 END AS vprio
  FROM leads
  WHERE website_has_contact_form IS TRUE AND is_active IS TRUE
    AND COALESCE(do_not_contact, false) = false
)
SELECT id::text, website, vertical, niche_slug, pain_score, city, state, website_status,
       website_checked_at,
       CASE WHEN website_status IS NULL THEN NULL
            ELSE website_status || ' @ ' || COALESCE(to_char(website_checked_at AT TIME ZONE 'UTC','YYYY-MM-DD'),'unknown') END,
       ROW_NUMBER() OVER (PARTITION BY vertical ORDER BY pain_score DESC NULLS LAST, id)
FROM pool
ORDER BY vprio, vertical, pain_score DESC NULLS LAST, id
"""


def main() -> int:
    out_dir = sys.argv[1] if len(sys.argv) > 1 else "/opt/kjle/exports/form_pool"
    os.makedirs(out_dir, exist_ok=True)
    csv_path = os.path.join(out_dir, "form_pool_ranked.csv")
    json_path = os.path.join(out_dir, "form_pool_ranked.json")
    conn = psycopg2.connect(os.environ["DATABASE_URL"])
    conn.set_session(readonly=True)
    cur = conn.cursor(name="form_pool_export")
    cur.itersize = 5000
    cur.execute(build_sql())
    n = 0
    by_vertical: dict = {}
    with open(csv_path, "w", newline="") as fc, open(json_path, "w") as fj:
        w = csv.writer(fc)
        w.writerow(COLS)
        fj.write('{"generated_at": "%s", "rows": [\n' % datetime.now(timezone.utc).isoformat(timespec="seconds"))
        for r in cur:
            row = [("" if v is None else (v.isoformat() if hasattr(v, "isoformat") else v)) for v in r]
            w.writerow(row)
            obj = {c: (None if v == "" else v) for c, v in zip(COLS, row)}
            fj.write(("," if n else "") + json.dumps(obj, separators=(",", ":"), default=float) + "\n")
            by_vertical[r[2]] = by_vertical.get(r[2], 0) + 1
            n += 1
        fj.write("]}\n")
    print(json.dumps({"rows": n, "csv": csv_path, "json": json_path,
                      "top_verticals": {v: by_vertical.get(v, 0) for v in VERTICAL_ORDER}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
