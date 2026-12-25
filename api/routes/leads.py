"""
KJLE API — Lead Routes
GET  /kjle/v1/leads              — list leads (paginated, filterable)
GET  /kjle/v1/leads/{id}         — single lead
GET  /kjle/v1/leads/search       — full-text search
PATCH /kjle/v1/leads/{id}        — update lead fields
DELETE /kjle/v1/leads/{id}       — soft delete (sets is_active=false)
"""
import logging
import os

import asyncio
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel
from typing import List, Optional
from ..database import get_db
from ..lib.concurrency import run_write

_logger = logging.getLogger(__name__)

from ..lib.key_gate import require_read_key, require_scope
router = APIRouter()

# Dynamic-filter whitelist: only these columns may be filtered via the `filters` param.
# Curated ~70 targeting columns; excludes internal keys, PII, raw dupes, free-text blobs.
DYNAMIC_FILTER_COLUMNS = {
    "state","city","zip","country","niche_slug","category",
    "pain_score","pain_score_website","pain_score_reputation","pain_score_seo","pain_score_social","pain_score_bizintel",
    "fit_demoenginez","fit_reputation","fit_schema_ranker","fit_voicedrop",
    "google_rank","google_stars","google_review_count","g_maps_claimed_bool",
    "yelp_stars","yelp_review_count",
    "facebook_stars","facebook_review_count","facebook_pixel","facebook_url",
    "instagram_verified","instagram_is_business","instagram_followers","instagram_following","instagram_media_count","instagram_avg_likes","instagram_avg_comments","instagram_url",
    "twitter_url","linkedin_url","linkedin_analytics",
    "google_pixel","criteo_pixel","google_analytics","ads_facebook","ads_instagram","ads_messenger","ads_yelp","ads_adwords",
    "domain_expires","domain_age_days","domain_expired","domain_expiring_soon",
    "uses_wordpress","uses_shopify","mobile_friendly","seo_schema_present","website_platform",
    "website_reachable","website_has_ssl","website_has_cta","website_has_contact_form","website_has_chat_widget","website_has_booking","website_has_testimonials","website_has_video","website_has_blog","website_blog_stale","website_copyright_stale","website_is_franchise","has_chatbot","is_parked",
    "website_has_privacy_policy","website_has_terms","website_has_cookie_consent","website_outdated_tech","website_missing_lang","website_has_skip_link",
    "website_img_alt_missing","website_h1_count","website_word_count","website_internal_page_count","website_meta_desc","website_has_sitemap","website_noindex",
    "has_phone_on_page","has_address_on_page","schema_types","last_audited_at",
    "schema_has_local_biz","schema_has_review","schema_has_faq","schema_has_service","has_schema_markup",
    "pagespeed_mobile","pagespeed_desktop","pagespeed_lcp","pagespeed_cls",
    "email_status","email_state","email_sub_state","email_valid",
    "contactable","do_not_contact","dnc_status",
    "segment_label","enrichment_stage","data_quality_score",
    "accessibility_score","accessibility_violations","accessibility_critical","accessibility_scanned_at",
}

# Every query param accepted by GET /leads. Unknown params -> 422 (no silent no-ops).
_LEADS_ALLOWED_PARAMS = frozenset({
    "niche_slug", "state", "city", "min_pain", "max_pain",
    "fit_demoenginez", "fit_reputation", "fit_schema_ranker", "fit_voicedrop",
    "enrichment_stage", "email_state", "email_sub_state", "email_status", "filters",
    "min_stars", "max_stars", "min_reviews", "max_reviews",
    "has_facebook", "has_instagram", "has_linkedin", "has_website", "ssl",
    "has_chatbot", "mobile_friendly", "parked", "has_schema_markup", "g_maps_claimed",
    "source", "is_active", "exclude_email_suppressed", "min_word_count", "min_internal_pages",
    "email_provider", "email_trust", "require_name_verified", "require_email_valid",
    "has_contact_form", "exclude_do_not_contact", "exclude_recently_contacted", "product",
    "page", "page_size", "order_by", "order_dir",
})

# Exact-count guard for the /leads total (seconds); falls back to the planner estimate on timeout.
LEADS_COUNT_TIMEOUT_S = 8.0

_LEADS_ORDERABLE = {"id","business_name","phone","email","website","city","state","niche_slug","pain_score","google_stars","google_review_count","created_at","data_quality_score","enrichment_stage","email_state","email_sub_state","email_status","email_provider","email_trust","last_audited_at","last_contacted_at","website_word_count","website_internal_page_count"}

