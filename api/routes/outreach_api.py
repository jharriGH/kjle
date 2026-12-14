"""
KJLE — OutreachEnginez API v1 (2026-12-02). Additive; reads existing scoring/enrichment.

  GET  /outreach/leads           — dossier per lead (filters + keyset cursor)
  POST /outreach/findings        — GAP-field write-back from ContactEnginez/ScanEnginez
  GET  /outreach/signals         — poll signals (since / unconsumed / type / after_id)
  POST /outreach/signals/ack     — mark signals consumed

Auth: identical to the Outreach Contract v1 (outreach_contract._outreach_auth):
      Authorization: Bearer <per-consumer key or OUTREACH_API_KEY> + X-KJE-Service header.
Error body: {error:{code, message, retryable}}
"""
from __future__ import annotations

import base64
import logging
import re
import uuid as _uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, field_validator

from ..database import get_db
from ..lib.outreach_dossier import (
    DOSSIER_COLS, bounding_box, format_dossier, haversine_miles, latest_findings,
)
from .outreach_contract import (
    _business_key, _idempotency_check, _idempotency_store, _outreach_auth,
)

logger = logging.getLogger(__name__)
from ..lib.key_gate import require_read_key, require_scope
router = APIRouter()

_MAX_LEADS_PAGE = 100
_SOCIAL_COLS = ("facebook_url", "instagram_url", "linkedin_url", "twitter_url")


def _err(status: int, code: str, message: str, retryable: bool = False) -> HTTPException:
    return HTTPException(status_code=status, detail={"error": {"code": code, "message": message, "retryable": retryable}})


def _csv(v: Optional[str]) -> list[str]:
    return [x.strip() for x in (v or "").split(",") if x.strip()]


def _safe_like(v: str) -> str:
    return re.sub(r"[,()*%]", "", v).strip()


# ── cursor: base64url("<pain_score|null>|<lead uuid>") ───────────────────────

def _encode_cursor(pain: Any, lead_id: str) -> str:
    raw = f"{'null' if pain is None else pain}|{lead_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[Optional[str], str]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        pain, lead_id = raw.split("|", 1)
        _uuid.UUID(lead_id)
        if pain != "null":
            float(pain)
        return (None if pain == "null" else pain), lead_id
    except Exception:
        raise _err(400, "invalid_cursor", "cursor is not a valid outreach cursor")


# ── 1. GET /outreach/leads ───────────────────────────────────────────────────

