"""Production behavior: a lead first ingested WITHOUT email (fingerprint exists,
email NULL) must gain the email when the same business re-arrives with one.
Old code: fingerprint hit -> row skipped as duplicate -> email never captured.
A non-empty existing email must never be overwritten."""
from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

from api.routes.csv_import import ImportOptions, _compute_fingerprint, import_csv

FM = {"email": "email", "Email Address": "email", "phone": "phone", "name": "business_name"}
P1, P2 = "3105550101", "3105550102"
FP1, FP2 = _compute_fingerprint(P1, "Acme"), _compute_fingerprint(P2, "Beta")


class Q:
    def __init__(self, db, table):
        self.db, self.table, self.op, self.payload, self.eqs, self.ins = db, table, None, None, {}, {}

    def select(self, cols, **k):
        self.op = "select"; self.cols = cols; return self

    def in_(self, col, vals):
        self.ins[col] = vals; return self

    def eq(self, col, v):
        self.eqs[col] = v; return self

    def update(self, patch):
        self.op, self.payload = "update", patch; return self

    def upsert(self, rows, **k):
        self.op, self.payload = "upsert", rows; return self

    def __getattr__(self, name):
        return lambda *a, **k: self

    def execute(self):
        r = MagicMock(); r.count = 0; r.data = []
        d = self.db
        if self.table == "csv_uploads":
            r.data = [{"payload": d.upload}]
        elif self.table == "leads" and self.op == "select":
            if "fingerprint" in self.ins and "id" in self.cols:
                r.data = [dict(x) for x in d.existing if x["fingerprint"] in self.ins["fingerprint"]]
            elif "fingerprint" in self.ins:
                r.data = [{"fingerprint": x["fingerprint"]} for x in d.existing]
            elif "phone" in self.ins:
                r.data = [{"phone": x["phone"]} for x in d.existing]
        elif self.table == "leads" and self.op == "update":
            for x in d.existing:
                if x["id"] == self.eqs.get("id"):
                    if "email" in self.payload and x.get("email"):
                        return r  # guard: never overwrite non-empty email
                    x.update(self.payload); d.updates.append(self.payload); r.data = [x]
        elif self.table == "leads" and self.op == "upsert":
            r.data = []
        return r


class FakeDB:
    def __init__(self, rows, existing):
        self.upload = {"filename": "t.csv", "rows": rows, "headers": list(rows[0])}
        self.existing, self.updates = existing, []

    def table(self, n):
        return Q(self, n)


def test_existing_null_email_is_filled_and_nonempty_never_overwritten():
    existing = [
        {"id": 1, "fingerprint": FP1, "phone": P1, "email": None, "website": None},
        {"id": 2, "fingerprint": FP2, "phone": P2, "email": "keep@beta.com", "website": None},
    ]
    rows = [
        {"name": "Acme", "phone": P1, "email": "hi@acme.com"},
        {"name": "Beta", "phone": P2, "email": "other@beta.com"},
    ]
    db = FakeDB(rows, existing)
    out = asyncio.run(import_csv("u", ImportOptions(field_mapping=FM), db=db))
    assert existing[0]["email"] == "hi@acme.com" and existing[0]["contactable"] is True
    assert existing[1]["email"] == "keep@beta.com"
    assert out["email_filled"] == 1
