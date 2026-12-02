"""
Tests for api/routes/outreach_api.py and api/lib/outreach_dossier.py.
DB is mocked; auth dependency is exercised both overridden and for real.
"""
from __future__ import annotations

import uuid
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.lib.outreach_dossier import (
    build_top_pains, bounding_box, format_dossier, haversine_miles, latest_findings,
)
from api.routes import outreach_api
from api.routes.outreach_api import _decode_cursor, _encode_cursor, _validate_value
from api.routes.outreach_contract import _outreach_auth

LID = str(uuid.uuid4())
H = {"Authorization": "Bearer test-outreach-key", "X-KJE-Service": "outreachenginez"}


class Q:
    """Chainable supabase query double that records calls."""

    def __init__(self, data=None, raise_exc=None):
        self.calls = []
        self._data = data if data is not None else []
        self._exc = raise_exc

    def __getattr__(self, name):
        if name == "not_":
            return self

        def f(*a, **k):
            self.calls.append((name, a, k))
            return self
        return f

    def execute(self):
        if self._exc:
            raise self._exc
        r = MagicMock()
        r.data = self._data
        return r

    def called(self, name):
        return [c for c in self.calls if c[0] == name]


def make_db(tables: dict):
    db = MagicMock()
    db.table.side_effect = lambda n: tables.get(n) or Q()
    return db


def client(db) -> TestClient:
    app = FastAPI()
    app.include_router(outreach_api.router, prefix="/kjle/v1")
    app.dependency_overrides[_outreach_auth] = lambda: "outreachenginez"
    c = TestClient(app, raise_server_exceptions=False)
    c._patch = patch("api.routes.outreach_api.get_db", return_value=db)
    c._patch.start()
    return c


@pytest.fixture(autouse=True)
def _stop_patches():
    yield
    patch.stopall()


# ── dossier / top_pains ──────────────────────────────────────────────────────

WEAK = {
    "id": LID, "website": "https://acme.com", "email": "o@acme.com", "phone": "555",
    "outscraper_phone": "555", "website_has_ssl": False, "mobile_friendly": False,
    "pagespeed_mobile": 31, "has_chatbot": False, "google_review_count": 4, "google_stars": 3.5,
    "pain_score": 61, "pain_score_website": 40, "pain_score_reputation": 15, "pain_score_seo": 3,
    "pain_score_social": 1, "pain_score_bizintel": 0, "facebook_url": None, "instagram_url": None,
}


def test_top_pains_ordered_by_subscore_and_capped():
    tp = build_top_pains(WEAK)
    assert len(tp) <= 5
    assert tp[0]["dimension"] == "website"
    assert any("SSL" in p["reason"] for p in tp)
    assert any("PageSpeed 31" in p["reason"] for p in tp)
    dims = [p["dimension"] for p in tp]
    assert dims == sorted(dims, key=lambda d: ["website", "reputation", "seo", "social", "bizintel"].index(d))


def test_top_pains_no_website_and_unknowns_do_not_false_positive():
    assert build_top_pains({"id": LID})[0]["reason"] == "No website on file"
    row = {"id": LID, "website": "https://x.com"}  # everything unknown (None)
    reasons = [p["reason"] for p in build_top_pains(row)]
    assert not any("SSL" in r or "chat" in r or "mobile" in r for r in reasons)


def test_format_dossier_shape_and_merge_findings():
    f = {"extra_phones": {"value": ["555", "777"]}, "page_emails": {"value": ["a@acme.com"]},
         "contact_form_url": {"value": "https://acme.com/contact"}}
    d = format_dossier(WEAK, f, "acme.com")
    assert set(d) >= {"identity", "contact", "socials", "site", "reviews", "pain", "outreach", "findings"}
    assert d["contact"]["phones"] == ["555", "777"]  # deduped, extra appended
    assert d["contact"]["page_emails"] == ["a@acme.com"]
    assert d["contact"]["contact_form_url"] == "https://acme.com/contact"
    assert d["site"]["has_chat_widget"] is False  # falls back to has_chatbot
    assert d["pain"]["website"] == 40.0 and d["pain"]["pain_score"] == 61.0


def test_phones_skip_nulls():
    d = format_dossier({"id": LID, "phone": "555", "outscraper_phone": None})
    assert d["contact"]["phones"] == ["555"]


def test_latest_findings_picks_newest_per_field():
    rows = [
        {"lead_id": LID, "field": "whatsapp", "value": "new", "source": "s", "seen_at": "2"},
        {"lead_id": LID, "field": "whatsapp", "value": "old", "source": "s", "seen_at": "1"},
    ]
    assert latest_findings(rows)[LID]["whatsapp"]["value"] == "new"


def test_geo_helpers():
    assert haversine_miles(33.77, -118.19, 33.77, -118.19) == pytest.approx(0, abs=1e-6)
    assert 355 < haversine_miles(33.77, -118.19, 37.77, -122.42) < 375  # LB -> SF
    la0, la1, ln0, ln1 = bounding_box(34.0, -118.0, 69.0)
    assert la1 - la0 == pytest.approx(2.0) and ln1 > ln0