@router.get("/outreach/leads", dependencies=[Depends(_outreach_auth), Depends(require_read_key)])
async def outreach_leads(
    niche: Optional[str] = Query(None, description="niche_slug, comma-separated"),
    category: Optional[str] = Query(None, description="substring match on category"),
    state: Optional[str] = Query(None, description="2-letter state, comma-separated"),
    city: Optional[str] = Query(None),
    lat: Optional[float] = Query(None),
    lng: Optional[float] = Query(None),
    radius_miles: Optional[float] = Query(None, gt=0, le=500),
    min_pain_score: Optional[float] = Query(None),
    min_pain_website: Optional[float] = Query(None),
    min_pain_reputation: Optional[float] = Query(None),
    min_pain_seo: Optional[float] = Query(None),
    min_pain_social: Optional[float] = Query(None),
    min_pain_bizintel: Optional[float] = Query(None),
    has_website: Optional[bool] = Query(None),
    has_email: Optional[bool] = Query(None),
    has_social: Optional[bool] = Query(None),
    exclude_contacted_days: Optional[int] = Query(None, ge=0, le=3650),
    ids: Optional[str] = Query(None, description="comma-separated lead UUIDs (max 100); fetch specific dossiers"),
    limit: int = Query(25, ge=1, le=_MAX_LEADS_PAGE),
    cursor: Optional[str] = Query(None),
):
    if (radius_miles is not None) != (lat is not None and lng is not None):
        raise _err(400, "bad_request", "radius_miles requires lat and lng (and vice versa)")

    db = get_db()
    q = db.table("leads").select(DOSSIER_COLS).eq("is_active", True)
    q = q.or_("do_not_contact.is.null,do_not_contact.eq.false")

    id_list = _csv(ids)
    if id_list:
        if len(id_list) > _MAX_LEADS_PAGE:
            raise _err(400, "bad_request", f"ids exceeds maximum of {_MAX_LEADS_PAGE}")
        try:
            id_list = [str(_uuid.UUID(i)) for i in id_list]
        except ValueError:
            raise _err(400, "bad_request", "ids must be UUIDs")
        q = q.in_("id", id_list)

    if niche:
        q = q.in_("niche_slug", _csv(niche))
    if category and _safe_like(category):
        q = q.ilike("category", f"%{_safe_like(category)}%")
    if state:
        q = q.in_("state", [s.upper() for s in _csv(state)])
    if city and _safe_like(city):
        q = q.ilike("city", _safe_like(city))
    if radius_miles is not None:
        la0, la1, ln0, ln1 = bounding_box(lat, lng, radius_miles)
        q = q.gte("lat", la0).lte("lat", la1).gte("lng", ln0).lte("lng", ln1)

    for col, val in (
        ("pain_score", min_pain_score),
        ("pain_score_website", min_pain_website),
        ("pain_score_reputation", min_pain_reputation),
        ("pain_score_seo", min_pain_seo),
        ("pain_score_social", min_pain_social),
        ("pain_score_bizintel", min_pain_bizintel),
    ):
        if val is not None:
            q = q.gte(col, val)

    if has_website is True:
        q = q.not_.is_("website", "null").neq("website", "")
    elif has_website is False:
        q = q.or_("website.is.null,website.eq.")
    if has_email is True:
        q = q.not_.is_("email", "null").neq("email", "")
    elif has_email is False:
        q = q.or_("email.is.null,email.eq.")
    if has_social is True:
        q = q.or_(",".join(f"{c}.not.is.null" for c in _SOCIAL_COLS))
    elif has_social is False:
        for c in _SOCIAL_COLS:
            q = q.is_(c, "null")
    if exclude_contacted_days is not None:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=exclude_contacted_days)).isoformat()
        q = q.or_(f"last_contacted_at.is.null,last_contacted_at.lt.{cutoff}")

    if cursor:
        pain, last_id = _decode_cursor(cursor)
        if pain is None:
            q = q.or_(f"and(pain_score.is.null,id.gt.{last_id})")
        else:
            q = q.or_(f"pain_score.lt.{pain},and(pain_score.eq.{pain},id.gt.{last_id}),pain_score.is.null")

    q = q.order("pain_score", desc=True, nullsfirst=False).order("id").limit(limit)

    try:
        rows = q.execute().data or []
    except Exception as exc:
        logger.error(f"[outreach/leads] query failed: {exc}")
        raise _err(503, "db_error", "database query failed", True)

    next_cursor = _encode_cursor(rows[-1].get("pain_score"), str(rows[-1]["id"])) if len(rows) == limit else None

    if radius_miles is not None:
        kept = []
        for r in rows:
            if r.get("lat") is None or r.get("lng") is None:
                continue
            d = haversine_miles(lat, lng, float(r["lat"]), float(r["lng"]))
            if d <= radius_miles:
                r["_distance_miles"] = round(d, 1)
                kept.append(r)
        rows = kept

    findings: dict[str, dict[str, dict]] = {}
    if rows:
        try:
            fr = (
                db.table("outreach_findings")
                .select("lead_id,field,value,source,seen_at")
                .in_("lead_id", [str(r["id"]) for r in rows])
                .order("seen_at", desc=True)
                .execute()
            )
            findings = latest_findings(fr.data or [])
        except Exception as exc:
            logger.warning(f"[outreach/leads] findings lookup failed: {exc}")

    dossiers = [
        format_dossier(r, findings.get(str(r["id"])), _business_key(r.get("website"), r.get("email"), str(r["id"])))
        for r in rows
    ]
    return {"leads": dossiers, "count": len(dossiers), "next_cursor": next_cursor,
            "as_of": datetime.now(timezone.utc).isoformat()}


