import test from "node:test";
import assert from "node:assert/strict";
import { classify, originAllowed } from "../src/routes.js";
import worker from "../src/index.js";

test("classify reads", () => {
  for (const p of ["/leads", "/leads/abc-123", "/leads/search/q", "/contacts", "/contacts/category-breakdown", "/export/csv", "/pain/top", "/segments/hot", "/segments/xyz/leads", "/pipeline/status"])
    assert.equal(classify("GET", p), "read", p);
});
test("classify ops (lf_ops allowlist)", () => {
  for (const [m, p] of [["GET", "/leads/stats"], ["GET", "/auth/keys"], ["POST", "/auth/keys"], ["GET", "/admin/settings"], ["POST", "/scheduler/run/x"],
    ["POST", "/leads/1/dnc"], ["POST", "/leads/1/reclassify"], ["GET", "/budget/summary"], ["POST", "/push/demoenginez/batch"], ["GET", "/segments/saved"], ["POST", "/export/reachinbox"],
    ["DELETE", "/auth/keys/9"], ["PUT", "/ava-router/routes/1"], ["GET", "/csv/imports"], ["POST", "/scrape/start"]])
    assert.equal(classify(m, p), "ops", `${m} ${p}`);
});
test("classify blocked", () => {
  for (const [m, p] of [["DELETE", "/leads/1"], ["POST", "/leads"], ["POST", "/dnc/add"], ["GET", "/costs/anomalies"], ["POST", "/csv/upload"], ["DELETE", "/admin/settings"], ["POST", "/segments/preview"], ["GET", "/dnc/stats"]])
    assert.equal(classify(m, p), "blocked", `${m} ${p}`);
});
test("classify writes", () => {
  assert.equal(classify("POST", "/dnc"), "blocked");
  assert.equal(classify("PATCH", "/leads/42"), "write");
});
test("origins", () => {
  assert.ok(originAllowed("https://kjleadzempire.com", "https://kjleadzempire.com"));
  assert.ok(!originAllowed("https://evil.com", "https://kjleadzempire.com"));
});

const env = { UPSTREAM: "https://up.test", ALLOWED_ORIGINS: "https://kjleadzempire.com", LEAD_FINDER_READ_KEY: "READ", LEAD_FINDER_WRITE_KEY: "WRITE", LEAD_FINDER_OPS_KEY: "OPS", DEV_ALLOW_NO_ACCESS: "true" };
test("strips browser key/auth and injects read key", async () => {
  let seen;
  globalThis.fetch = async (u, init) => { seen = { u, h: init.headers }; return new Response("{}", { status: 200, headers: { "access-control-allow-origin": "*" } }); };
  const r = await worker.fetch(new Request("https://p.test/kjle/v1/leads?limit=1", { headers: { origin: "https://kjleadzempire.com", "x-api-key": "BROWSERMASTER", authorization: "Bearer X", cookie: "a=b" } }), env);
  assert.equal(r.status, 200);
  assert.equal(seen.u, "https://up.test/kjle/v1/leads?limit=1");
  assert.equal(seen.h.get("x-api-key"), "READ");
  assert.equal(seen.h.get("authorization"), null);
  assert.equal(seen.h.get("cookie"), null);
  assert.equal(r.headers.get("access-control-allow-origin"), "https://kjleadzempire.com");
});
test("write uses write key; blocked 403; bad origin 403", async () => {
  let seen;
  globalThis.fetch = async (u, init) => { seen = init.headers; return new Response("{}"); };
  await worker.fetch(new Request("https://p.test/kjle/v1/leads/42", { method: "PATCH", body: "{}", headers: { "content-type": "application/json" } }), env);
  assert.equal(seen.get("x-api-key"), "WRITE");
  const b = await worker.fetch(new Request("https://p.test/kjle/v1/costs/anomalies"), env);
  assert.equal(b.status, 403);
  const o = await worker.fetch(new Request("https://p.test/kjle/v1/leads", { headers: { origin: "https://evil.com" } }), env);
  assert.equal(o.status, 403);
});
test("fail closed without Access", async () => {
  const r = await worker.fetch(new Request("https://p.test/kjle/v1/leads"), { ...env, DEV_ALLOW_NO_ACCESS: "false" });
  assert.equal(r.status, 403);
});
test("ops route injects ops key, strips browser key; read stays read key", async () => {
  let seen;
  globalThis.fetch = async (u, init) => { seen = init.headers; return new Response("{}"); };
  await worker.fetch(new Request("https://p.test/kjle/v1/admin/settings", { headers: { "x-api-key": "BROWSER" } }), env);
  assert.equal(seen.get("x-api-key"), "OPS");
  await worker.fetch(new Request("https://p.test/kjle/v1/leads?page_size=1", { headers: { "x-api-key": "BROWSER" } }), env);
  assert.equal(seen.get("x-api-key"), "READ");
});
test("ops route fail-closed without Access JWT", async () => {
  let called = false;
  globalThis.fetch = async () => { called = true; return new Response("{}"); };
  const r = await worker.fetch(new Request("https://p.test/kjle/v1/auth/keys"), { ...env, DEV_ALLOW_NO_ACCESS: "false", ACCESS_AUD: "a", ACCESS_TEAM_DOMAIN: "t.cloudflareaccess.com" });
  assert.equal(r.status, 403);
  assert.equal(called, false);
});

