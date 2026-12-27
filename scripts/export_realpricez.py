#!/usr/bin/env python3
"""RealPricez export — 13-column lead CSV.

  python scripts/export_realpricez.py --count 50 --out exports/realpricez_pilot_50.csv

Columns (exact order):
  domain,company,country,timezone,emails,phones,whatsapp,messenger,instagram,
  address,owner_name,linkedin,yelp

Selection / exclusions (all applied; read-only against the DB):
  * is_active, has a website (domain), has a TrueList-VALIDATED email (email_status='valid').
    Unvalidated / harvested-but-unchecked emails are never exported.  --allow-unvalidated-email
    lifts this (emails column is then blank for non-valid rows).
  * not do_not_contact, dnc_status not in DNC_BLOCKED_STATUSES
  * email not in email_suppressions (unsubscribed / bounced / complained / manual)
  * phone not in dnc_suppressions
  * not in an active OEz campaign (lead_campaign_history product='oez' inside the 90d window,
    same helper as /leads/eligible-for-campaign)
  * non-business phones dropped (blanked): not a valid NANP number, 555-01xx fictional,
    all-same-digit, or shared by >1 selected lead (switchboard/agent numbers). The lead is
    still exported if it has a valid email; use --require-phone to drop it instead.
  * US first (country in US/USA/United States, or a 2-letter US state); non-US only fills
    the remainder unless --us-only.
  * de-duplicated on domain and on email (same email on multiple companies = contamination).

Env: SUPABASE_URL, SUPABASE_SERVICE_KEY (service_role).
"""
from __future__ import annotations

import argparse
import csv
import os
import re
import sys
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

COLUMNS = ["domain", "company", "country", "timezone", "emails", "phones", "whatsapp",
           "messenger", "instagram", "address", "owner_name", "linkedin", "yelp"]

SELECT = ("id, website, business_name, country, timezone, email, email_status, phone, whatsapp, "
          "messenger, instagram_url, address, city, state, zip, owner_name, linkedin_url, yelp_url, "
          "do_not_contact, dnc_status, last_contacted_at")

_US_COUNTRY = {"us", "usa", "united states", "united states of america"}
_US_STATES = set("AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ "
                 "NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC".split())
_OEZ_PRODUCT = "oez"


def domain_of(website: Optional[str]) -> str:
    w = (website or "").strip()
    if not w:
        return ""
    host = urlsplit(w if "//" in w else f"//{w}").hostname or ""
    host = host.lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def is_us(row: dict) -> bool:
    c = (row.get("country") or "").strip().lower()
    if c:
        return c in _US_COUNTRY
    return (row.get("state") or "").strip().upper() in _US_STATES


def nanp_digits(raw: Optional[str]) -> Optional[str]:
    d = re.sub(r"\D", "", raw or "")
    if len(d) == 11 and d.startswith("1"):
        d = d[1:]
    return d if len(d) == 10 else None


def is_business_phone(raw: Optional[str]) -> bool:
    d = nanp_digits(raw)
    if not d or d[0] in "01" or d[3] in "01":
        return False
    if d[3:6] == "555" and d[6:8] == "01":      # 555-01xx fictional range
        return False
    if len(set(d)) == 1 or d[3:] in ("0000000", "1234567"):
        return False
    return True


def full_address(row: dict) -> str:
    a = (row.get("address") or "").strip()
    tail = ", ".join(x for x in [(row.get("city") or "").strip(),
                                 " ".join(x for x in [(row.get("state") or "").strip(),
                                                      (row.get("zip") or "").strip()] if x)] if x)
    if a and tail and tail.split(",")[0].lower() not in a.lower():
        return f"{a}, {tail}"
    return a or tail


def _social(v: Optional[str]) -> str:
    v = (v or "").strip()
    return "" if v.lower() == "widget" else v      # widget-only marker has no outreach value


def build_row(r: dict, phone_ok: bool, email_ok: bool) -> dict:
    d = nanp_digits(r.get("phone"))
    return {
        "domain": domain_of(r.get("website")),
        "company": (r.get("business_name") or "").strip(),
        "country": (r.get("country") or "").strip() or ("US" if is_us(r) else ""),
        "timezone": (r.get("timezone") or "").strip(),
        "emails": (r.get("email") or "").strip().lower() if email_ok else "",
        "phones": f"+1{d}" if (phone_ok and d) else "",
        "whatsapp": _social(r.get("whatsapp")),
        "messenger": _social(r.get("messenger")),
        "instagram": (r.get("instagram_url") or "").strip(),
        "address": full_address(r),
        "owner_name": (r.get("owner_name") or "").strip(),
        "linkedin": (r.get("linkedin_url") or "").strip(),
        "yelp": (r.get("yelp_url") or "").strip(),
    }


def _chunks(seq: list, n: int) -> Iterable[list]:
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _make_db():
    from supabase import create_client
    return create_client(os.environ["SUPABASE_URL"].strip(), os.environ["SUPABASE_SERVICE_KEY"].strip())


def _suppressed_emails(db, emails: list[str]) -> set[str]:
    out: set[str] = set()
    for ch in _chunks(sorted(set(emails)), 150):
        for r in db.table("email_suppressions").select("email").in_("email", ch).execute().data or []:
            out.add((r.get("email") or "").lower())
    return out


