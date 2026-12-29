#!/usr/bin/env python3
"""KJ Routerz WhatsApp pilot export (spec: Brain card 8449, confirmed by KJ Routerz SC).

  python scripts/export_routerz_whatsapp.py --require-whatsapp --count 50 \
      --out exports/routerz_whatsapp_pilot_50.csv [--mark-sent]

Schema (final, exact order):
  domain,company,country,timezone,emails,phones,whatsapp,messenger,instagram
  * whatsapp = normalized +E.164 (phone-carrying wa.me/<digits> only); phones/emails ";"-joined,
    WhatsApp number is also added to phones. country ISO-2 (US default). messenger = m.me link,
    instagram = handle (both optional).

--require-whatsapp: only leads whose stored whatsapp carries a phone number (widget / wa.link
markers are ignored).

Exclusions: inactive; do_not_contact / blocked dnc_status; email_suppressions; dnc_suppressions
(WhatsApp number + phone); active OEz campaign (90d window); non-business numbers; parked sites and
directories/marketplaces; same WhatsApp number on >3 domains; non-+1 numbers (US pilot); sensitive
intake (hospital/clinic/law/government); already sent to Routerz (sent_to_routerz_at).
Never contacts any lead. Read-only unless --mark-sent.

Env: SUPABASE_URL, SUPABASE_SERVICE_KEY.
"""
from __future__ import annotations

import argparse
import csv
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from api.lib.scan_fields import whatsapp_e164  # noqa: E402
import export_realpricez as base  # noqa: E402

COLUMNS = ["domain", "company", "country", "timezone", "emails", "phones", "whatsapp", "messenger", "instagram"]
SELECT = ("id, website, business_name, country, state, timezone, email, email_status, phone, whatsapp, "
          "messenger, instagram, instagram_url, niche_slug, category, is_parked, website_is_parked, "
          "do_not_contact, dnc_status, last_contacted_at, sent_to_routerz_at")
MAX_DOMAINS_PER_WA = 3

_DIRECTORY = re.compile(
    r"(^|\.)(yelp|yellowpages|facebook|instagram|linkedin|twitter|x|tiktok|youtube|google|bing|mapquest|"
    r"angi|angieslist|homeadvisor|thumbtack|bbb|manta|nextdoor|houzz|porch|expertise|buildzoom|"
    r"chamberofcommerce|superpages|citysearch|foursquare|tripadvisor|groupon|opentable|booksy|vagaro|"
    r"fresha|mindbodyonline|squareup|square|wixsite|weebly|business|godaddysites|linktr|linktree|"
    r"beacons|carrd|etsy|amazon|ebay|shopify|myshopify|doordash|ubereats|grubhub|zillow|realtor|"
    r"trulia|redfin|healthgrades|zocdoc|avvo|justia|findlaw|lawyers|martindale|nolo|"
    r"whatsapp|wa)\.(com|me|co|net|org|link|io|us)$", re.I)
_SENSITIVE = re.compile(
    r"\b(hospital|clinic|medical\s+center|health\s+system|urgent\s+care|law\s+(office|firm|group)s?|"
    r"attorneys?|lawyers?|legal\s+services|city\s+of|county\s+of|state\s+of|department\s+of|"
    r"police|sheriff|fire\s+department|municipal)\b", re.I)
_SENSITIVE_NICHE = re.compile(r"hospital|clinic|medical|law|attorney|legal|government|municipal|court", re.I)
_SENSITIVE_DOMAIN = re.compile(r"\.(gov|mil)(\.[a-z]{2})?$|(^|[.\-])(hospital|clinic|lawfirm|attorneys?)([.\-]|s?\.)", re.I)


def is_directory(domain: str) -> bool:
    return bool(_DIRECTORY.search(domain))


def is_sensitive(row: dict, domain: str) -> bool:
    return bool(_SENSITIVE.search(row.get("business_name") or "")
                or _SENSITIVE_NICHE.search(f"{row.get('niche_slug') or ''} {row.get('category') or ''}")
                or _SENSITIVE_DOMAIN.search(domain))


def us_wa_digits(e164: Optional[str]) -> Optional[str]:
    """10-digit NANP business number behind a +1 E.164 WhatsApp number, else None."""
    if not e164 or not e164.startswith("+1") or len(e164) != 12:
        return None
    d = e164[2:]
    return d if base.is_business_phone(d) else None


def ig_handle(row: dict) -> str:
    h = (row.get("instagram") or "").strip()
    if not h:
        m = re.search(r"instagram\.com/([A-Za-z0-9._]+)", row.get("instagram_url") or "")
        h = m.group(1) if m else ""
    h = h.rstrip("/").split("/")[-1].lstrip("@")
    return "" if h.lower() in ("p", "explore", "accounts", "reel", "share") else h


def messenger_val(row: dict) -> str:
    v = (row.get("messenger") or "").strip()
    return "" if v.lower() == "widget" else v


def build_row(r: dict, wa: str, email_ok: bool) -> dict:
    phones = []
    d = base.nanp_digits(r.get("phone"))
    if d and base.is_business_phone(r.get("phone")):
        phones.append(f"+1{d}")
    if wa not in phones:
        phones.append(wa)
    c = (r.get("country") or "").strip().upper()
    return {
        "domain": base.domain_of(r.get("website")),
        "company": (r.get("business_name") or "").strip(),
        "country": "" if c in ("", "US", "USA", "UNITED STATES") else c[:2],   # blank = US
        "timezone": (r.get("timezone") or "").strip(),
        "emails": (r.get("email") or "").strip().lower() if email_ok else "",
        "phones": ";".join(phones),
        "whatsapp": wa,
        "messenger": messenger_val(r),
        "instagram": ig_handle(r),
    }


