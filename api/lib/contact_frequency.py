"""Contact-frequency rule + vertical grouping for OEz eligible-for-campaign.

CONTACT-FREQUENCY RULE (Jim, 2026-12-10):
  * one message per business PER PRODUCT per 90 days
  * at most one message from ANY KJE product per business per 30 days
  * DNC / opt-outs are global and permanent (enforced by callers via
    do_not_contact / dnc_status, see DNC_BLOCKED_STATUSES)

Source of truth for contact history: lead_campaign_history (lead_id, product,
contacted_at) plus the denormalised leads.last_contacted_at. No new schema.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Tuple

PER_PRODUCT_WINDOW_DAYS = 90
ANY_PRODUCT_WINDOW_DAYS = 30

DNC_BLOCKED_STATUSES = (
    "fed_dnc_flagged",
    "tcpa_litigator_flagged",
    "searchbug_dnc",
    "internal_suppression",
    "leadcrap_filtered",
)

# ── vertical grouping (leads.niche_slug -> OEz priority vertical) ─────────────
# Priority order = export order.
VERTICAL_ORDER = [
    "construction_contractors",
    "retail",
    "real_estate",
    "medical_health",
    "restaurant_food",
]

VERTICAL_NICHES: Dict[str, Tuple[str, ...]] = {
    "construction_contractors": (
        "general_contractor", "contractor", "construction_company", "roofing",
        "roofing_service", "hvac", "plumbing", "plumber", "concrete",
        "electrician", "home_services", "landscape_gardener", "tree_service",
    ),
    "retail": ("retail",),
    "real_estate": ("realestate", "property_management_company"),
    "medical_health": (
        "dental", "dentist", "medical_spa", "chiropractor", "veterinarian",
        "massage_therapist",
    ),
    "restaurant_food": ("restaurant",),
}

_NICHE_TO_VERTICAL = {n: v for v, ns in VERTICAL_NICHES.items() for n in ns}


def vertical_for_niche(niche_slug: Optional[str]) -> Optional[str]:
    return _NICHE_TO_VERTICAL.get((niche_slug or "").strip().lower())


def niches_for_vertical(vertical: str) -> List[str]:
    """Accepts a group slug (construction_contractors) or a raw niche_slug."""
    v = (vertical or "").strip().lower()
    return list(VERTICAL_NICHES.get(v, (v,)))


def _parse(ts) -> Optional[datetime]:
    if not ts:
        return None
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def fetch_contact_summary(db, lead_ids: Iterable[str], lead_last_contacted: Optional[Dict[str, str]] = None) -> Dict[str, dict]:
    """{lead_id: {"last_contacted_at": iso|None, "last_contacted_by_product": {product: iso}}}.

    last_contacted_at is the max across ANY product (history rows and
    leads.last_contacted_at). Raises on DB failure so callers can fail CLOSED.
    """
    ids = list({i for i in lead_ids if i})
    out: Dict[str, dict] = {i: {"last_contacted_at": None, "last_contacted_by_product": {}} for i in ids}
    for i, ts in (lead_last_contacted or {}).items():
        if i in out and ts:
            out[i]["last_contacted_at"] = ts
    for start in range(0, len(ids), 200):
        chunk = ids[start:start + 200]
        page = 0
        while True:
            rows = (
                db.table("lead_campaign_history")
                .select("lead_id, product, contacted_at")
                .in_("lead_id", chunk)
                .order("id")
                .range(page * 1000, page * 1000 + 999)
                .execute().data or []
            )
            for r in rows:
                s = out.get(str(r["lead_id"]))
                if s is None or not r.get("contacted_at"):
                    continue
                prod = (r.get("product") or "unknown").lower()
                cur = s["last_contacted_by_product"].get(prod)
                if cur is None or _parse(r["contacted_at"]) > _parse(cur):
                    s["last_contacted_by_product"][prod] = r["contacted_at"]
                cur_any = s["last_contacted_at"]
                if cur_any is None or _parse(r["contacted_at"]) > _parse(cur_any):
                    s["last_contacted_at"] = r["contacted_at"]
            if len(rows) < 1000:
                break
            page += 1
    return out


def violates_frequency_rule(summary: dict, product: Optional[str], now: Optional[datetime] = None) -> Optional[str]:
    """Return the violated rule name ('any_product_30d' | 'per_product_90d') or None."""
    now = now or datetime.now(timezone.utc)
    last_any = _parse(summary.get("last_contacted_at"))
    if last_any and last_any > now - timedelta(days=ANY_PRODUCT_WINDOW_DAYS):
        return "any_product_30d"
    if product:
        last_p = _parse((summary.get("last_contacted_by_product") or {}).get(product.strip().lower()))
        if last_p and last_p > now - timedelta(days=PER_PRODUCT_WINDOW_DAYS):
            return "per_product_90d"
    return None