def _suppressed_phones(db, phones: list[str]) -> set[str]:
    forms = []
    for p in phones:
        d = nanp_digits(p)
        if d:
            forms += [f"+1{d}", d, f"1{d}"]
    out: set[str] = set()
    for ch in _chunks(sorted(set(forms)), 150):
        for r in db.table("dnc_suppressions").select("phone").in_("phone", ch).execute().data or []:
            d = nanp_digits(r.get("phone"))
            if d:
                out.add(d)
    return out


def _in_active_oez(db, rows: list[dict]) -> set[str]:
    from api.lib.contact_frequency import fetch_contact_summary, violates_frequency_rule
    ids = [str(r["id"]) for r in rows]
    sums = fetch_contact_summary(db, ids, {str(r["id"]): r.get("last_contacted_at") for r in rows})  # raises -> fail closed
    return {i for i, s in sums.items() if violates_frequency_rule(s, _OEZ_PRODUCT) == "per_product_90d"}


def export(db, count: int, out_path: str, us_only: bool = False, require_phone: bool = False,
           allow_unvalidated_email: bool = False, niche: Optional[str] = None, page_size: int = 500) -> dict:
    from api.lib.contact_frequency import DNC_BLOCKED_STATUSES
    stats = {k: 0 for k in ("scanned", "dnc", "email_suppressed", "phone_suppressed", "oez_active",
                            "dup_domain", "dup_email", "no_phone", "no_domain")}
    rows_out: list[dict] = []
    seen_domains: set[str] = set()
    seen_emails: set[str] = set()
    phone_use: dict[str, int] = {}

    def make_query(pass_us: bool):
        q = db.table("leads").select(SELECT).eq("is_active", True).not_.is_("website", "null").neq("website", "")
        if not allow_unvalidated_email:
            q = q.eq("email_status", "valid")
        if niche:
            q = q.eq("niche_slug", niche)
        if pass_us:
            q = q.in_("country", ["US", "USA", "United States", "us"])
        return q

    passes = [True] if us_only else [True, False]
    for pass_us in passes:
        last_id = None
        while len(rows_out) < count:
            q = make_query(pass_us).order("id").limit(page_size)
            if last_id is not None:
                q = q.gt("id", last_id)
            page = q.execute().data or []
            if not page:
                break
            last_id = page[-1]["id"]
            stats["scanned"] += len(page)
            if not pass_us:
                page = [r for r in page if not (r.get("country") or "").strip().lower() in _US_COUNTRY]
            page = [r for r in page if r.get("do_not_contact") is not True
                    and (r.get("dnc_status") or "") not in DNC_BLOCKED_STATUSES] if page else []
            if not page:
                continue
            sup_e = _suppressed_emails(db, [r["email"].lower() for r in page if r.get("email")])
            sup_p = _suppressed_phones(db, [r["phone"] for r in page if r.get("phone")])
            oez = _in_active_oez(db, page)
            for r in page:
                if len(rows_out) >= count:
                    break
                dom = domain_of(r.get("website"))
                em = (r.get("email") or "").strip().lower()
                if not dom:
                    stats["no_domain"] += 1; continue
                if em and em in sup_e:
                    stats["email_suppressed"] += 1; continue
                d = nanp_digits(r.get("phone"))
                if d and d in sup_p:
                    stats["phone_suppressed"] += 1; continue
                if str(r["id"]) in oez:
                    stats["oez_active"] += 1; continue
                if dom in seen_domains:
                    stats["dup_domain"] += 1; continue
                if em and em in seen_emails:
                    stats["dup_email"] += 1; continue
                phone_ok = is_business_phone(r.get("phone"))
                if require_phone and not phone_ok:
                    stats["no_phone"] += 1; continue
                email_ok = bool(em) and r.get("email_status") == "valid"
                seen_domains.add(dom)
                if em:
                    seen_emails.add(em)
                if phone_ok:
                    phone_use[d] = phone_use.get(d, 0) + 1
                rows_out.append(build_row(r, phone_ok, email_ok))
        if len(rows_out) >= count:
            break

    # shared phone numbers (switchboards / agent numbers) are not business-direct lines
    for row in rows_out:
        p = row["phones"]
        if p and phone_use.get(p[2:], 0) > 1:
            row["phones"] = ""

    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        w.writerows(rows_out)
    stats.update(rows=len(rows_out), path=out_path,
                 with_whatsapp=sum(1 for r in rows_out if r["whatsapp"]),
                 with_messenger=sum(1 for r in rows_out if r["messenger"]),
                 with_owner=sum(1 for r in rows_out if r["owner_name"]),
                 with_yelp=sum(1 for r in rows_out if r["yelp"]))
    return stats


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--count", type=int, default=50, help="max leads to export (default 50 = pilot)")
    ap.add_argument("--out", default=None, help="output CSV path (default exports/realpricez_<count>.csv)")
    ap.add_argument("--niche", default=None, help="optional niche_slug filter")
    ap.add_argument("--us-only", action="store_true")
    ap.add_argument("--require-phone", action="store_true")
    ap.add_argument("--allow-unvalidated-email", action="store_true")
    a = ap.parse_args()
    out = a.out or f"exports/realpricez_{a.count}.csv"
    stats = export(_make_db(), a.count, out, a.us_only, a.require_phone, a.allow_unvalidated_email, a.niche)
    print(stats)
    return 0 if stats["rows"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
