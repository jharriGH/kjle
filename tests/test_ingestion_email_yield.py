from __future__ import annotations

from unittest.mock import MagicMock

from api.routes.health_watchdog import check_ingestion_email_yield


class DB:
    def __init__(self, created, with_email, prior_status=None):
        self.counts = [created, with_email]
        self.prior, self.upserts = prior_status, []

    def table(self, name):
        db, state = self, {"t": name}

        class Q:
            def __getattr__(s, n):
                if n == "not_":
                    return s
                def f(*a, **k):
                    if n == "upsert":
                        db.upserts.append(a[0])
                    return s
                return f

            def execute(s):
                r = MagicMock()
                if state["t"] == "leads":
                    r.count = db.counts.pop(0)
                else:
                    r.data = [{"status": db.prior}] if db.prior else []
                return r
        return Q()


def test_red_when_volume_high_and_rate_low():
    db = DB(26045, 0)
    out = check_ingestion_email_yield(db)
    assert out["status"] == "red" and out["transitioned_red"]
    assert out["detail"] == "created=26045 with_email=0 rate=0.0%"
    assert db.upserts[0]["job_key"] == "ingestion_email_yield"


def test_healthy_when_rate_ok_or_volume_low():
    assert check_ingestion_email_yield(DB(5000, 2500))["status"] == "healthy"
    assert check_ingestion_email_yield(DB(100, 0))["status"] == "healthy"


def test_no_retransition_when_already_red():
    assert check_ingestion_email_yield(DB(3000, 10, "red"))["transitioned_red"] is False