DYNAMIC_FILTER_OPS = {"eq","neq","gt","gte","lt","lte","isnull","notnull","like","ilike"}

# ── Auth (mirrors api/routes/dnc.py exactly) ─────────────────────────────────
API_SECRET_KEY = os.environ.get("API_SECRET_KEY", "kjle-prod-2026-secret")


def verify_api_key(x_api_key: str = Header(...)):
    if x_api_key != API_SECRET_KEY:
        raise HTTPException(status_code=401, detail="Invalid API key")


def _coerce_filter_value(v: str):
    """Coerce a string filter value to bool/int/float where sensible."""
    lv = v.strip().lower()
    if lv in ("true", "false"):
        return lv == "true"
    if lv in ("null", "none", ""):
        return None
    try:
        if "." in v:
            return float(v)
        return int(v)
    except (ValueError, TypeError):
        return v


def _b(v: bool) -> str:
    """Serialize Python bool to lowercase string for PostgREST .eq() calls.
    supabase-py passes the value via str(), yielding 'True'/'False' (capital).
    PostgREST mishandles 'False' (treats it as NOT true, returning NULL+false rows).
    Passing the lowercase literal 'true'/'false' fixes the serialization."""
    return "true" if v else "false"


def _apply_dynamic_filters(q, filters_str: str):
    """Parse `col:op:value,col:op:value` and apply to a supabase query builder.
    Silently skips any clause whose column is not whitelisted or op is invalid.
    Returns the (possibly modified) query builder."""
    if not filters_str:
        return q
    for clause in filters_str.split(","):
        clause = clause.strip()
        if not clause:
            continue
        parts = clause.split(":", 2)
        if len(parts) < 2:
            continue
        col = parts[0].strip()
        op = parts[1].strip().lower()
        val = parts[2] if len(parts) == 3 else ""
        if col not in DYNAMIC_FILTER_COLUMNS or op not in DYNAMIC_FILTER_OPS:
            continue
        if op == "isnull":
            q = q.filter(col, "is", "null")
        elif op == "notnull":
            q = q.not_.is_(col, "null")
        elif op == "eq":
            q = q.eq(col, _coerce_filter_value(val))
        elif op == "neq":
            q = q.neq(col, _coerce_filter_value(val))
        elif op == "gt":
            q = q.gt(col, _coerce_filter_value(val))
        elif op == "gte":
            q = q.gte(col, _coerce_filter_value(val))
        elif op == "lt":
            q = q.lt(col, _coerce_filter_value(val))
        elif op == "lte":
            q = q.lte(col, _coerce_filter_value(val))
        elif op == "like":
            q = q.like(col, f"%{val}%")
        elif op == "ilike":
            q = q.ilike(col, f"%{val}%")
    return q


