import os
os.environ.setdefault("API_SECRET_KEY", "test-secret")
os.environ["KJLE_KEY_TRACKING"] = "off"
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient
from api.lib import key_gate as kg

P = "/kjle/v1"


def test_allowlist_allows():
    for m, p in [("GET", "/auth/keys"), ("POST", "/auth/keys"), ("DELETE", "/auth/keys/abc"),
                 ("POST", "/auth/keys/abc/rotate"), ("GET", "/admin/settings"), ("POST", "/admin/settings"),
                 ("GET", "/scheduler/status"), ("POST", "/scheduler/run/classify_segments"),
                 ("GET", "/budget/summary"), ("POST", "/budget/guardrails"), ("DELETE", "/budget/guardrails/3"),
                 ("POST", "/push/demoenginez/batch"), ("GET", "/integrations"), ("POST", "/integrations/truelist/test"),
                 ("POST", "/export/reachinbox"), ("POST", "/leads/12/dnc"), ("POST", "/leads/12/reclassify"),
                 ("GET", "/leads/stats"), ("GET", "/segments/saved"), ("POST", "/segments/saved"),
                 ("POST", "/scrape/start"), ("GET", "/scrape/jobs"), ("POST", "/ingest/localscraper/job/9/cancel"),
                 ("GET", "/enrichment/email-clean/status"), ("POST", "/enrichment/email-clean"),
                 ("PUT", "/ava-router/routes/1"), ("GET", "/csv/imports")]:
        assert kg.lf_ops_allowed(m, P + p), (m, p)


def test_allowlist_denies():
    for m, p in [("GET", "/leads"), ("GET", "/leads/12"), ("DELETE", "/leads/12"), ("POST", "/leads/12"),
                 ("POST", "/dnc/add"), ("GET", "/dnc/check"), ("POST", "/csv/upload"), ("GET", "/costs/anomalies"),
                 ("DELETE", "/admin/settings"), ("PUT", "/auth/keys"), ("POST", "/leads/mark-contacted"),
                 ("GET", "/contacts/eligible-for-campaign"), ("GET", "/export/csv"), ("DELETE", "/segments/saved"),
                 ("GET", "/webhooks/list"), ("POST", "/commander/chat"), ("GET", "/auth/keys/x/rotate")]:
        assert not kg.lf_ops_allowed(m, P + p), (m, p)


def _client(monkeypatch):
    monkeypatch.setenv("API_SECRET_KEY", "the-master")
    monkeypatch.delenv("API_SECRET_KEY_NEXT", raising=False)
    monkeypatch.setenv("KJLE_REQUIRE_READ_KEY", "enforce")  # lock enforce: proves aliasing satisfies it
    real = {"id": "k1", "prefix": "kjle_abc", "label": "kjle-lead-finder-ops", "scope": {"lf_ops"}, "master": False}
    monkeypatch.setattr(kg, "resolve_key", lambda t: kg.resolve_key.__wrapped__(t) if False else (
        {"id": None, "prefix": "master", "label": "master", "scope": {"*"}, "master": True} if t == "the-master"
        else real if t == "lfops-token" else None))

    async def echo(request):
        return JSONResponse({"key": request.headers.get("x-api-key")})
    paths = ["/admin/settings", "/leads", "/auth/keys", "/dnc/add", "/costs/anomalies"]
    app = Starlette(routes=[Route(P + p, echo, methods=["GET", "POST"]) for p in paths])
    app.add_middleware(kg.KeyUsageMiddleware)
    return TestClient(app)


def test_middleware_allow_aliases_to_master(monkeypatch):
    c = _client(monkeypatch)
    r = c.get(P + "/admin/settings", headers={"x-api-key": "lfops-token"})
    assert r.status_code == 200 and r.json()["key"] == "the-master"


def test_middleware_denies_non_allowlisted(monkeypatch):
    c = _client(monkeypatch)
    for m, p in [("GET", "/leads"), ("POST", "/dnc/add"), ("GET", "/costs/anomalies")]:
        assert c.request(m, P + p, headers={"x-api-key": "lfops-token"}).status_code == 403, p


def test_other_keys_unaffected(monkeypatch):
    c = _client(monkeypatch)
    assert c.get(P + "/leads", headers={"x-api-key": "the-master"}).status_code == 200
    assert c.get(P + "/leads", headers={"x-api-key": "bogus"}).status_code == 200  # no lf_ops path, untouched
