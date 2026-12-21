"""Idempotent: reactivate leads wrongly soft-deleted by stale_cleanup.

Criteria: is_active=false AND website null/empty AND email_valid=true
AND do_not_contact=false AND enrichment_stage=0.
Uses DATABASE_URL / SUPABASE_DB_URL from env (never printed). Run with --dry-run to count only.
"""
import os
import sys

import psycopg2

WHERE = (
    "is_active = false AND (website IS NULL OR btrim(website) = '') "
    "AND email_valid IS TRUE AND COALESCE(do_not_contact, false) = false "
    "AND enrichment_stage = 0"
)


def main() -> int:
    dsn = os.environ.get("DATABASE_URL") or os.environ.get("SUPABASE_DB_URL")
    if not dsn:
        print("no DB url in env"); return 2
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("SET statement_timeout = '600s'")
    if "--dry-run" in sys.argv:
        cur.execute(f"SELECT count(*) FROM leads WHERE {WHERE}")
        print("would_reactivate", cur.fetchone()[0]); return 0
    cur.execute(f"UPDATE leads SET is_active = true, updated_at = now() WHERE {WHERE}")
    print("reactivated", cur.rowcount)
    return 0


if __name__ == "__main__":
    sys.exit(main())
