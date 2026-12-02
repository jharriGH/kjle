"""
KJLE — OutreachEnginez dossier builder.

Pure functions that turn a `leads` row (+ latest outreach_findings) into the
dossier object returned by GET /kjle/v1/outreach/leads. Exposes existing KJLE
pain scoring / enrichment data; never recomputes scores.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Optional

DOSSIER_COLS = ",".join([
    "id", "business_name", "category", "niche_slug", "address", "city", "state", "zip",
    "lat", "lng", "timezone", "website", "source",
    "email", "email_status", "email_valid", "email_trust", "email_provider",
    "phone", "outscraper_phone", "do_not_contact", "form_status", "outreach_socials",
    "facebook_url", "instagram_url", "instagram_followers", "linkedin_url", "twitter_url",
    "website_reachable", "site_dead", "is_parked", "website_is_parked", "website_has_ssl",
    "mobile_friendly", "pagespeed_mobile", "pagespeed_desktop", "pagespeed_checked_at",
    "website_has_chat_widget", "has_chatbot", "website_chat_provider",
    "website_outdated_tech", "website_copyright_year", "site_copyright_year",
    "website_copyright_stale", "website_platform", "builder", "website_has_booking",
    "website_has_contact_form", "accessibility_score", "accessibility_violations",
    "accessibility_critical", "facebook_pixel", "google_pixel", "google_analytics",
    "ads_adwords", "seo_schema_present", "has_schema_markup", "website_has_sitemap",
    "website_noindex", "domain_expired", "domain_expiring_soon", "domain_age_days",
    "google_stars", "google_review_count", "g_maps_claimed_bool",
    "yelp_stars", "yelp_review_count", "facebook_stars", "facebook_review_count",
    "pain_score", "pain_score_website", "pain_score_reputation", "pain_score_seo",
    "pain_score_social", "pain_score_bizintel", "pain_score_version",
    "pain_score_computed_at", "firecrawl_owner_name", "last_contacted_at",
    "contact_count", "last_campaign_attached_at",
])

PAIN_DIMS = ("website", "reputation", "seo", "social", "bizintel")
MAX_TOP_PAINS = 5


def _num(v: Any) -> Optional[float]:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _has(v: Any) -> bool:
    return bool(v) and str(v).strip() != ""


def _chat(row: dict) -> Optional[bool]:
    v = row.get("website_has_chat_widget")
    return v if v is not None else row.get("has_chatbot")


def _website_reasons(row: dict) -> list[str]:
    out: list[str] = []
    if not _has(row.get("website")):
        return ["No website on file"]
    if row.get("site_dead") is True or row.get("website_reachable") is False:
        out.append("Website is down or unreachable")
    if row.get("is_parked") or row.get("website_is_parked"):
        out.append("Domain is parked, no real website")
    if row.get("website_has_ssl") is False:
        out.append("No SSL certificate (browsers flag the site as Not Secure)")
    if row.get("mobile_friendly") is False:
        out.append("Site is not mobile friendly")
    ps = _num(row.get("pagespeed_mobile"))
    if ps is not None and ps < 50:
        out.append(f"Slow on mobile (PageSpeed {int(ps)}/100)")
    if row.get("website_outdated_tech") is True:
        out.append("Outdated website technology")
    yr = row.get("website_copyright_year") or row.get("site_copyright_year")
    if row.get("website_copyright_stale") is True or (
        yr and int(yr) <= datetime.now(timezone.utc).year - 3
    ):
        out.append(f"Stale site (copyright {yr})" if yr else "Stale, rarely updated site")
    acc = _num(row.get("accessibility_score"))
    if acc is not None and acc < 70:
        viol = row.get("accessibility_violations")
        out.append(f"Accessibility problems (score {int(acc)}/100"
                   + (f", {viol} violations)" if viol else ")"))
    if _chat(row) is False:
        out.append("No chat widget to capture after-hours visitors")
    if row.get("website_has_booking") is False:
        out.append("No online booking")
    return out


def _reputation_reasons(row: dict) -> list[str]:
    out: list[str] = []
    n = row.get("google_review_count")
    if n is not None and n < 20:
        out.append(f"Only {n} Google reviews")
    stars = _num(row.get("google_stars"))
    if stars is not None and 0 < stars < 4.0:
        out.append(f"Low Google rating ({stars:g})")
    if row.get("g_maps_claimed_bool") is False:
        out.append("Google Business Profile is unclaimed")
    return out


def _seo_reasons(row: dict) -> list[str]:
    out: list[str] = []
    if not _has(row.get("website")):
        return out
    if row.get("seo_schema_present") is False or row.get("has_schema_markup") is False:
        out.append("No schema markup for local search")
    if row.get("website_has_sitemap") is False:
        out.append("No sitemap")
    if row.get("website_noindex") is True:
        out.append("Site is set to noindex (hidden from Google)")
    return out


def _social_reasons(row: dict) -> list[str]:
    out: list[str] = []
    if not any(_has(row.get(k)) for k in ("facebook_url", "instagram_url", "linkedin_url", "twitter_url")):
        out.append("No social media presence found")
    elif row.get("instagram_followers") is not None and row["instagram_followers"] < 200:
        out.append(f"Weak Instagram presence ({row['instagram_followers']} followers)")
    if row.get("facebook_pixel") is False and row.get("google_pixel") is False and _has(row.get("website")):
        out.append("No ad tracking pixels installed")
    return out


def _bizintel_reasons(row: dict) -> list[str]:
    out: list[str] = []
    if row.get("domain_expired") is True:
        out.append("Domain has expired")
    elif row.get("domain_expiring_soon") is True:
        out.append("Domain expiring soon")
    return out


_REASON_FNS = {
    "website": _website_reasons,
    "reputation": _reputation_reasons,
    "seo": _seo_reasons,
    "social": _social_reasons,
    "bizintel": _bizintel_reasons,
}


def build_top_pains(row: dict, limit: int = MAX_TOP_PAINS) -> list[dict]:
    """Human-readable pain reasons, ordered by the existing sub-score of each dimension."""
    dims = sorted(PAIN_DIMS, key=lambda d: -(_num(row.get(f"pain_score_{d}")) or 0.0))
    pains: list[dict] = []
    for dim in dims:
        sub = _num(row.get(f"pain_score_{dim}"))
        for reason in _REASON_FNS[dim](row):
            pains.append({"dimension": dim, "reason": reason, "dimension_score": sub})
            if len(pains) >= limit:
                return pains
    return pains


def _dedupe(seq: list) -> list:
    seen, out = set(), []
    for x in seq:
        if x is None:
            continue
        k = str(x).strip()
        if k and k not in seen:
            seen.add(k)
            out.append(k)
    return out


def latest_findings(rows: list[dict]) -> dict[str, dict[str, dict]]:
    """rows ordered newest-first -> {lead_id: {field: {value, source, seen_at}}}."""
    out: dict[str, dict[str, dict]] = {}
    for r in rows:
        per = out.setdefault(str(r["lead_id"]), {})
        if r["field"] not in per:
            per[r["field"]] = {"value": r.get("value"), "source": r.get("source"), "seen_at": r.get("seen_at")}
    return out


def format_dossier(row: dict, findings: Optional[dict[str, dict]] = None, business_key: Optional[str] = None) -> dict:
    f = findings or {}

    def fv(name):
        return (f.get(name) or {}).get("value")

    phones = _dedupe([row.get("phone"), row.get("outscraper_phone")] + list(fv("extra_phones") or []))
    return {
        "kjle_lead_id": str(row["id"]),
        "identity": {
            "business_name": row.get("business_name"),
            "owner_name": row.get("firecrawl_owner_name"),
            "category": row.get("category"),
            "niche_slug": row.get("niche_slug"),
            "address": row.get("address"),
            "city": row.get("city"),
            "state": row.get("state"),
            "zip": row.get("zip"),
            "lat": _num(row.get("lat")),
            "lng": _num(row.get("lng")),
            "tz": row.get("timezone"),
            "website": row.get("website"),
            "business_key": business_key,
            "source": row.get("source"),
        },
        "contact": {
            "email": row.get("email"),
            "email_status": row.get("email_status"),
            "email_valid": row.get("email_valid"),
            "email_trust": row.get("email_trust"),
            "email_provider": row.get("email_provider"),
            "page_emails": _dedupe(list(fv("page_emails") or [])),
            "phones": phones,
            "whatsapp": fv("whatsapp"),
            "contact_form_url": fv("contact_form_url"),
            "form_status": row.get("form_status") or fv("form_status"),
            "form_target_email": fv("form_target_email"),
            "do_not_contact": bool(row.get("do_not_contact")),
        },
        "socials": {
            "facebook_url": row.get("facebook_url"),
            "instagram_url": row.get("instagram_url"),
            "instagram_followers": row.get("instagram_followers"),
            "linkedin_url": row.get("linkedin_url"),
            "twitter_url": row.get("twitter_url"),
            "outreach_socials": row.get("outreach_socials"),
        },
        "site": {
            "has_website": _has(row.get("website")),
            "reachable": row.get("website_reachable"),
            "dead": row.get("site_dead") if row.get("site_dead") is not None else fv("site_dead"),
            "parked": bool(row.get("is_parked") or row.get("website_is_parked")),
            "ssl": row.get("website_has_ssl"),
            "mobile_friendly": row.get("mobile_friendly"),
            "pagespeed_mobile": row.get("pagespeed_mobile"),
            "pagespeed_desktop": row.get("pagespeed_desktop"),
            "has_chat_widget": _chat(row),
            "chat_provider": row.get("website_chat_provider"),
            "outdated_tech": row.get("website_outdated_tech"),
            "copyright_year": row.get("website_copyright_year") or row.get("site_copyright_year"),
            "platform": row.get("website_platform") or row.get("builder"),
            "has_booking": row.get("website_has_booking"),
            "has_contact_form": row.get("website_has_contact_form"),
            "accessibility_score": _num(row.get("accessibility_score")),
            "accessibility_violations": row.get("accessibility_violations"),
            "accessibility_critical": row.get("accessibility_critical"),
            "ad_pixels": {
                "facebook": row.get("facebook_pixel"),
                "google": row.get("google_pixel"),
                "google_analytics": row.get("google_analytics"),
                "adwords": row.get("ads_adwords"),
            },
            "domain_expired": row.get("domain_expired"),
            "domain_expiring_soon": row.get("domain_expiring_soon"),
        },
        "reviews": {
            "google_stars": _num(row.get("google_stars")),
            "google_review_count": row.get("google_review_count"),
            "google_profile_claimed": row.get("g_maps_claimed_bool"),
            "yelp_stars": _num(row.get("yelp_stars")),
            "yelp_review_count": row.get("yelp_review_count"),
            "facebook_stars": _num(row.get("facebook_stars")),
            "facebook_review_count": row.get("facebook_review_count"),
        },
        "pain": {
            "pain_score": _num(row.get("pain_score")),
            "website": _num(row.get("pain_score_website")),
            "reputation": _num(row.get("pain_score_reputation")),
            "seo": _num(row.get("pain_score_seo")),
            "social": _num(row.get("pain_score_social")),
            "bizintel": _num(row.get("pain_score_bizintel")),
            "version": row.get("pain_score_version"),
            "computed_at": row.get("pain_score_computed_at"),
            "top_pains": build_top_pains(row),
        },
        "outreach": {
            "last_contacted_at": row.get("last_contacted_at"),
            "contact_count": row.get("contact_count"),
            "last_campaign_attached_at": row.get("last_campaign_attached_at"),
        },
        "findings": f,
        "distance_miles": row.get("_distance_miles"),
    }


def haversine_miles(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 3958.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def bounding_box(lat: float, lng: float, radius_miles: float) -> tuple[float, float, float, float]:
    dlat = radius_miles / 69.0
    dlng = radius_miles / max(69.0 * math.cos(math.radians(lat)), 1e-6)
    return lat - dlat, lat + dlat, lng - dlng, lng + dlng