@router.get("/leads", dependencies=[Depends(require_read_key)])
async def list_leads(
    request: Request,
    niche_slug:     Optional[str]   = Query(None, description="Filter by niche slug"),
    state:          Optional[str]   = Query(None, description="Filter by US state (2-letter)"),
    city:           Optional[str]   = Query(None, description="Filter by city"),
    min_pain:       Optional[int]   = Query(None, description="Minimum pain score"),
    max_pain:       Optional[int]   = Query(None, description="Maximum pain score"),
    fit_demoenginez:    Optional[bool] = Query(None),
    fit_reputation:     Optional[bool] = Query(None),
    fit_schema_ranker:  Optional[bool] = Query(None),
    fit_voicedrop:      Optional[bool] = Query(None),
    enrichment_stage:   Optional[int]  = Query(None, description="0-4"),
    email_state:        Optional[str]  = Query(None, description="ok|risky"),
    email_sub_state:    Optional[str]  = Query(None, description="Truelist sub-state (e.g. is_role, accept_all, failed_mx_check)"),
    email_status:       Optional[str]  = Query(None, description="Truelist validity: valid|invalid|unknown|error|pending_batch"),
    filters:            Optional[str]  = Query(None, description="Dynamic filters: comma-separated column:operator:value (e.g. yelp_stars:lt:3,facebook_pixel:eq:false). Whitelisted columns only."),
    min_stars:      Optional[float] = Query(None, description="Minimum Google rating (e.g. 0)"),
    max_stars:      Optional[float] = Query(None, description="Maximum Google rating (e.g. 3.5 for reputation targets)"),
    min_reviews:    Optional[int]   = Query(None, description="Minimum Google review count"),
    max_reviews:    Optional[int]   = Query(None, description="Maximum Google review count (e.g. 20 for low-review targets)"),
    has_facebook:   Optional[bool]  = Query(None, description="True = only leads with a Facebook URL; False = only without"),
    has_instagram:  Optional[bool]  = Query(None, description="True = only leads with an Instagram URL; False = only without"),
    has_linkedin:   Optional[bool]  = Query(None, description="True = only leads with a LinkedIn URL; False = only without"),
    has_website:       Optional[bool]  = Query(None, description="True = website IS NOT NULL; False = website IS NULL"),
    ssl:               Optional[bool]  = Query(None, description="True = website LIKE 'https://%'; False = website LIKE 'http://%'"),
    has_chatbot:       Optional[bool]  = Query(None, description="True = chatbot widget detected; False = none detected; None = not yet audited"),
    mobile_friendly:   Optional[bool]  = Query(None, description="True = viewport meta present; False = absent; None = not yet audited"),
    parked:            Optional[bool]  = Query(None, description="True = domain parked/broken; False = live; None = not yet audited"),
    has_schema_markup: Optional[bool]  = Query(None, description="True = JSON-LD or microdata schema found; False = none; None = not yet audited"),
    g_maps_claimed:    Optional[str]   = Query(None, description="claimed | unclaimed"),
    source:            Optional[str]   = Query(None, description="Filter by ingest source (e.g. local_scraper, csv)"),
    is_active:          bool           = Query(True),
    exclude_email_suppressed: bool   = Query(False, description="When true, exclude leads whose email is in the email_suppressions opt-out list. Use for auto-email campaign pulls to stay compliant-by-default."),
    min_word_count:     Optional[int]   = Query(None, description="Minimum website_word_count (homepage words). Use with min_internal_pages for BizReply depth filter."),
    min_internal_pages: Optional[int]   = Query(None, description="Minimum website_internal_page_count (distinct internal links from homepage). >=5 filters one-pagers."),
    email_provider:     Optional[str]   = Query(None, description="Filter by email provider bucket(s). Single value or comma-separated list (e.g. 'google_workspace,office365,self_hosted'). Values: gmail_consumer|google_workspace|office365|ms_consumer|yahoo|apple|other|self_hosted|unknown"),
    email_trust:        Optional[str]   = Query(None, description="Filter by email trust value(s). Single value or comma-separated list. Values: valid|catch_all|role|unconfirmable|invalid"),
    require_name_verified: Optional[bool] = Query(None, description="When true, restrict to name_website_verified=true; when false, restrict to name_website_verified=false; None = no filter"),
    require_email_valid: Optional[bool] = Query(None, description="When true, restrict to leads with email_status='valid'. When false or None, no filter."),
    has_contact_form: Optional[bool] = Query(None, description="True = website_has_contact_form is true; False = false"),
    exclude_do_not_contact: bool     = Query(True, description="Default true: drop do_not_contact=true and dnc_status in the blocked set (contact_frequency.DNC_BLOCKED_STATUSES)"),
    exclude_recently_contacted: bool = Query(False, description="Drop leads contacted by ANY product <30d (SQL on last_contacted_at) and, when `product` is given, by that product <90d (lead_campaign_history). Same rule as contacts/eligible-for-campaign."),
    product:        Optional[str]   = Query(None, description="Product slug for the per-product 90d rule (with exclude_recently_contacted)"),
    page:           int             = Query(1, ge=1),
    page_size:      int             = Query(50, ge=1, le=500),
    order_by:       str             = Query("pain_score", description="Column to sort by"),
    order_dir:      str             = Query("desc", description="asc|desc"),
):
    unknown = sorted(k for k in request.query_params.keys() if k not in _LEADS_ALLOWED_PARAMS)
    if unknown:
        raise HTTPException(status_code=422, detail={
            "error": "unknown_query_params",
            "unknown": unknown,
            "allowed": sorted(_LEADS_ALLOWED_PARAMS),
        })
    db = get_db()
    offset = (page - 1) * page_size

    # ── Email suppression pre-fetch ───────────────────────────────────────────
    # Load suppressed-email set once per request; filter in Python after the DB
    # page is fetched. Inlining suppressions in a NOT IN DB filter blows the
    # PostgREST URL length limit at ~7k+ addresses and triggers a 414 response
    # that the postgrest client cannot parse → ValidationError → ASGI 500.
    suppressed_set: set = set()
    if exclude_email_suppressed:
        try:
            sup_res = db.table("email_suppressions").select("email").execute()
            suppressed_set = {row["email"] for row in sup_res.data if row.get("email")}
            if suppressed_set:
                _logger.info(
                    "email_suppressions: %d addresses loaded for post-page filter",
                    len(suppressed_set),
                )
        except Exception as exc:
            _logger.warning("email_suppressions fetch failed: %s — suppression filter skipped", exc)

    # ── Filter closure: applies all request-scoped filters to any fresh builder ──
    # Each call to apply_filters() must receive a FRESH query builder — supabase-py
    # builders are mutable and re-executing the same builder yields non-deterministic
    # results. Never call apply_filters() on an already-executed builder.
    def apply_filters(q):
        if niche_slug:
            q = q.eq("niche_slug", niche_slug)
        if state:
            q = q.eq("state", state.upper())
        if city:
            q = q.ilike("city", f"%{city}%")
        if min_pain is not None:
            q = q.gte("pain_score", min_pain)
        if max_pain is not None:
            q = q.lte("pain_score", max_pain)
        if fit_demoenginez is not None:
            q = q.eq("fit_demoenginez", _b(fit_demoenginez))
        if fit_reputation is not None:
            q = q.eq("fit_reputation", _b(fit_reputation))
        if fit_schema_ranker is not None:
            q = q.eq("fit_schema_ranker", _b(fit_schema_ranker))
        if fit_voicedrop is not None:
            q = q.eq("fit_voicedrop", _b(fit_voicedrop))
        if enrichment_stage is not None:
            q = q.eq("enrichment_stage", enrichment_stage)
        if email_state:
            q = q.eq("email_state", email_state)
        if email_sub_state:
            q = q.eq("email_sub_state", email_sub_state)
        if email_status:
            q = q.eq("email_status", email_status)
        if min_stars is not None:
            q = q.gte("google_stars", min_stars)
        if max_stars is not None:
            q = q.lte("google_stars", max_stars)
        if min_reviews is not None:
            q = q.gte("google_review_count", min_reviews)
        if max_reviews is not None:
            q = q.lte("google_review_count", max_reviews)
        if source:
            q = q.eq("source", source)
        if has_facebook is not None:
            if has_facebook:
                q = q.not_.is_("facebook", "null")
            else:
                q = q.is_("facebook", "null")
        if has_instagram is not None:
            if has_instagram:
                q = q.not_.is_("instagram", "null")
            else:
                q = q.is_("instagram", "null")
        if has_linkedin is not None:
            if has_linkedin:
                q = q.not_.is_("linkedin", "null")
            else:
                q = q.is_("linkedin", "null")
        if has_website is not None:
            if has_website:
                q = q.not_.is_("website", "null")
            else:
                q = q.is_("website", "null")
        if ssl is not None:
            if ssl:
                q = q.like("website", "https://%")
            else:
                q = q.like("website", "http://%")
        if has_chatbot is not None:
            q = q.eq("has_chatbot", _b(has_chatbot))
        if mobile_friendly is not None:
            q = q.eq("mobile_friendly", _b(mobile_friendly))
        if parked is not None:
            q = q.eq("is_parked", _b(parked))
        if has_schema_markup is not None:
            q = q.eq("has_schema_markup", _b(has_schema_markup))
        if g_maps_claimed == "claimed":
            q = q.or_("g_maps_claimed.eq.claimed,g_maps_claimed.like.http%")
        elif g_maps_claimed == "unclaimed":
            q = q.or_("g_maps_claimed.is.null,g_maps_claimed.eq.unclaimed,g_maps_claimed.eq.false")
        if min_word_count is not None:
            q = q.gte("website_word_count", min_word_count)
        if min_internal_pages is not None:
            q = q.gte("website_internal_page_count", min_internal_pages)
        if email_provider:
            providers = [p.strip() for p in email_provider.split(",") if p.strip()]
            if len(providers) == 1:
                q = q.eq("email_provider", providers[0])
            elif len(providers) > 1:
                q = q.in_("email_provider", providers)
        if email_trust:
            trusts = [t.strip() for t in email_trust.split(",") if t.strip()]
            if len(trusts) == 1:
                q = q.eq("email_trust", trusts[0])
            elif len(trusts) > 1:
                q = q.in_("email_trust", trusts)
        if require_name_verified is not None:
            q = q.is_("name_website_verified", require_name_verified)
        if require_email_valid:
            q = q.eq("email_status", "valid").eq("email_valid", _b(True))
        if has_contact_form is not None:
            q = q.eq("website_has_contact_form", _b(has_contact_form))
        if exclude_do_not_contact:
            from ..lib.contact_frequency import DNC_BLOCKED_STATUSES
            q = q.or_("do_not_contact.is.null,do_not_contact.is.false")
            q = q.or_("dnc_status.is.null,dnc_status.not.in.(" + ",".join(DNC_BLOCKED_STATUSES) + ")")
        if exclude_recently_contacted:
            from ..lib.contact_frequency import ANY_PRODUCT_WINDOW_DAYS
            cutoff = (datetime.now(timezone.utc) - timedelta(days=ANY_PRODUCT_WINDOW_DAYS)).isoformat()
            q = q.or_(f"last_contacted_at.is.null,last_contacted_at.lt.{cutoff}")
        if filters:
            q = _apply_dynamic_filters(q, filters)
        return q

    query = apply_filters(
        db.table("leads").select(
            "id, business_name, phone, email, website, city, state, niche_slug, "
            "pain_score, fit_demoenginez, fit_reputation, fit_schema_ranker, fit_voicedrop, "
            "google_stars, google_review_count, g_maps_claimed, "
            "facebook, instagram, twitter, linkedin, timezone, "
            "enrichment_stage, "
            "data_quality_score, email_state, email_sub_state, email_status, email_valid, is_active, created_at, "
            "has_chatbot, mobile_friendly, is_parked, has_schema_markup, "
            "website_word_count, website_internal_page_count, website_content_page_estimate, "
            "email_provider, email_trust, name_website_verified, last_audited_at, "
            "website_has_contact_form, do_not_contact, last_contacted_at"
        ).eq("is_active", is_active)
    )

    # Count query — exact when niche_slug is present (fast on small subsets);
    # estimated (instant pg_class reltuples via PostgREST count=estimated) when
    # broad/unfiltered to avoid timing out on ~1.2M row full-table scans.
    # Belt-and-suspenders: if exact fails, fall back to estimated — total is NEVER 0.
    total = 0
    total_estimated = False

    def _exact_count():
        cq = apply_filters(
            db.table("leads").select("id", count="exact").eq("is_active", is_active)
        )
        return cq.range(0, 0).execute()

    try:
        count_result = await asyncio.wait_for(asyncio.to_thread(_exact_count), timeout=LEADS_COUNT_TIMEOUT_S)
        total = count_result.count if count_result.count is not None else 0
    except Exception as exc:
        _logger.warning("exact count failed/timed out (%s: %s) — falling back to estimated", type(exc).__name__, exc)
        total_estimated = True

    if total_estimated:
        try:
            est_q = apply_filters(
                db.table("leads").select("id", count="estimated").eq("is_active", is_active)
            )
            est_result = est_q.range(0, 0).execute()
            total = est_result.count if est_result.count is not None else 0
        except Exception as exc:
            _logger.warning("estimated count failed (%s: %s) — total unknown", type(exc).__name__, exc)
            total = 0

    # Ordering + pagination
    if order_by not in _LEADS_ORDERABLE and order_by not in DYNAMIC_FILTER_COLUMNS:
        raise HTTPException(status_code=422, detail={"error": "invalid_order_by", "order_by": order_by})
    query = query.order(order_by, desc=(order_dir == "desc"), nullsfirst=False)
    query = query.range(offset, offset + page_size - 1)

    try:
        result = query.execute()
        leads_data = result.data
    except Exception as exc:
        _logger.error("leads query failed: %s", exc)
        raise HTTPException(status_code=500, detail="lead_query_failed")

    # Post-filter suppressed emails in Python — never inline in the DB URL.
    if suppressed_set:
        leads_data = [
            r for r in leads_data
            if (r.get("email") or "").strip().lower() not in suppressed_set
        ]

    # Per-product 90d rule (needs lead_campaign_history) — same helper as contacts/eligible-for-campaign.
    # Fails CLOSED (503) if history cannot be read.
    if exclude_recently_contacted and product and leads_data:
        from ..lib.contact_frequency import fetch_contact_summary, violates_frequency_rule
        try:
            sums = fetch_contact_summary(
                db, [str(r["id"]) for r in leads_data],
                {str(r["id"]): r.get("last_contacted_at") for r in leads_data},
            )
        except Exception as exc:
            _logger.error("contact history lookup failed: %s", exc)
            raise HTTPException(status_code=503, detail="contact_history_unavailable")
        leads_data = [r for r in leads_data if not violates_frequency_rule(sums.get(str(r["id"]), {}), product)]

    return {
        "page":            page,
        "page_size":       page_size,
        "total":           total,
        "total_estimated": total_estimated,
        "count":           len(leads_data),
        "leads":           leads_data,
    }