# ── 2. POST /outreach/findings ───────────────────────────────────────────────

FindingField = Literal[
    "contact_form_url", "form_status", "form_target_email", "page_emails",
    "whatsapp", "extra_phones", "site_dead",
]
_STR_FIELDS = {"contact_form_url", "form_status", "form_target_email", "whatsapp"}
_LIST_FIELDS = {"page_emails", "extra_phones"}
_LEAD_NULL_ONLY_FIELDS = {"form_status", "site_dead"}  # fields with a matching leads column


class Finding(BaseModel):
    lead_id: str
    field: FindingField
    value: Any
    source: Optional[str] = None
    seen_at: Optional[datetime] = None

    @field_validator("lead_id")
    @classmethod
    def _uuid(cls, v: str) -> str:
        return str(_uuid.UUID(v))


def _validate_value(field: str, value: Any) -> Optional[str]:
    """Return an error string if value is wrong for field, else None."""
    if field == "site_dead":
        return None if isinstance(value, bool) else "site_dead must be boolean"
    if field in _LIST_FIELDS:
        if not isinstance(value, list) or not value or len(value) > 50 or not all(isinstance(x, str) and x.strip() for x in value):
            return f"{field} must be a non-empty list of strings (max 50)"
        if field == "page_emails" and not all("@" in x for x in value):
            return "page_emails entries must be email addresses"
        return None
    if field in _STR_FIELDS:
        if not isinstance(value, str) or not value.strip() or len(value) > 2048:
            return f"{field} must be a non-empty string (max 2048)"
        if field == "form_target_email" and "@" not in value:
            return "form_target_email must be an email address"
        if field == "contact_form_url" and not value.lower().startswith(("http://", "https://")):
            return "contact_form_url must be an http(s) URL"
    return None


class FindingsRequest(BaseModel):
    findings: list[Finding]

    @field_validator("findings")
    @classmethod
    def _cap(cls, v):
        if not v or len(v) > 500:
            raise ValueError("findings must contain 1-500 items")
        return v


@router.post("/outreach/findings", dependencies=[Depends(_outreach_auth), Depends(require_scope("write","findings:write"))])
async def outreach_findings(
    req: FindingsRequest,
    service: str = Depends(_outreach_auth),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
):
    db = get_db()
    endpoint = "POST /outreach/findings"
    cached = _idempotency_check(db, idempotency_key, endpoint)
    if cached is not None:
        return cached[1]

    now_iso = datetime.now(timezone.utc).isoformat()
    rejected: list[dict] = []
    valid: list[tuple[int, Finding]] = []
    for i, f in enumerate(req.findings):
        err = _validate_value(f.field, f.value)
        if err:
            rejected.append({"index": i, "lead_id": f.lead_id, "reason": err})
        else:
            valid.append((i, f))

    try:
        lead_ids = sorted({f.lead_id for _, f in valid})
        existing: set[str] = set()
        for k in range(0, len(lead_ids), 100):
            res = db.table("leads").select("id").in_("id", lead_ids[k:k + 100]).execute()
            existing.update(str(r["id"]) for r in (res.data or []))
    except Exception as exc:
        logger.error(f"[outreach/findings] lead lookup failed: {exc}")
        raise _err(503, "db_error", "database query failed", True)

    to_insert: list[dict] = []
    for i, f in valid:
        if f.lead_id not in existing:
            rejected.append({"index": i, "lead_id": f.lead_id, "reason": "unknown lead_id"})
            continue
        to_insert.append({
            "lead_id": f.lead_id, "field": f.field, "value": f.value,
            "source": f.source or service,
            "seen_at": (f.seen_at or datetime.now(timezone.utc)).isoformat(),
        })

    try:
        for k in range(0, len(to_insert), 200):
            db.table("outreach_findings").insert(to_insert[k:k + 200]).execute()
    except Exception as exc:
        logger.error(f"[outreach/findings] insert failed: {exc}")
        raise _err(503, "db_error", "failed to store findings", True)

    # Fill leads only where the column is currently NULL (never overwrite).
    leads_updated = 0
    for row in to_insert:
        if row["field"] not in _LEAD_NULL_ONLY_FIELDS:
            continue
        try:
            res = (
                db.table("leads").update({row["field"]: row["value"]})
                .eq("id", row["lead_id"]).is_(row["field"], "null").execute()
            )
            leads_updated += len(res.data or [])
        except Exception as exc:
            logger.warning(f"[outreach/findings] leads fill failed id={row['lead_id']}: {exc}")

    body = {
        "status": "ok", "accepted": len(to_insert), "rejected": rejected,
        "leads_updated": leads_updated, "as_of": now_iso,
    }
    _idempotency_store(db, idempotency_key, endpoint, 200, body)
    return body


