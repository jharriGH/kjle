"""Daemon scan-path tests with a fake DB (no network). Needs dummy Supabase env."""
import asyncio, os, sys
os.environ.setdefault("SUPABASE_URL", "http://x.invalid")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "k")
import pytest

daemon = pytest.importorskip("workers.enrich_daemon.daemon")


class Q:
    def __init__(self, log, table): self.log, self.t, self.ops = log, table, []
    def update(self, p): self.ops.append(("update", p)); return self
    def insert(self, p): self.ops.append(("insert", p)); return self
    def eq(self, *a): self.ops.append(("eq", a)); return self
    def is_(self, *a): self.ops.append(("is", a)); return self
    def execute(self): self.log.append((self.t, self.ops)); return type("R", (), {"data": []})()


class DB:
    def __init__(self): self.log = []
    def table(self, t): return Q(self.log, t)


HTML = ('<html><a href="mailto:info@acme.com">m</a><a href="https://wa.me/15551230000">w</a>'
        '<a href="https://m.me/acmeco">m</a><a href="https://www.yelp.com/biz/acme-co">y</a>'
        '<p>Owner: John Smith</p></html>')


def _run(lead, scan_only, html=HTML):
    async def fake_fetch(_w): return (html, "https://acme.com/") if html else (None, None)
    daemon.safe_fetch_html = fake_fetch
    daemon._scan_ready = True
    db = DB()
    fn = daemon._scan_lead if scan_only else daemon._enrich_lead
    res = asyncio.run(fn(lead, db, asyncio.Semaphore(1)))
    return res, db.log


def test_backlog_scan_writes_columns_and_guarded_fields():
    res, log = _run({"id": 1, "website": "acme.com", "email": None, "owner_name": None, "_scan_only": True}, True)
    assert res == "ok"
    ups = [dict(o[1]) if False else [x for x in ops if x[0] == "update"][0][1] for t, ops in log if t == "leads"]
    assert ups[0]["whatsapp"] == "https://wa.me/15551230000" and ups[0]["messenger"] == "https://m.me/acmeco"
    assert ups[0]["yelp_url"] == "https://www.yelp.com/biz/acme-co" and "scan_fields_at" in ups[0]
    assert "email" not in ups[0] and "enrichment_stage" not in ups[0]
    guarded = [ops for t, ops in log if any(x[0] == "is" for x in ops)]
    assert len(guarded) == 2  # email + owner, both NULL-guarded
    flat = str(log)
    assert "email_status" not in flat and "email_valid" not in flat and "email_cleaned_at" not in flat


def test_existing_email_not_overwritten_and_unreachable_stamped():
    res, log = _run({"id": 2, "website": "acme.com", "email": "x@y.com", "owner_name": "A B", "_scan_only": True}, True)
    assert not any(any(x[0] == "is" for x in ops) for t, ops in log)
    res, log = _run({"id": 3, "website": "dead.com", "_scan_only": True}, True, html=None)
    assert res == "unreachable" and "scan_fields_at" in str(log) and "enrichment_stage" not in str(log)