@router.get("/leads/{lead_id}", dependencies=[Depends(require_read_key)])
async def get_lead(lead_id: str):
    db = get_db()
    result = db.table("leads").select("*").eq("id", lead_id).execute()
    if not result.data:
        raise HTTPException(status_code=404, detail="Lead not found")
    return result.data[0]


@router.get("/leads/search/q", dependencies=[Depends(require_read_key)])
async def search_leads(
    q: str = Query(..., min_length=2, description="Search term"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    db = get_db()
    offset = (page - 1) * page_size
    result = (
        db.table("leads")
        .select("id, business_name, phone, email, website, city, state, niche_slug, pain_score")
        .or_(f"business_name.ilike.%{q}%,city.ilike.%{q}%,email.ilike.%{q}%,phone.ilike.%{q}%")
        .eq("is_active", True)
        .order("pain_score", desc=True)
        .range(offset, offset + page_size - 1)
        .execute()
    )
    return {
        "query":     q,
        "page":      page,
        "page_size": page_size,
        "count":     len(result.data),
        "leads":     result.data,
    }


@router.patch("/leads/{lead_id}", dependencies=[Depends(require_scope("write", own_auth=False))])
async def update_lead(lead_id: str, updates: dict):
    # Bulk-writer path: bounded pool, off the event loop (lib/concurrency.py).
    return await run_write(_update_lead_sync, lead_id, updates)


def _update_lead_sync(lead_id: str, updates: dict):
    db = get_db()
    # Prevent overwriting system fields
    protected = {"id", "fingerprint", "created_at", "pain_score_computed_at"}
    clean = {k: v for k, v in updates.items() if k not in protected}
    if not clean:
        raise HTTPException(status_code=400, detail="No valid fields to update")
    result = db.table("leads").update(clean).eq("id", lead_id).execute()
    if not result.data:
        raise HTTPException(status_code=404, detail="Lead not found")
    return result.data[0]


@router.delete("/leads/{lead_id}", dependencies=[Depends(require_scope("write", own_auth=False))])
async def soft_delete_lead(lead_id: str):
    return await run_write(_soft_delete_lead_sync, lead_id)


def _soft_delete_lead_sync(lead_id: str):
    db = get_db()
    result = db.table("leads").update({"is_active": False}).eq("id", lead_id).execute()
    if not result.data:
        raise HTTPException(status_code=404, detail="Lead not found")
    return {"status": "deleted", "id": lead_id}


# ── Mailable batch endpoint (MailSenderz — least-privilege, mailable col only) ──
MAILABLE_BATCH_MAX = 500


class MailableUpdate(BaseModel):
    lead_id: str
    mailable: bool


class MailableBatchRequest(BaseModel):
    source: str
    updates: List[MailableUpdate]


@router.post("/leads/mailable")
async def set_mailable(body: MailableBatchRequest, _auth=Depends(verify_api_key)):
    return await run_write(_set_mailable_sync, body)


def _set_mailable_sync(body: MailableBatchRequest):
    if not body.updates:
        raise HTTPException(status_code=400, detail="updates list is empty")
    if len(body.updates) > MAILABLE_BATCH_MAX:
        raise HTTPException(status_code=400, detail=f"batch too large, max {MAILABLE_BATCH_MAX}")

    db = get_db()
    updated = 0
    not_found: List[str] = []

    for u in body.updates:
        result = db.table("leads").update({"mailable": u.mailable}).eq("id", u.lead_id).execute()
        if result.data:
            updated += 1
        else:
            not_found.append(u.lead_id)

    return {
        "updated":   updated,
        "not_found": not_found,
        "source":    body.source,
    }
