"""
KJLE API — Contacts Routes
GET /kjle/v1/contacts                     — list contacts (paginated, filterable)
GET /kjle/v1/contacts/seniority-breakdown — decision-maker counts by seniority

Business intel filters (money filters for campaign pulls):
  has_business       — linked to a lead record (business_id IS NOT NULL)
  linked_no_chatbot  — linked_has_chatbot = false  (denormalized column on contacts)
  linked_low_a11y    — linked_a11y_score < N       (denormalized column on contacts)

Money filters hit idx_contacts_money (niche_slug, seniority, linked_has_chatbot) directly —
no RPC, no JOIN. Requires niche_slug (returns 400 otherwise) to stay on that index.
"""
import hashlib
import logging
import os
from datetime import datetime, timedelta, timezone

from fastapi import Depends, APIRouter, Header, HTTPException, Query, Request
from typing import List, Optional
from ..database import get_db

_logger = logging.getLogger(__name__)

from ..lib.key_gate import require_read_key
router = APIRouter()

API_SECRET_KEY = os.environ.get("API_SECRET_KEY", "kjle-prod-2026-secret")


def verify_api_key(x_api_key: str = Header(...)):
    if x_api_key != API_SECRET_KEY:
        raise HTTPException(status_code=401, detail="Invalid API key")


CONTACTS_READ_SCOPE = "contacts:read"


CONTACTS_WRITE_SCOPE = "contacts:write"


def verify_contacts_read_key(x_api_key: str, db, required_scope: str = CONTACTS_READ_SCOPE) -> str:
    """Master key, OR an active consumer key (api_keys table, hashed) whose scope
    explicitly includes 'contacts:read'. Least privilege: a consumer key never
    gets contacts access just because it has generic 'read' -- the scope must be
    granted on purpose (2026-11-27, card 3068: OutreachEnginez REK pilot).
    Used ONLY by GET /contacts/eligible-for-campaign; every other contacts route
    stays master-key only. Returns the caller label for logging."""
    if x_api_key == API_SECRET_KEY:
        return "master"
    key_hash = hashlib.sha256(x_api_key.encode()).hexdigest()
    try:
        rows = (
            db.table("api_keys").select("id, label, scope, is_active")
            .eq("key_hash", key_hash).limit(1).execute().data or []
        )
    except Exception as exc:
        _logger.warning("contacts read-key lookup failed: %s", exc)
        raise HTTPException(status_code=401, detail="Invalid API key")
    if not rows or not rows[0].get("is_active") or required_scope not in (rows[0].get("scope") or []):
        raise HTTPException(status_code=401, detail="Invalid API key")
    try:
        db.table("api_keys").update(
            {"last_used_at": datetime.now(timezone.utc).isoformat()}
        ).eq("id", rows[0]["id"]).execute()
    except Exception:
        pass
    return rows[0].get("label") or "consumer"


# Cross-system exclusion: CampaignEnginez send_queue lives in this same database.
_MAX_EXCLUDE_CAMPAIGNS = 10