def _wa_domain_counts(db, was: list[str]) -> dict[str, int]:
    """Distinct domains per stored whatsapp value across ALL active leads."""
    out: dict[str, set] = {}
    for ch in base._chunks(sorted(set(was)), 100):
        for r in db.table("leads").select("website, whatsapp").in_("whatsapp", ch).execute().data or []:
            out.setdefault(r["whatsapp"], set()).add(base.domain_of(r.get("website")))
    return {k: len(v) for k, v in out.items()}


def export(db, count: int, out_path: str, require_whatsapp: bool = True, mark_sent: bool = False,
           page_size: int = 500) -> dict:
    from api.lib.contact_frequency import DNC_BLOCKED_STATUSES
    keys = ("scanned", "no_whatsapp", "not_us_number", "dnc", "email_suppressed", "phone_suppressed",
            "oez_active", "parked_or_directory", "sensitive", "wa_on_many_domains", "already_sent",
            "dup_domain", "dup_whatsapp", "no_domain")
    st = {k: 0 for k in keys}
    rows_out: list[dict] = []
    ids_out: list = []
    seen_dom: set[str] = set()
    seen_wa: set[str] = set()
    last_id = None
    while len(rows_out) < count:
        q = (db.table("leads").select(SELECT).eq("is_active", True).not_.is_("website", "null")
             .neq("website", "").in_("country", ["US", "USA", "United States", "us"]))
        if require_whatsapp:
            q = q.like("whatsapp", "https://wa.me/%")
        q = q.order("id").limit(page_size)
        if last_id is not None:
            q = q.gt("id", last_id)
        page = q.execute().data or []
        if not page:
            break
        last_id = page[-1]["id"]
        st["scanned"] += len(page)
        cand = []
        for r in page:
            if r.get("sent_to_routerz_at"):
                st["already_sent"] += 1; continue
            if r.get("do_not_contact") is True or (r.get("dnc_status") or "") in DNC_BLOCKED_STATUSES:
                st["dnc"] += 1; continue
            wa = whatsapp_e164(r.get("whatsapp"))
            if not wa:
                st["no_whatsapp"] += 1; continue
            if not us_wa_digits(wa):
                st["not_us_number"] += 1; continue
            dom = base.domain_of(r.get("website"))
            if not dom:
                st["no_domain"] += 1; continue
            if r.get("is_parked") or r.get("website_is_parked") or is_directory(dom):
                st["parked_or_directory"] += 1; continue
            if is_sensitive(r, dom):
                st["sensitive"] += 1; continue
            cand.append((r, wa, dom))
        if not cand:
            continue
        rs = [c[0] for c in cand]
        sup_e = base._suppressed_emails(db, [r["email"].lower() for r in rs if r.get("email")])
        sup_p = base._suppressed_phones(db, [r["phone"] for r in rs if r.get("phone")] + [c[1] for c in cand])
        oez = base._in_active_oez(db, rs)          # raises -> fail closed
        counts = _wa_domain_counts(db, [r["whatsapp"] for r in rs])
        for r, wa, dom in cand:
            if len(rows_out) >= count:
                break
            em = (r.get("email") or "").strip().lower()
            if em and em in sup_e:
                st["email_suppressed"] += 1; continue
            if us_wa_digits(wa) in sup_p or (base.nanp_digits(r.get("phone")) in sup_p):
                st["phone_suppressed"] += 1; continue
            if str(r["id"]) in oez:
                st["oez_active"] += 1; continue
            if counts.get(r["whatsapp"], 1) > MAX_DOMAINS_PER_WA:
                st["wa_on_many_domains"] += 1; continue
            if dom in seen_dom:
                st["dup_domain"] += 1; continue
            if wa in seen_wa:
                st["dup_whatsapp"] += 1; continue
            seen_dom.add(dom); seen_wa.add(wa)
            rows_out.append(build_row(r, wa, bool(em) and r.get("email_status") == "valid"))
            ids_out.append(r["id"])

    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        w.writerows(rows_out)
    if mark_sent and ids_out:
        now = datetime.now(timezone.utc).isoformat()
        for ch in base._chunks(ids_out, 100):
            db.table("leads").update({"sent_to_routerz_at": now}).in_("id", ch).execute()
    st.update(rows=len(rows_out), path=out_path, marked_sent=len(ids_out) if mark_sent else 0)
    return st


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--count", type=int, default=50)
    ap.add_argument("--out", default="exports/routerz_whatsapp_pilot_50.csv")
    ap.add_argument("--require-whatsapp", action="store_true", help="only leads whose whatsapp carries a phone")
    ap.add_argument("--mark-sent", action="store_true", help="set sent_to_routerz_at on exported leads")
    a = ap.parse_args()
    if not a.require_whatsapp:
        ap.error("--require-whatsapp is required for the Routerz WhatsApp pilot")
    stats = export(base._make_db(), a.count, a.out, True, a.mark_sent)
    print(stats)
    return 0 if stats["rows"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