def test_cursor_roundtrip_and_invalid():
    c = _encode_cursor(42.5, LID)
    assert _decode_cursor(c) == ("42.5", LID)
    assert _decode_cursor(_encode_cursor(None, LID)) == (None, LID)
    with pytest.raises(Exception):
        _decode_cursor("garbage!!")


# ── GET /outreach/leads ──────────────────────────────────────────────────────

def test_leads_filters_applied_and_dossier_returned():
    leads_q = Q([dict(WEAK)])
    db = make_db({"leads": leads_q, "outreach_findings": Q([])})
    c = client(db)
    r = c.get("/kjle/v1/outreach/leads", headers=H, params={
        "niche": "roofing,plumbing", "state": "ca", "min_pain_score": 30, "min_pain_website": 20,
        "has_email": True, "has_social": False, "exclude_contacted_days": 30, "limit": 10,
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == 1 and body["leads"][0]["kjle_lead_id"] == LID
    assert body["leads"][0]["identity"]["business_key"] == "acme.com"
    assert body["next_cursor"] is None
    assert ("in_", ("niche_slug", ["roofing", "plumbing"]), {}) in leads_q.calls
    assert ("in_", ("state", ["CA"]), {}) in leads_q.calls
    assert ("gte", ("pain_score", 30.0), {}) in leads_q.calls
    assert ("gte", ("pain_score_website", 20.0), {}) in leads_q.calls
    assert ("eq", ("is_active", True), {}) in leads_q.calls
    assert any("last_contacted_at.is.null" in c_[1][0] for c_ in leads_q.called("or_"))
    assert len([c_ for c_ in leads_q.called("is_") if c_[1][0].endswith("_url")]) == 4  # has_social=false


def test_leads_next_cursor_when_page_full():
    rows = [dict(WEAK, id=str(uuid.uuid4()), pain_score=50 - i) for i in range(2)]
    c = client(make_db({"leads": Q(rows), "outreach_findings": Q([])}))
    body = c.get("/kjle/v1/outreach/leads", headers=H, params={"limit": 2}).json()
    pain, lid = _decode_cursor(body["next_cursor"])
    assert lid == rows[-1]["id"] and pain == "49"


def test_leads_cursor_applies_keyset_or():
    q = Q([])
    c = client(make_db({"leads": q}))
    r = c.get("/kjle/v1/outreach/leads", headers=H, params={"cursor": _encode_cursor(40, LID)})
    assert r.status_code == 200
    assert any(f"pain_score.lt.40,and(pain_score.eq.40,id.gt.{LID})" in c_[1][0] for c_ in q.called("or_"))


def test_leads_radius_post_filters_and_reports_distance():
    near = dict(WEAK, id=str(uuid.uuid4()), lat=33.78, lng=-118.19)
    far = dict(WEAK, id=str(uuid.uuid4()), lat=34.5, lng=-118.19)
    c = client(make_db({"leads": Q([near, far]), "outreach_findings": Q([])}))
    body = c.get("/kjle/v1/outreach/leads", headers=H,
                 params={"lat": 33.77, "lng": -118.19, "radius_miles": 5}).json()
    assert [x["kjle_lead_id"] for x in body["leads"]] == [near["id"]]
    assert body["leads"][0]["distance_miles"] < 5


@pytest.mark.parametrize("params", [
    {"radius_miles": 5},
    {"cursor": "!!!"},
    {"ids": "not-a-uuid"},
])
def test_leads_bad_requests_400(params):
    c = client(make_db({"leads": Q([])}))
    assert c.get("/kjle/v1/outreach/leads", headers=H, params=params).status_code == 400


def test_leads_limit_cap_422_and_db_error_503():
    c = client(make_db({"leads": Q(raise_exc=RuntimeError("boom"))}))
    assert c.get("/kjle/v1/outreach/leads", headers=H, params={"limit": 101}).status_code == 422
    r = c.get("/kjle/v1/outreach/leads", headers=H)
    assert r.status_code == 503 and r.json()["detail"]["error"]["retryable"] is True


# ── POST /outreach/findings ──────────────────────────────────────────────────

@pytest.mark.parametrize("field,value,ok", [
    ("site_dead", True, True), ("site_dead", "yes", False),
    ("page_emails", ["a@b.com"], True), ("page_emails", ["nope"], False), ("page_emails", [], False),
    ("contact_form_url", "https://x.com/c", True), ("contact_form_url", "ftp://x", False),
    ("form_target_email", "a@b.com", True), ("form_target_email", "ab", False),
    ("extra_phones", ["555"], True), ("whatsapp", "", False), ("form_status", "has_form", True),
])
def test_validate_value(field, value, ok):
    assert (_validate_value(field, value) is None) is ok


def test_findings_store_and_fill_only_null_columns():
    findings_q, leads_q = Q([]), Q([{"id": LID}])
    c = client(make_db({"outreach_findings": findings_q, "leads": leads_q}))
    r = c.post("/kjle/v1/outreach/findings", headers=H, json={"findings": [
        {"lead_id": LID, "field": "form_status", "value": "has_form"},
        {"lead_id": LID, "field": "whatsapp", "value": "+15551234567"},
        {"lead_id": LID, "field": "site_dead", "value": "maybe"},
        {"lead_id": str(uuid.uuid4()), "field": "site_dead", "value": True},
    ]})
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["accepted"] == 2 and len(b["rejected"]) == 2
    assert {x["reason"] for x in b["rejected"]} == {"site_dead must be boolean", "unknown lead_id"}
    inserted = findings_q.called("insert")[0][1][0]
    assert {i["field"] for i in inserted} == {"form_status", "whatsapp"}
    assert all(i["source"] == "outreachenginez" for i in inserted)
    # only form_status has a leads column; update guarded by IS NULL
    assert len(leads_q.called("update")) == 1
    assert leads_q.called("update")[0][1][0] == {"form_status": "has_form"}
    assert ("is_", ("form_status", "null"), {}) in leads_q.calls
    assert b["leads_updated"] == 1


def test_findings_bad_lead_id_and_empty_rejected_422():
    c = client(make_db({}))
    assert c.post("/kjle/v1/outreach/findings", headers=H,
                  json={"findings": [{"lead_id": "x", "field": "site_dead", "value": True}]}).status_code == 422
    assert c.post("/kjle/v1/outreach/findings", headers=H, json={"findings": []}).status_code == 422
    assert c.post("/kjle/v1/outreach/findings", headers=H,
                  json={"findings": [{"lead_id": LID, "field": "email", "value": "a@b.c"}]}).status_code == 422


def test_findings_idempotency_replay_skips_writes():
    findings_q = Q([])
    db = make_db({"outreach_findings": findings_q, "leads": Q([{"id": LID}])})
    c = client(db)
    with patch("api.routes.outreach_api._idempotency_check", return_value=(200, {"status": "ok", "accepted": 7})):
        r = c.post("/kjle/v1/outreach/findings", headers={**H, "Idempotency-Key": "k1"},
                   json={"findings": [{"lead_id": LID, "field": "site_dead", "value": True}]})
    assert r.json()["accepted"] == 7 and not findings_q.called("insert")


# ── signals ──────────────────────────────────────────────────────────────────

def test_signals_list_filters_and_cursor():
    rows = [{"id": 5, "lead_id": LID, "type": "pain_score_change", "detail": {}, "detected_at": "t", "consumed_at": None}]
    sq = Q(rows)
    db = make_db({"outreach_signals": sq})
    c = client(db)
    r = c.get("/kjle/v1/outreach/signals", headers=H, params={
        "since": "2026-12-01T00:00:00Z", "unconsumed": "true", "type": "site_dead,signal_permit",
        "after_id": 4, "limit": 1})
    assert r.status_code == 200, r.text
    assert r.json()["next_cursor"] == 5 and r.json()["signals"] == rows
    assert ("is_", ("consumed_at", "null"), {}) in sq.calls
    assert ("in_", ("type", ["site_dead", "signal_permit"]), {}) in sq.calls
    assert ("gt", ("id", 4), {}) in sq.calls
    db.rpc.assert_called_once_with("outreach_scan_table_signals", {"min_interval": "5 minutes"})


def test_signals_list_survives_scan_failure():
    sq = Q([])
    db = make_db({"outreach_signals": sq})
    db.rpc.side_effect = RuntimeError("rpc missing")
    assert client(db).get("/kjle/v1/outreach/signals", headers=H).status_code == 200


def test_signals_ack():
    sq = Q([{"id": 1}, {"id": 2}])
    c = client(make_db({"outreach_signals": sq}))
    r = c.post("/kjle/v1/outreach/signals/ack", headers=H, json={"ids": [1, 2, 3]})
    assert r.json()["acked"] == 2 and r.json()["requested"] == 3
    assert ("is_", ("consumed_at", "null"), {}) in sq.calls  # idempotent: never re-stamps
    assert c.post("/kjle/v1/outreach/signals/ack", headers=H, json={"ids": []}).status_code == 422


# ── auth is the shared contract auth ─────────────────────────────────────────

def test_real_auth_required_on_all_endpoints():
    app = FastAPI()
    app.include_router(outreach_api.router, prefix="/kjle/v1")
    c = TestClient(app, raise_server_exceptions=False)
    assert c.get("/kjle/v1/outreach/leads").status_code == 401
    assert c.get("/kjle/v1/outreach/signals", headers={"Authorization": "Bearer test-outreach-key"}).status_code == 401  # no X-KJE-Service
    assert c.post("/kjle/v1/outreach/findings", json={"findings": []}).status_code == 401
    assert c.post("/kjle/v1/outreach/signals/ack", json={"ids": [1]}).status_code == 401
    with patch("api.routes.outreach_api.get_db", return_value=make_db({"outreach_signals": Q([])})):
        ok = c.get("/kjle/v1/outreach/signals", headers=H)
    assert ok.status_code == 200