const prod = { ...env, DEV_ALLOW_NO_ACCESS: "false", ACCESS_TEAM_DOMAIN: "t.example", ACCESS_AUD: "aud" };
test("OPTIONS preflight: allowed origin gets exact-origin CORS without JWT; evil gets none", async () => {
  const ok = await worker.fetch(new Request("https://p.test/kjle/v1/leads", { method: "OPTIONS", headers: { origin: "https://kjleadzempire.com", "access-control-request-method": "PATCH" } }), prod);
  assert.equal(ok.status, 204);
  assert.equal(ok.headers.get("access-control-allow-origin"), "https://kjleadzempire.com");
  assert.equal(ok.headers.get("access-control-allow-credentials"), "true");
  assert.match(ok.headers.get("access-control-allow-methods"), /PATCH/);
  assert.equal(ok.headers.get("access-control-allow-headers"), "Content-Type");
  assert.equal(ok.headers.get("vary"), "Origin");
  const bad = await worker.fetch(new Request("https://p.test/kjle/v1/leads", { method: "OPTIONS", headers: { origin: "https://evil.example" } }), prod);
  assert.equal(bad.headers.get("access-control-allow-origin"), null);
  assert.equal(bad.headers.get("access-control-allow-credentials"), null);
});
test("non-OPTIONS and /auth/* fail closed without JWT", async () => {
  for (const path of ["/kjle/v1/leads", "/auth/status", "/auth/return?to=https%3A%2F%2Fkjleadzempire.com%2F"]) {
    const r = await worker.fetch(new Request("https://p.test" + path), prod);
    assert.equal(r.status, 403, path);
  }
});
test("/auth/status 200 ok with CORS when authed", async () => {
  const r = await worker.fetch(new Request("https://p.test/auth/status", { headers: { origin: "https://kjleadzempire.com" } }), env);
  assert.equal(r.status, 200);
  assert.deepEqual(await r.json(), { ok: true });
  assert.equal(r.headers.get("access-control-allow-origin"), "https://kjleadzempire.com");
});
test("/auth/return redirects only to allow-listed origins", async () => {
  const go = async (to) => (await worker.fetch(new Request("https://p.test/auth/return" + (to === undefined ? "" : "?to=" + encodeURIComponent(to))), env)).headers.get("location");
  assert.equal(await go("https://kjleadzempire.com/leads?x=1#h"), "https://kjleadzempire.com/leads?x=1#h");
  assert.equal(await go("https://kjleadzempire.com"), "https://kjleadzempire.com/");
  for (const evil of ["https://evil.example/", "https://kjleadzempire.com.evil.example/", "https://kjleadzempire.com@evil.example/", "//evil.example", "javascript:alert(1)", "http://kjleadzempire.com/", "https://user:pw@kjleadzempire.com/", "not a url"])
    assert.equal(await go(evil), "https://kjleadzempire.com/", evil);
  assert.equal(await go(undefined), "https://kjleadzempire.com/");
  const st = (await worker.fetch(new Request("https://p.test/auth/return?to=https%3A%2F%2Fkjleadzempire.com%2F"), env)).status;
  assert.equal(st, 302);
});