# ── 3. GET /outreach/signals, POST /outreach/signals/ack ─────────────────────

@router.get("/outreach/signals", dependencies=[Depends(_outreach_auth), Depends(require_read_key)])
async def outreach_signals_list(
    since: Optional[datetime] = Query(None, description="ISO-8601; detected_at >= since"),
    unconsumed: bool = Query(False),
    type: Optional[str] = Query(None, description="signal type, comma-separated"),
    lead_id: Optional[str] = Query(None),
    after_id: Optional[int] = Query(None, ge=0, description="cursor: return signals with id > after_id"),
    limit: int = Query(100, ge=1, le=500),
):
    db = get_db()
    # Link any new permit/violation/funded/formd rows to leads (throttled in SQL, ~5 min).
    try:
        db.rpc("outreach_scan_table_signals", {"min_interval": "5 minutes"}).execute()
    except Exception as exc:
        logger.warning(f"[outreach/signals] table-signal scan skipped: {exc}")

    q = db.table("outreach_signals").select("id,lead_id,type,detail,detected_at,consumed_at")
    if since:
        q = q.gte("detected_at", since.isoformat())
    if unconsumed:
        q = q.is_("consumed_at", "null")
    if type:
        q = q.in_("type", [t.strip() for t in type.split(",") if t.strip()])
    if lead_id:
        try:
            q = q.eq("lead_id", str(_uuid.UUID(lead_id)))
        except ValueError:
            raise _err(400, "bad_request", "lead_id must be a UUID")
    if after_id is not None:
        q = q.gt("id", after_id)
    q = q.order("id").limit(limit)

    try:
        rows = q.execute().data or []
    except Exception as exc:
        logger.error(f"[outreach/signals] query failed: {exc}")
        raise _err(503, "db_error", "database query failed", True)

    return {
        "signals": rows,
        "count": len(rows),
        "next_cursor": rows[-1]["id"] if len(rows) == limit else None,
        "as_of": datetime.now(timezone.utc).isoformat(),
    }


class AckRequest(BaseModel):
    ids: list[int]

    @field_validator("ids")
    @classmethod
    def _cap(cls, v):
        if not v or len(v) > 1000:
            raise ValueError("ids must contain 1-1000 items")
        return v


@router.post("/outreach/signals/ack", dependencies=[Depends(_outreach_auth), Depends(require_scope("write","signals:write"))])
async def outreach_signals_ack(req: AckRequest):
    db = get_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        res = (
            db.table("outreach_signals").update({"consumed_at": now_iso})
            .in_("id", req.ids).is_("consumed_at", "null").execute()
        )
    except Exception as exc:
        logger.error(f"[outreach/signals/ack] failed: {exc}")
        raise _err(503, "db_error", "database update failed", True)
    return {"status": "ok", "acked": len(res.data or []), "requested": len(req.ids), "as_of": now_iso}