def _recently_contacted_emails(db, campaign_ids: List[str], days: int) -> set:
    """Lower-cased recipient emails CampaignEnginez sent (or attempted) for the
    given campaigns in the last `days` days. Paged; a few thousand rows at most."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    out: set = set()
    page, size = 0, 1000
    while True:
        rows = (
            db.table("send_queue").select("to_email")
            .in_("campaign_id", campaign_ids).in_("status", ["sent", "bounced"])
            .gte("created_at", since)
            .range(page * size, page * size + size - 1).execute().data or []
        )
        out.update((r.get("to_email") or "").strip().lower() for r in rows if r.get("to_email"))
        if len(rows) < size:
            return out
        page += 1


# business_id included so we can batch-lookup linked lead intel
_SELECT_COLS = (
    "id, full_name, title, seniority, company, company_website, primary_email, "
    "niche_slug, city, state, email_provider, email_trust, email_status, "
    "has_chatbot, accessibility_score, website_word_count, linkedin_url, business_id"
)

# Fields fetched from leads for the linked_* response namespace (batch IN ≤100 rows)
_BIZ_SELECT_COLS = "id, business_name, has_chatbot, accessibility_score, website, pain_score"


def _seniority_list(seniority: Optional[str]) -> Optional[list]:
    if not seniority:
        return None
    vals = [s.strip() for s in seniority.split(",") if s.strip()]
    return vals if vals else None


def _str_list(val: Optional[str]) -> Optional[list]:
    if not val:
        return None
    vals = [s.strip() for s in val.split(",") if s.strip()]
    return vals if vals else None


def _stats_cache_read(db, key: str) -> dict:
    """Read one stats_cache row. Returns {} on miss or error — never raises,
    never triggers a live fallback scan. Populated by refresh_stats_cache()
    (pg_cron, every 30 min)."""
    try:
        res = (
            db.table("stats_cache")
            .select("data,refreshed_at")
            .eq("key", key)
            .limit(1)
            .execute()
        )
        if res.data:
            return res.data[0]
    except Exception as exc:
        _logger.warning("stats_cache read failed for key=%s: %s", key, exc)
    return {}


def _enrich_with_biz(contacts: list, db) -> list:
    """Batch-lookup linked business intel and add linked_* fields.
    Page is <=100 rows so the IN() is always tiny.
    """
    business_ids = [c["business_id"] for c in contacts if c.get("business_id")]
    biz_map: dict = {}
    if business_ids:
        try:
            biz_result = (
                db.table("leads")
                .select(_BIZ_SELECT_COLS)
                .in_("id", business_ids)
                .execute()
            )
            biz_map = {b["id"]: b for b in biz_result.data}
        except Exception as exc:
            _logger.warning("contacts biz_lookup failed: %s -- linked_* fields will be null", exc)

    out = []
    for c in contacts:
        biz = biz_map.get(c.get("business_id"))
        out.append({
            **c,
            "linked_business_name":       biz["business_name"]      if biz else None,
            "linked_has_chatbot":         biz["has_chatbot"]         if biz else None,
            "linked_accessibility_score": biz["accessibility_score"] if biz else None,
            "linked_website":             biz.get("website")         if biz else None,
            "linked_pain_score":          biz.get("pain_score")      if biz else None,
        })
    return out


# seniority-breakdown MUST be defined before any future /{contact_id} route
@router.get("/contacts/seniority-breakdown", dependencies=[Depends(require_read_key)])
async def contacts_seniority_breakdown(
    niche_slug:          Optional[str]  = Query(None),
    email_provider:      Optional[str]  = Query(None),
    email_trust:         Optional[str]  = Query(None),
    email_status:        Optional[str]  = Query(None),
    state:               Optional[str]  = Query(None),
    has_company_website: Optional[bool] = Query(None),
):
    db = get_db()

    def _apply(q):
        if niche_slug:
            q = q.eq("niche_slug", niche_slug)
        if email_provider:
            vals = [p.strip() for p in email_provider.split(",") if p.strip()]
            q = q.eq("email_provider", vals[0]) if len(vals) == 1 else q.in_("email_provider", vals)
        if email_trust:
            vals = [t.strip() for t in email_trust.split(",") if t.strip()]
            q = q.eq("email_trust", vals[0]) if len(vals) == 1 else q.in_("email_trust", vals)
        if email_status:
            q = q.eq("email_status", email_status)
        if state:
            q = q.eq("state", state.upper())
        if has_company_website is not None:
            if has_company_website:
                q = q.not_.is_("company_website", "null")
            else:
                q = q.is_("company_website", "null")
        return q

    levels = ["owner", "c_level", "vp_director", "manager", "other"]
    breakdown = {}
    for level in levels:
        try:
            res = _apply(
                db.table("contacts").select("id", count="estimated").eq("seniority", level)
            ).range(0, 0).execute()
            breakdown[level] = res.count if res.count is not None else 0
        except Exception as exc:
            _logger.warning("seniority_breakdown[%s] failed: %s", level, exc)
            breakdown[level] = 0

    return breakdown


@router.get("/contacts/category-breakdown", dependencies=[Depends(require_read_key)])
async def contacts_category_breakdown():
    """Cached email_status / email_trust / email_provider breakdowns across all
    contacts, plus an email_cleaned_at recent-count. Served entirely from
    stats_cache (refreshed by refresh_stats_cache(), pg_cron every 30 min) —
    never a live GROUP BY / full-table scan. Missing or not-yet-seeded keys
    return empty — the endpoint never falls back to a live query.
    """
    db = get_db()

    def _data(key: str) -> dict:
        return _stats_cache_read(db, key).get("data") or {}

    return {
        "email_status":   _data("contacts_email_status"),
        "email_trust":    _data("contacts_email_trust"),
        "email_provider": _data("contacts_email_provider"),
        "cleaned_recent": _data("contacts_cleaned_recent") or {
            "cleaned_total": 0, "cleaned_last_24h": 0, "cleaned_last_7d": 0,
        },
    }


@router.get("/contacts", dependencies=[Depends(require_read_key)])
async def list_contacts(
    niche_slug:          Optional[str]  = Query(None, description="Exact niche: hvac|solar|cleaning|landscaping|plumbing|roofing|pool|flooring|pest_control|general_contractor|realestate|electrical"),
    seniority:           Optional[str]  = Query(None, description="Single or comma-separated: owner|c_level|vp_director|manager|other"),
    title:               Optional[str]  = Query(None, description="ILIKE partial match on job title"),
    company:             Optional[str]  = Query(None, description="ILIKE partial match on company name"),
    has_company_website: Optional[bool] = Query(None, description="True = company_website IS NOT NULL; False = IS NULL/empty"),
    email_provider:      Optional[str]  = Query(None, description="Single or comma-separated: gmail_consumer|google_workspace|office365|ms_consumer|yahoo|apple|other|self_hosted|unknown"),
    email_trust:         Optional[str]  = Query(None, description="Single or comma-separated: valid|catch_all|role|unconfirmable|invalid"),
    email_status:        Optional[str]  = Query(None, description="valid|invalid|unknown"),
    state:               Optional[str]  = Query(None, description="Exact US state abbreviation"),
    min_word_count:      Optional[int]  = Query(None, description="Minimum website_word_count"),
    # Business intel / money filters
    has_business:        Optional[bool] = Query(None, description="True = linked to a business (business_id IS NOT NULL); False = unlinked"),
    linked_no_chatbot:   Optional[bool] = Query(None, description="True = linked business has no chatbot (linked_has_chatbot = false). Requires niche_slug."),
    linked_low_a11y:     Optional[int]  = Query(None, description="linked_a11y_score < value. Requires niche_slug."),
    page:                int            = Query(1, ge=1),
    page_size:           int            = Query(50, ge=1, le=100),
):
    db = get_db()
    offset = (page - 1) * page_size

    # Guard: money filters without niche_slug risk a full-table scan off the index
    use_money_filter = (linked_no_chatbot is not None or linked_low_a11y is not None)
    if use_money_filter and not niche_slug:
        raise HTTPException(
            status_code=400,
            detail="linked_no_chatbot and linked_low_a11y require niche_slug (needed for idx_contacts_money index)",
        )

    # All filters applied via this closure — called separately for count and rows
    # so each gets a FRESH builder (mutable builders must never be reused after execute).
    def apply_filters(q):
        if niche_slug:
            q = q.eq("niche_slug", niche_slug)
        if seniority:
            vals = [s.strip() for s in seniority.split(",") if s.strip()]
            if len(vals) == 1:
                q = q.eq("seniority", vals[0])
            elif len(vals) > 1:
                q = q.in_("seniority", vals)
        if title:
            q = q.ilike("title", f"%{title}%")
        if company:
            q = q.ilike("company", f"%{company}%")
        if has_company_website is not None:
            if has_company_website:
                q = q.not_.is_("company_website", "null")
            else:
                q = q.is_("company_website", "null")
        if email_provider:
            vals = [p.strip() for p in email_provider.split(",") if p.strip()]
            if len(vals) == 1:
                q = q.eq("email_provider", vals[0])
            elif len(vals) > 1:
                q = q.in_("email_provider", vals)
        if email_trust:
            vals = [t.strip() for t in email_trust.split(",") if t.strip()]
            if len(vals) == 1:
                q = q.eq("email_trust", vals[0])
            elif len(vals) > 1:
                q = q.in_("email_trust", vals)
        if email_status:
            q = q.eq("email_status", email_status)
        if state:
            q = q.eq("state", state.upper())
        if min_word_count is not None:
            q = q.gte("website_word_count", min_word_count)
        if has_business is not None:
            if has_business:
                q = q.not_.is_("business_id", "null")
            else:
                q = q.is_("business_id", "null")
        # Money filters — direct column access, no RPC/JOIN needed
        if linked_no_chatbot is not None:
            if linked_no_chatbot:
                q = q.is_("linked_has_chatbot", "false")
            else:
                q = q.is_("linked_has_chatbot", "true")
        if linked_low_a11y is not None:
            q = q.lt("linked_a11y_score", linked_low_a11y)
        return q

    # Count query — fresh builder, range(0,0) transfers no rows.
    # "estimated" uses the query planner's row estimate instead of a live
    # COUNT(*) scan — same fix already applied to GET /leads for this table size.
    try:
        count_result = apply_filters(
            db.table("contacts").select("id", count="estimated")
        ).range(0, 0).execute()
        total = count_result.count if count_result.count is not None else 0
    except Exception as exc:
        _logger.warning("contacts count_query failed: %s -- total set to 0", exc)
        total = 0

    # Row query — fresh builder, never mutated after execute
    result = (
        apply_filters(db.table("contacts").select(_SELECT_COLS))
        .order("created_at", desc=True, nullsfirst=False)
        .range(offset, offset + page_size - 1)
        .execute()
    )

    contacts_out = _enrich_with_biz(result.data, db)

    return {
        "page":      page,
        "page_size": page_size,
        "total":     total,
        "count":     len(contacts_out),
        "contacts":  contacts_out,
    }


# ─────────────────────────────────────────────────
# GET /kjle/v1/contacts/eligible-for-campaign
# Mirrors GET /kjle/v1/leads/eligible-for-campaign (auth, pagination,
# response envelope) but reads the person-level `contacts` table.
# Read-only — never writes to contacts.
# ─────────────────────────────────────────────────

_ELIGIBLE_SELECT_COLS = (
    "id, first_name, last_name, title, company, primary_email, "
    "email_provider, email_trust, city, state, county"
)

_TITLE_IS_REALTOR_PATTERN = (
    r"(realtor|real estate agent|listing agent|sales agent|associate broker|"
    r"broker associate|real estate broker|sales associate)"
)

_CONTACTS_ELIGIBLE_KNOWN_PARAMS = frozenset({
    "niche_slug", "title_is_realtor", "state", "city", "cities",
    "email_valid", "email_status", "email_trust", "limit", "offset", "include_total",
    "include_ambiguous", "county", "exclude_campaign_ids", "exclude_days",
    "exclude_dead_sites",
    "has_contact_form", "vertical", "min_pain_score", "exclude_recently_contacted",
    "product", "after_id", "include_lead_fields",
})

_LEAD_SELECT_COLS = (
    "id, website, niche_slug, category, pain_score, city, state, "
    "website_status, website_checked_at, last_contacted_at, website_has_contact_form"
)
_LEAD_SCAN_BATCH = 500      # contacts examined per keyset batch in lead-filter mode
_LEAD_SCAN_MAX_BATCHES = 8  # per request; caller continues via next_after_id
_LEAD_IN_CHUNK = 100        # ids per PostgREST in_() (URL length)


def _lead_lookup(db, biz_ids, *, has_contact_form, niches, min_pain_score, filtering) -> dict:
    """{lead_id: lead_row}. When `filtering`, DNC/inactive/opt-out rows are always
    excluded (global + permanent) and the optional lead filters are applied
    server-side. Raises on DB failure (callers fail CLOSED)."""
    from ..lib.contact_frequency import DNC_BLOCKED_STATUSES
    out: dict = {}
    for i in range(0, len(biz_ids), _LEAD_IN_CHUNK):
        q = db.table("leads").select(_LEAD_SELECT_COLS).in_("id", biz_ids[i:i + _LEAD_IN_CHUNK])
        if filtering:
            q = q.eq("is_active", True).or_("do_not_contact.is.null,do_not_contact.is.false")
            q = q.or_("dnc_status.is.null,dnc_status.not.in.(" + ",".join(DNC_BLOCKED_STATUSES) + ")")
            if has_contact_form is not None:
                q = q.eq("website_has_contact_form", has_contact_form)
            if niches:
                q = q.in_("niche_slug", niches)
            if min_pain_score is not None:
                q = q.gte("pain_score", min_pain_score)
        for r in (q.execute().data or []):
            out[str(r["id"])] = r
    return out


def _lead_fields(contact: dict, lead: Optional[dict], summary: Optional[dict]) -> dict:
    from ..lib.contact_frequency import vertical_for_niche
    lead = lead or {}
    summary = summary or {}
    return {
        "kjle_lead_id": contact.get("business_id"),
        "website": lead.get("website"),
        "vertical": vertical_for_niche(lead.get("niche_slug")) or lead.get("niche_slug"),
        "category": lead.get("niche_slug"),
        "category_raw": lead.get("category"),
        "pain_score": lead.get("pain_score"),
        "has_contact_form": lead.get("website_has_contact_form"),
        "lead_city": lead.get("city"),
        "lead_state": lead.get("state"),
        "website_status": lead.get("website_status"),
        "website_checked_at": lead.get("website_checked_at"),
        "last_contacted_at": summary.get("last_contacted_at") or lead.get("last_contacted_at"),
        "last_contacted_by_product": summary.get("last_contacted_by_product") or {},
    }


_CONSUMER_DOMAINS = frozenset({
    "gmail.com", "googlemail.com",
    "yahoo.com", "ymail.com", "aol.com", "rocketmail.com", "yahoo.co.uk", "yahoo.ca",
    "hotmail.com", "outlook.com", "live.com", "msn.com",
    "hotmail.co.uk", "outlook.co.uk", "live.co.uk", "hotmail.fr",
    "icloud.com", "me.com", "mac.com",
    "comcast.net", "sbcglobal.net", "att.net", "verizon.net",
    "bellsouth.net", "cox.net",
})


@router.get("/contacts/eligible-for-campaign")
async def contacts_eligible_for_campaign(
    request: Request,
    niche_slug: str = Query("realestate", description="niche_slug filter"),
    title_is_realtor: bool = Query(False, description="When true, restrict to realtor-ish titles via a regex match on title."),
    state: Optional[str] = Query(None, description="Exact US state abbreviation"),
    city: Optional[str] = Query(None, description="Single or comma-separated city list; ILIKE ANY match"),
    cities: Optional[str] = Query(None, description="Comma-separated city list; OR-ed with `city` when both present. e.g. cities=Irvine,Long Beach,Anaheim"),
    county: Optional[str] = Query(None, description="Single or comma-separated county list; case-insensitive OR match against contacts.county. e.g. county=los angeles,orange"),
    email_status: Optional[str] = Query(None, description="valid|invalid|unknown — when passed, takes precedence over email_valid (unknown rows have email_valid IS NULL so email_valid alone can't reach them)"),
    email_valid: bool = Query(True, description="Restrict to contacts.email_valid = this value (ignored when email_status is passed)"),
    email_trust: Optional[str] = Query(None, description="Single or comma-separated: valid|catch_all|role|unconfirmable|invalid"),
    include_ambiguous: bool = Query(False, description="When false (default), excludes contacts where email_ambiguous=true (free-mail on multiple companies or obviously-wrong domain)."),
    limit: int = Query(500, ge=1, le=2000),
    offset: int = Query(0, ge=0),
    include_total: bool = Query(False, description="When true, also compute an estimated total (extra DB round-trip on this 1.7M-row table)."),
    exclude_campaign_ids: Optional[str] = Query(None, description="Comma-separated CampaignEnginez campaign ids (max 10). Contacts whose primary_email was sent by any of them within exclude_days are dropped from the page. e.g. rek_showcase_w1,rek_showcase_w2"),
    exclude_days: int = Query(90, ge=1, le=365, description="Look-back window for exclude_campaign_ids"),
    exclude_dead_sites: bool = Query(False, description="Opt-in for website-based channels: drop contacts whose linked business has website_status='dead' checked within the last 30 days. Default false = unchanged (email channels unaffected)."),
    has_contact_form: Optional[bool] = Query(None, description="Lead-level: restrict to linked businesses whose leads.website_has_contact_form equals this value. Enables lead-filter mode."),
    vertical: Optional[str] = Query(None, description="Lead-level: vertical group (construction_contractors|retail|real_estate|medical_health|restaurant_food) or a raw niche_slug; comma-separated allowed. Enables lead-filter mode."),
    min_pain_score: Optional[float] = Query(None, description="Lead-level: minimum leads.pain_score (inclusive). Enables lead-filter mode."),
    exclude_recently_contacted: bool = Query(False, description="Lead-level: drop businesses violating the contact-frequency rule: contacted by ANY product within 30d, or by `product` within 90d. Fails closed (503) if history can't be read. Enables lead-filter mode."),
    product: Optional[str] = Query(None, description="Caller product slug (e.g. rek, bizreply). Used by exclude_recently_contacted for the 90-day per-product window."),
    after_id: Optional[str] = Query(None, description="Lead-filter mode cursor: continue after this contact id (use next_after_id from the previous response). offset is ignored in this mode."),
    include_lead_fields: bool = Query(False, description="Attach kjle_lead_id/website/vertical/pain_score/liveness/last-contact fields without filtering. Implied by any lead-level filter."),
    x_api_key: str = Header(...),
):
    db = get_db()
    caller = verify_contacts_read_key(x_api_key, db)

    lead_mode = (has_contact_form is not None or bool(vertical) or min_pain_score is not None
                 or exclude_recently_contacted)
    lead_fields_mode = lead_mode or include_lead_fields
    explicit_niche = "niche_slug" in request.query_params
    _vert_niches: List[str] = []
    if vertical:
        from ..lib.contact_frequency import niches_for_vertical
        for _v in vertical.split(","):
            if _v.strip():
                _vert_niches += niches_for_vertical(_v)

    skipped_filters: List[str] = []
    for _qk in request.query_params:
        if _qk not in _CONTACTS_ELIGIBLE_KNOWN_PARAMS:
            skipped_filters.append(f"unrecognized:{_qk}")

    def apply_filters(q):
        # In lead-filter mode the realestate default must not silently scope a
        # cross-vertical query; only an explicit niche_slug applies there.
        if not lead_mode or explicit_niche:
            q = q.eq("niche_slug", niche_slug)
        if lead_mode:
            q = q.not_.is_("business_id", "null")
        if title_is_realtor:
            # Precomputed + indexed (idx_contacts_realtor_eligible) -- the raw
            # title ~* regex over the full 1.69M-row table had no index support
            # and was the root cause of the deep-offset statement timeouts.
            q = q.eq("is_realtor", True)
        if not include_ambiguous:
            q = q.eq("email_ambiguous", False)
        if state:
            q = q.eq("state", state.upper())
        _all_cities: list = []
        if city:
            _all_cities += [c.strip() for c in city.split(",") if c.strip()]
        if cities:
            _all_cities += [c.strip() for c in cities.split(",") if c.strip()]
        if len(_all_cities) == 1:
            q = q.ilike("city", _all_cities[0])
        elif len(_all_cities) > 1:
            q = q.or_(",".join(f"city.ilike.{c}" for c in _all_cities))
        if county:
            _counties = [c.strip() for c in county.split(",") if c.strip()]
            if len(_counties) == 1:
                q = q.ilike("county", _counties[0])
            elif len(_counties) > 1:
                q = q.or_(",".join(f"county.ilike.{c}" for c in _counties))
        # email_status takes precedence: unknown rows have email_valid IS NULL so
        # the boolean filter alone silently excludes them even when explicitly requested.
        if email_status:
            q = q.eq("email_status", email_status)
        else:
            q = q.eq("email_valid", email_valid)
        if email_trust:
            trusts = [t.strip() for t in email_trust.split(",") if t.strip()]
            if len(trusts) == 1:
                q = q.eq("email_trust", trusts[0])
            elif len(trusts) > 1:
                q = q.in_("email_trust", trusts)
        return q

    total = None
    if include_total and lead_mode:
        skipped_filters.append("include_total_unsupported_in_lead_filter_mode")
    elif include_total:
        try:
            # "exact", not "estimated" -- the planner's row estimate for this
            # filter combination (niche_slug + is_realtor + email_trust, all
            # ANDed) is badly wrong (independence-assumption underestimate on
            # correlated columns: e.g. 1,244 estimated vs 52,430 actual for
            # the national realtor+valid segment). idx_contacts_realtor_eligible
            # makes an exact count on this filtered-and-indexed set cheap
            # (~150ms via index scan), so there's no timeout risk trade-off
            # for choosing correctness here.
            count_result = apply_filters(
                db.table("contacts").select("id", count="exact")
            ).range(0, 0).execute()
            total = count_result.count if count_result.count is not None else 0
        except Exception as exc:
            _logger.warning("contacts_eligible_for_campaign count_query failed: %s", exc)
            skipped_filters.append(f"count_failed:{exc}")

    # Seek/keyset pagination, ordered by id -- NOT a raw deep OFFSET over the
    # expensive row set. `offset`/`limit` stay the external contract, but
    # internally `offset` is only ever used against a single-column (id-only)
    # lookup, which idx_contacts_realtor_eligible answers as a cheap
    # index-only scan. The actual page of full rows is always a tight
    # `id > boundary ORDER BY id LIMIT n` range scan, so page depth doesn't
    # degrade the way raw OFFSET + an unindexed regex filter did.
    from ..lib.contact_frequency import fetch_contact_summary, violates_frequency_rule
    lead_rows_by_id: dict = {}
    summaries: dict = {}
    next_after_id = None
    excluded_frequency = {"any_product_30d": 0, "per_product_90d": 0}
    if lead_mode:
        if offset:
            skipped_filters.append("offset_ignored_in_lead_filter_mode_use_after_id")
        if exclude_recently_contacted and not product:
            skipped_filters.append("product_missing_per_product_90d_rule_not_applied")
        rows = []
        cursor = after_id
        exhausted = False
        try:
            for _ in range(_LEAD_SCAN_MAX_BATCHES):
                bq = (apply_filters(db.table("contacts").select(_ELIGIBLE_SELECT_COLS + ", business_id"))
                      .order("id"))
                if cursor is not None:
                    bq = bq.gt("id", cursor)
                batch = bq.limit(_LEAD_SCAN_BATCH).execute().data or []
                if not batch:
                    exhausted = True
                    break
                biz = list({str(r["business_id"]) for r in batch if r.get("business_id")})
                leads = _lead_lookup(db, biz, has_contact_form=has_contact_form,
                                     niches=_vert_niches, min_pain_score=min_pain_score, filtering=True)
                sums = fetch_contact_summary(
                    db, list(leads.keys()),
                    {i: l.get("last_contacted_at") for i, l in leads.items()},
                )
                hit_limit = False
                for r in batch:
                    cursor = r["id"]
                    lead = leads.get(str(r.get("business_id")))
                    if lead is None:
                        continue
                    sm = sums.get(str(lead["id"]))
                    if exclude_recently_contacted:
                        why = violates_frequency_rule(sm, product)
                        if why:
                            excluded_frequency[why] += 1
                            continue
                    rows.append(r)
                    lead_rows_by_id[str(lead["id"])] = lead
                    summaries[str(lead["id"])] = sm
                    if len(rows) >= limit:
                        hit_limit = True
                        break
                if hit_limit:
                    break
                if len(batch) < _LEAD_SCAN_BATCH:
                    exhausted = True
                    break
            next_after_id = None if exhausted else cursor
        except HTTPException:
            raise
        except Exception as e:
            _logger.error(f"contacts_eligible_for_campaign lead-filter failed: {e}")
            # Fail CLOSED: never hand back unfiltered rows when a lead-level filter was asked for.
            raise HTTPException(status_code=503, detail=f"lead_filter_lookup_failed: {e}")
    try:
        if not lead_mode:
            past_end = False
            boundary_id = None
            if offset > 0:
                boundary_page = (
                    apply_filters(db.table("contacts").select("id"))
                    .order("id")
                    .range(offset - 1, offset - 1)
                    .execute()
                )
                boundary_rows = boundary_page.data or []
                if boundary_rows:
                    boundary_id = boundary_rows[0]["id"]
                else:
                    # offset is past the end of the matching set -- 200 + empty,
                    # not a 500 (Bug 2).
                    past_end = True

            if past_end:
                rows = []
            else:
                _sel = _ELIGIBLE_SELECT_COLS + (", business_id" if (exclude_dead_sites or lead_fields_mode) else "")
                data_query = apply_filters(db.table("contacts").select(_sel)).order("id")
                if boundary_id is not None:
                    data_query = data_query.gt("id", boundary_id)
                page = data_query.limit(limit).execute()
                rows = page.data or []
    except Exception as e:
        _logger.error(f"contacts_eligible_for_campaign fetch failed: {e}")
        raise HTTPException(status_code=500, detail=f"contact_query_failed: {e}")

    excluded_dead_sites = 0
    if exclude_dead_sites:
        _biz_ids = list({r["business_id"] for r in rows if r.get("business_id")})
        _dead_ids: set = set()
        if _biz_ids:
            try:
                from ..lib.dead_site import dead_site_cutoff_iso
                _dead = (
                    db.table("leads").select("id")
                    .in_("id", _biz_ids)
                    .eq("website_status", "dead")
                    .gte("website_checked_at", dead_site_cutoff_iso())
                    .execute()
                )
                _dead_ids = {d["id"] for d in (_dead.data or [])}
            except Exception as exc:
                # Fail CLOSED on an explicit opt-in: don't hand dead sites to a website channel.
                _logger.error("exclude_dead_sites lookup failed: %s", exc)
                raise HTTPException(status_code=503, detail="dead_site_lookup_failed")
        _before = len(rows)
        rows = [r for r in rows if r.get("business_id") not in _dead_ids]
        excluded_dead_sites = _before - len(rows)

    excluded_recent = 0
    if exclude_campaign_ids:
        _camps = [c.strip() for c in exclude_campaign_ids.split(",") if c.strip()][:_MAX_EXCLUDE_CAMPAIGNS]
        if _camps:
            try:
                _seen = _recently_contacted_emails(db, _camps, exclude_days)
            except Exception as exc:
                # Fail CLOSED: an exclusion we can't apply must never silently
                # let already-contacted people through.
                _logger.error("exclude_campaign_ids lookup failed: %s", exc)
                raise HTTPException(status_code=503, detail="exclusion_lookup_failed")
            _before = len(rows)
            rows = [r for r in rows if (r.get("primary_email") or "").strip().lower() not in _seen]
            excluded_recent = _before - len(rows)

    if include_lead_fields and not lead_mode and rows:
        try:
            _b = list({str(r["business_id"]) for r in rows if r.get("business_id")})
            lead_rows_by_id = _lead_lookup(db, _b, has_contact_form=None, niches=[],
                                           min_pain_score=None, filtering=False)
            summaries = fetch_contact_summary(
                db, list(lead_rows_by_id.keys()),
                {i: l.get("last_contacted_at") for i, l in lead_rows_by_id.items()},
            )
        except Exception as exc:
            _logger.error("include_lead_fields lookup failed: %s", exc)
            raise HTTPException(status_code=503, detail="lead_fields_lookup_failed")

    contacts_out = [
        {
            "id": r.get("id"),
            "first_name": r.get("first_name"),
            "last_name": r.get("last_name"),
            "title": r.get("title"),
            "company": r.get("company"),
            "primary_email": r.get("primary_email"),
            "email_provider": r.get("email_provider"),
            "email_trust": r.get("email_trust"),
            "city": r.get("city"),
            "state": r.get("state"),
            "county": r.get("county"),
            **(_lead_fields(r, lead_rows_by_id.get(str(r.get("business_id"))),
                            summaries.get(str(r.get("business_id")))) if lead_fields_mode else {}),
        }
        for r in rows
    ]

    return {
        "total": total,
        "total_included": include_total,
        "count": len(contacts_out),
        "count_degraded": total is None,
        "contacts": contacts_out,
        "excluded_recent": excluded_recent,
        **({"excluded_frequency": excluded_frequency, "next_after_id": next_after_id,
            "frequency_rule": {"per_product_days": 90, "any_product_days": 30}} if lead_mode else {}),
        **({"excluded_dead_sites": excluded_dead_sites} if exclude_dead_sites else {}),
        "skipped_filters": skipped_filters,
    }


# ─────────────────────────────────────────────────
# GET /kjle/v1/contacts/form-pool
# Business-level (leads) companion to eligible-for-campaign for website-form
# channels (ContactEnginez): the form pool is leads, most of which have no
# contacts row. Same auth (master or contacts:read consumer key), same
# lead fields + contact-frequency rule. Read-only. Ranked pain_score desc.
# ─────────────────────────────────────────────────

@router.get("/contacts/form-pool")
async def contacts_form_pool(
    request: Request,
    has_contact_form: bool = Query(True),
    vertical: Optional[str] = Query(None, description="Vertical group (construction_contractors|retail|real_estate|medical_health|restaurant_food) or raw niche_slug; comma-separated allowed"),
    min_pain_score: Optional[float] = Query(None),
    state: Optional[str] = Query(None),
    city: Optional[str] = Query(None, description="Case-insensitive exact city"),
    exclude_recently_contacted: bool = Query(False, description="Drop businesses contacted by ANY product <30d or by `product` <90d. Fails closed (503)."),
    product: Optional[str] = Query(None),
    exclude_dead_sites: bool = Query(False),
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0, le=100000, description="Deep paging is slow; use the ranked export for bulk"),
    x_api_key: str = Header(...),
):
    from ..lib.contact_frequency import (DNC_BLOCKED_STATUSES, fetch_contact_summary,
                                         niches_for_vertical, violates_frequency_rule)
    db = get_db()
    verify_contacts_read_key(x_api_key, db)
    niches: List[str] = []
    for _v in (vertical or "").split(","):
        if _v.strip():
            niches += niches_for_vertical(_v)
    skipped_filters: List[str] = [f"unrecognized:{k}" for k in request.query_params
                                  if k not in {"has_contact_form", "vertical", "min_pain_score", "state", "city",
                                               "exclude_recently_contacted", "product", "exclude_dead_sites",
                                               "limit", "offset"}]
    if exclude_recently_contacted and not product:
        skipped_filters.append("product_missing_per_product_90d_rule_not_applied")
    try:
        q = (db.table("leads").select(_LEAD_SELECT_COLS)
             .eq("is_active", True).eq("website_has_contact_form", has_contact_form)
             .or_("do_not_contact.is.null,do_not_contact.is.false")
             .or_("dnc_status.is.null,dnc_status.not.in.(" + ",".join(DNC_BLOCKED_STATUSES) + ")"))
        if niches:
            q = q.in_("niche_slug", niches)
        if min_pain_score is not None:
            q = q.gte("pain_score", min_pain_score)
        if state:
            q = q.eq("state", state.upper())
        if city and city.strip():
            q = q.ilike("city", city.strip())
        if exclude_dead_sites:
            from ..lib.dead_site import dead_site_cutoff_iso, dead_site_keep_or
            q = q.or_(dead_site_keep_or(dead_site_cutoff_iso()))
        leads = (q.order("pain_score", desc=True, nullsfirst=False).order("id")
                 .range(offset, offset + limit - 1).execute().data or [])
        sums = fetch_contact_summary(db, [str(l["id"]) for l in leads],
                                     {str(l["id"]): l.get("last_contacted_at") for l in leads})
    except Exception as exc:
        _logger.error("contacts_form_pool failed: %s", exc)
        raise HTTPException(status_code=503, detail=f"form_pool_query_failed: {exc}")

    excluded = {"any_product_30d": 0, "per_product_90d": 0}
    out = []
    for l in leads:
        sm = sums.get(str(l["id"]))
        if exclude_recently_contacted:
            why = violates_frequency_rule(sm, product)
            if why:
                excluded[why] += 1
                continue
        out.append(_lead_fields({"business_id": l["id"]}, l, sm))
    return {
        "count": len(out), "scanned": len(leads), "offset": offset, "limit": limit,
        "next_offset": offset + limit if len(leads) == limit else None,
        "excluded_frequency": excluded,
        "frequency_rule": {"per_product_days": 90, "any_product_days": 30},
        "leads": out, "skipped_filters": skipped_filters,
    }


# ─────────────────────────────────────────────────
# POST /kjle/v1/contacts/queue-reverify-business-domain
# Re-queue CA realtor business-domain 'valid' contacts for TrueList re-verification.
# Clears email_cleaned_at + email_truelist_batch_id; clean_national_realtors.py picks
# them up on its next cron run. Consumer webmail excluded by domain suffix.
# ─────────────────────────────────────────────────

@router.post("/contacts/queue-reverify-business-domain")
async def queue_reverify_business_domain(
    dry_run: bool = Query(False, description="When true, count eligible contacts without updating"),
    x_api_key: str = Header(...),
):
    """Re-queue CA realtor business-domain valid contacts for fresh TrueList verification.

    Scope: is_realtor=true, state='CA', email_valid=true, email_trust='valid',
    primary_email domain NOT in consumer/ISP webmail list (gmail/yahoo/aol/hotmail/
    outlook/icloud/me/live/msn/comcast/sbcglobal/att/verizon/bellsouth/cox).

    Action (dry_run=false): clears email_cleaned_at + email_truelist_batch_id so
    clean_national_realtors.py picks them up on its next cron run. Contacts currently
    stamped pending_batch (email_status='pending_batch') are skipped — already in-flight.
    Already-re-queued contacts (email_cleaned_at IS NULL) are skipped — idempotent.
    """
    verify_api_key(x_api_key)
    db = get_db()

    target_ids: List[str] = []
    _PAGE = 1000
    _offset = 0
    while True:
        try:
            rows = (
                db.table("contacts")
                .select("id, primary_email, email_status, email_cleaned_at")
                .eq("is_realtor", True)
                .eq("state", "CA")
                .eq("email_valid", True)
                .eq("email_trust", "valid")
                .not_.is_("primary_email", "null")
                .range(_offset, _offset + _PAGE - 1)
                .execute()
                .data or []
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"contact_fetch_failed: {exc}")

        for r in rows:
            if r.get("email_status") == "pending_batch":
                continue
            if r.get("email_cleaned_at") is None:
                continue  # already re-queued or never cleaned — skip
            em = (r.get("primary_email") or "").lower()
            domain = em.split("@", 1)[1] if "@" in em else ""
            if not domain or domain in _CONSUMER_DOMAINS:
                continue
            target_ids.append(r["id"])

        if len(rows) < _PAGE:
            break
        _offset += _PAGE

    if dry_run:
        return {"eligible": len(target_ids), "queued": 0, "dry_run": True}

    _CHUNK = 100
    queued = 0
    for i in range(0, len(target_ids), _CHUNK):
        chunk = target_ids[i:i + _CHUNK]
        try:
            db.table("contacts").update({
                "email_cleaned_at": None,
                "email_truelist_batch_id": None,
            }).in_("id", chunk).execute()
            queued += len(chunk)
        except Exception as exc:
            _logger.error(f"[queue_reverify] chunk update failed at offset {i}: {exc}")

    return {"queued": queued, "dry_run": False}
