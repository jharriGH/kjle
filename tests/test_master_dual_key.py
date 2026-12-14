import os
os.environ.setdefault("API_SECRET_KEY", "test-secret")
from api.lib import key_gate as kg


def _scope(h):
    return {"type": "http", "headers": [(k.encode(), v.encode()) for k, v in h.items()]}


def test_alias_noop_when_unset(monkeypatch):
    monkeypatch.delenv("API_SECRET_KEY_NEXT", raising=False)
    assert kg._alias_next_headers(_scope({"x-api-key": "anything"})) is None


def test_alias_rewrites_next_to_master(monkeypatch):
    monkeypatch.setenv("API_SECRET_KEY", "old-master")
    monkeypatch.setenv("API_SECRET_KEY_NEXT", "new-master")
    s = _scope({"x-api-key": "new-master"})
    assert kg._alias_next_headers(s) == "new-master"
    assert dict(s["headers"])[b"x-api-key"] == b"old-master"
    s2 = _scope({"x-api-key": "bogus"})
    assert kg._alias_next_headers(s2) is None
    assert dict(s2["headers"])[b"x-api-key"] == b"bogus"


def test_lock_rules():
    P = "/kjle/v1"
    assert kg.is_locked("GET", P + "/admin/settings")
    assert kg.is_locked("POST", P + "/enrichment/stage1/batch")
    assert not kg.is_locked("GET", P + "/enrichment/status")
    assert kg.is_locked("POST", P + "/scheduler/run/x")
    assert not kg.is_locked("GET", P + "/scheduler/status")
    assert not kg.is_locked("POST", P + "/webhooks/truelist/batch-complete")
    assert not kg.is_locked("GET", P + "/leads")
    assert not kg.is_locked("POST", P + "/dnc/check")
