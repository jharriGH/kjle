"""TASK-DEADSITE-1202: dead-site signal ingestion + opt-in exclusion (card 3486)."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import api.routes.contacts as contacts_mod
from api.lib.dead_site import dead_site_keep_or, derive_website_status
from tests.test_outreach_contract import VALID_HEADERS


class Rec:
    """Chainable query double: records calls, returns canned data per table."""

    def __init__(self, store, table):
        self.store, self.table = store, table
        self.calls = []

    def __getattr__(self, name):
        if name == "not_":
            return self

        def f(*a, **k):
            self.calls.append((name, a, k))
            return self
        return f

    def execute(self):
        self.store["queries"].append(self)
        r = MagicMock()
        r.data = self.store["data"].get(self.table, [])
        r.count = len(r.data)
        return r


class FakeDB:
    def __init__(self, data):
        self.store = {"data": data, "queries": []}

    def table(self, name):
        return Rec(self.store, name)


def test_derive_status():
    assert derive_website_status(True, None, None, None) == "dead"
    assert derive_website_status(None, True, 200, True) == "parked"
    assert derive_website_status(None, None, 301, None) == "redirect"
    assert derive_website_status(None, None, 200, None) == "live"
    assert derive_website_status(None, None, None, True) == "live"
    assert derive_website_status(False, None, None, None) == "live"
    assert derive_website_status(None, None, None, None) is None
    assert derive_website_status(None, None, None, None, "dead") == "dead"
    assert derive_website_status(None, None, None, None, "bogus") is None


def _signals(items):
    from api.routes.outreach_contract import router
    db = FakeDB({})
    app = FastAPI()
    app.include_router(router, prefix="/kjle/v1")
    with patch("api.routes.outreach_contract.get_db", return_value=db):
        r = TestClient(app, raise_server_exceptions=False).post(
            "/kjle/v1/outreach/signals", json={"items": items}, headers=VALID_HEADERS)
    return r, db


def _update_payload(db):
    ups = [c for q in db.store["queries"] if q.table == "leads" for c in q.calls if c[0] == "update"]
    return ups[-1][1][0]


def test_dead_site_signal_maps_columns():
    r, db = _signals([{
        "kjle_lead_id": "lead-1", "site_dead": True, "website_status_code": 503,
        "scanned_at": "2026-11-20T10:00:00Z",
    }])
    assert r.status_code == 200 and r.json()["updated"] == 1
    p = _update_payload(db)
    assert p["site_dead"] is True
    assert p["website_status"] == "dead"
    assert p["website_status_code"] == 503
    assert p["website_checked_at"].startswith("2026-11-20T10:00:00")


def test_parked_redirect_live_and_default_scan_time():
    for item, want in [
        ({"website_is_parked": True}, "parked"),
        ({"website_status_code": 302}, "redirect"),
        ({"website_reachable": True, "website_status_code": 200}, "live"),
    ]:
        r, db = _signals([{"kjle_lead_id": "lead-2", **item}])
        assert r.json()["updated"] == 1
        p = _update_payload(db)
        assert p["website_status"] == want
        assert p["website_checked_at"]


def test_legacy_signal_untouched():
    r, db = _signals([{"kjle_lead_id": "lead-3", "form_status": "found", "builder": "wordpress"}])
    p = _update_payload(db)
    assert "website_status" not in p and "website_checked_at" not in p


def _contacts_client(db):
    app = FastAPI()
    app.include_router(contacts_mod.router, prefix="/kjle/v1")
    return TestClient(app, raise_server_exceptions=False)


def _contacts_get(db, qs=""):
    hdr = {"x-api-key": contacts_mod.API_SECRET_KEY}
    with patch.object(contacts_mod, "get_db", return_value=db):
        return _contacts_client(db).get(
            f"/kjle/v1/contacts/eligible-for-campaign{qs}", headers=hdr)


def _contacts_data():
    return {
        "contacts": [
            {"id": 1, "primary_email": "a@x.com", "business_id": "biz-dead"},
            {"id": 2, "primary_email": "b@x.com", "business_id": "biz-live"},
        ],
        "leads": [{"id": "biz-dead"}],
    }


def test_contacts_default_unchanged_returns_dead_site_contact():
    db = FakeDB(_contacts_data())
    r = _contacts_get(db)
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 2
    assert "excluded_dead_sites" not in body
    assert all(q.table == "contacts" for q in db.store["queries"])
    sel = [c for q in db.store["queries"] for c in q.calls if c[0] == "select"]
    assert not any("business_id" in str(c) for c in sel)
    assert all("business_id" not in c for c in body["contacts"])


def test_contacts_exclude_dead_sites_drops_dead():
    db = FakeDB(_contacts_data())
    r = _contacts_get(db, "?exclude_dead_sites=true")
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 1 and body["contacts"][0]["id"] == 2
    assert body["excluded_dead_sites"] == 1
    lead_q = [q for q in db.store["queries"] if q.table == "leads"][0]
    names = [c[0] for c in lead_q.calls]
    assert ("eq", ("website_status", "dead"), {}) in lead_q.calls
    assert "gte" in names


def test_search_flag_default_off_and_on():
    from api.routes.outreach_contract import router
    results = {}
    for flag in (False, True):
        db = FakeDB({"leads": []})
        app = FastAPI()
        app.include_router(router, prefix="/kjle/v1")
        with patch("api.routes.outreach_contract.get_db", return_value=db):
            body = {"filters": {"niche_slugs": ["realestate"]}}
            if flag:
                body["exclude_dead_sites"] = True
            r = TestClient(app, raise_server_exceptions=False).post(
                "/kjle/v1/outreach/leads/search", json=body, headers=VALID_HEADERS)
        assert r.status_code == 200
        calls = [c for q in db.store["queries"] for c in q.calls]
        results[flag] = [c for c in calls if c[0] == "or_" and "website_status" in str(c)]
    assert results[False] == []
    assert len(results[True]) == 1
    assert results[True][0][1][0].startswith("website_status.is.null,website_status.neq.dead")


def test_keep_or_shape():
    s = dead_site_keep_or("2026-11-01T00:00:00+00:00")
    assert "website_checked_at.lt.2026-11-01T00:00:00+00:00" in s
