"""Regression: absent/empty mapped columns must not blank an email set by another column.

LeadSays feeder maps BOTH "email" and "Email Address" -> email, but files only carry
"email". The old loop did row.get("Email Address", "") and overwrote the real value.
"""
from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

from api.routes.csv_import import ImportOptions, import_csv

FM = {
    "email": "email",
    "Email Address": "email",
    "phone": "phone",
    "business_name": "business_name",
}


class Q:
    def __init__(self, db, table):
        self.db, self.table, self.op, self.payload = db, table, None, None

    def __getattr__(self, name):
        def f(*a, **k):
            if name in ("upsert", "insert"):
                self.op, self.payload = name, a[0]
            return self
        return f

    def execute(self):
        r = MagicMock()
        r.count = 0
        if self.table == "csv_uploads":
            r.data = [{"payload": self.db.upload}]
        elif self.table == "leads" and self.op == "upsert":
            self.db.inserted.extend(self.payload)
            r.data = list(self.payload)
        else:
            r.data = []
        return r


class FakeDB:
    def __init__(self, rows):
        self.upload = {"filename": "t.csv", "rows": rows, "headers": list(rows[0])}
        self.inserted = []

    def table(self, name):
        return Q(self, name)


def _run(rows, mapping=FM):
    db = FakeDB(rows)
    asyncio.run(import_csv("uid", ImportOptions(field_mapping=mapping), db=db))
    return db.inserted


def test_absent_mapped_column_does_not_blank_email():
    rows = [{"email": "owner@acme-plumbing.com", "phone": "3105551234", "business_name": "Acme Plumbing"}]
    leads = _run(rows)
    assert len(leads) == 1
    assert leads[0]["email"] == "owner@acme-plumbing.com"
    assert leads[0]["contactable"] is True


def test_empty_later_column_does_not_blank_email():
    rows = [{"email": "owner@acme-plumbing.com", "Email Address": "  ",
             "phone": "3105551234", "business_name": "Acme Plumbing"}]
    assert _run(rows)[0]["email"] == "owner@acme-plumbing.com"


def test_present_later_column_still_maps():
    rows = [{"Email Address": "x@acme-plumbing.com", "phone": "3105551234", "business_name": "Acme"}]
    assert _run(rows)[0]["email"] == "x@acme-plumbing.com"
