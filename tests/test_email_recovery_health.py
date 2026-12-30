"""email_recovery_health watchdog: stalled-cleaning / flatlined-recovery logic."""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from api.routes.health_watchdog import check_email_recovery_health, evaluate_email_recovery

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)


def test_stalled_cleaning_red():
    assert evaluate_email_recovery(0, 500_000, 1000, True) == ("red", ["cleaning stalled"])


def test_no_backlog_zero_throughput_ok():
    assert evaluate_email_recovery(0, 0, 1000, True)[0] == "healthy"


def test_flatlined_recovery_red_only_while_refeeding():
    assert evaluate_email_recovery(70_000, 10, 0, True) == ("red", ["recovery flatlined"])
    assert evaluate_email_recovery(70_000, 10, 0, False)[0] == "healthy"


def test_no_baseline_never_red_on_recovery():
    assert evaluate_email_recovery(70_000, 10, None, True)[0] == "healthy"


class FakeDB:
    def __init__(self, counts, snaps, active="true", prior=None):
        self.counts, self.snaps, self.active, self.prior = list(counts), snaps, active, prior
        self.upserts = []

    def table(self, name):
        db, st = self, {"t": name, "k": None}

        class Q:
            def eq(s, col, v):
                st["k"] = v; return s
            def __getattr__(s, n):
                if n == "not_":
                    return s
                def f(*a, **k):
                    if n == "upsert":
                        db.upserts.append((st["t"], a[0]))
                    return s
                return f
            def execute(s):
                r = MagicMock()
                if st["t"] == "leads":
                    r.count = db.counts.pop(0)
                elif st["t"] == "admin_settings":
                    v = db.snaps if st["k"] == "email_recovery_snapshots" else db.active
                    r.data = [{"value": v}]
                else:
                    r.data = [db.prior] if db.prior else []
                return r
        return Q()


def test_check_red_when_stalled_with_detail_fields():
    snap = json.dumps([{"ts": (NOW - timedelta(hours=24)).isoformat(), "count": 1000}])
    # counts: throughput, backlog, current-with-email-at-baseline
    db = FakeDB([3, 900_000, 1500, 1500], snap)
    out = check_email_recovery_health(db, force=True, now=NOW)
    assert out["status"] == "red" and out["transitioned_red"]
    assert out["throughput"] == 3 and out["backlog"] == 900_000 and out["recovered_24h"] == 500
    assert "clean_throughput_last_28h=3" in out["detail"]
    assert "uncleaned_backlog=900000" in out["detail"]
    assert "emails_recovered_24h=500" in out["detail"]
    row = [u for t, u in db.upserts if t == "job_health"][0]
    assert row["job_key"] == "email_recovery_health" and row["status"] == "red"


def test_check_flatline_red_and_first_run_baseline_pending():
    snap = json.dumps([{"ts": (NOW - timedelta(hours=24)).isoformat(), "count": 1000}])
    out = check_email_recovery_health(FakeDB([70_000, 5, 1000, 1000], snap), force=True, now=NOW)
    assert out["status"] == "red" and "recovery flatlined" in out["detail"]
    # no snapshot yet: baseline-pending, healthy, snapshot written (extra count call)
    db = FakeDB([70_000, 5, 1000], "[]")
    out = check_email_recovery_health(db, force=True, now=NOW)
    assert out["status"] == "healthy" and out["recovered_24h"] is None
    assert "baseline-pending" in out["detail"]
    assert any(t == "admin_settings" for t, _ in db.upserts)


def test_backlog_growth_streak_and_red():
    from api.routes.health_watchdog import backlog_growth_streak
    assert backlog_growth_streak([10, 20, 30]) == 2
    assert backlog_growth_streak([10, 20, 15]) == 0
    assert backlog_growth_streak([30]) == 0
    assert evaluate_email_recovery(70_000, 10, 500, True, 2) == (
        "red", ["backlog growing 2 consecutive daily checks"])
    assert evaluate_email_recovery(70_000, 10, 500, True, 1)[0] == "healthy"
    assert evaluate_email_recovery(70_000, 10, 500, False, 3)[0] == "healthy"
