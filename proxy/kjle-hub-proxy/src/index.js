// kjle-hub-proxy: Cloudflare Worker in front of kjle-api for the Lead Finder.
// - Requires a valid Cloudflare Access JWT (fail-closed) unless DEV_ALLOW_NO_ACCESS=true (local tests only).
// - lf_ops (admin) routes: ops key injected only after the Access JWT passed (gate above is fail-closed).
// - Strips ANY browser-supplied x-api-key / Authorization, injects the right scoped key server-side.
// - CORS only for exact allowed origins. Default-deny route table (see routes.js).
import { classify, relPath, originAllowed } from "./routes.js";

const b64u = (s) => Uint8Array.from(atob(s.replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0));
let jwksCache = { at: 0, keys: null };

async function verifyAccessJwt(token, env) {
  try {
    const [h, p, s] = token.split(".");
    const hdr = JSON.parse(new TextDecoder().decode(b64u(h)));
    const pay = JSON.parse(new TextDecoder().decode(b64u(p)));
    if (hdr.alg !== "RS256") return false;
    const aud = Array.isArray(pay.aud) ? pay.aud : [pay.aud];
    if (!aud.includes(env.ACCESS_AUD)) return false;
    if (pay.iss !== `https://${env.ACCESS_TEAM_DOMAIN}`) return false;
    if (pay.exp * 1000 < Date.now()) return false;
    if (!jwksCache.keys || Date.now() - jwksCache.at > 3600_000) {
      const r = await fetch(`https://${env.ACCESS_TEAM_DOMAIN}/cdn-cgi/access/certs`);
      jwksCache = { at: Date.now(), keys: (await r.json()).keys };
    }
    const jwk = jwksCache.keys.find((k) => k.kid === hdr.kid);
    if (!jwk) return false;
    const key = await crypto.subtle.importKey("jwk", jwk, { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" }, false, ["verify"]);
    return await crypto.subtle.verify("RSASSA-PKCS1-v1_5", key, b64u(s), new TextEncoder().encode(`${h}.${p}`));
  } catch {
    return false;
  }
}

function cors(req, env, extra = {}) {
  const o = req.headers.get("origin");
  const h = { Vary: "Origin", ...extra };
  if (originAllowed(o, env.ALLOWED_ORIGINS)) {
    h["Access-Control-Allow-Origin"] = o;
    h["Access-Control-Allow-Credentials"] = "true";
    h["Access-Control-Allow-Methods"] = "GET,POST,PATCH,PUT,DELETE,OPTIONS";
    h["Access-Control-Allow-Headers"] = "Content-Type";
    h["Access-Control-Max-Age"] = "600";
  }
  return h;
}

// Open-redirect guard: parse and compare the EXACT origin (a prefix check would pass https://kjleadzempire.com.evil.com).
export const DEFAULT_RETURN = "https://kjleadzempire.com/";
export function safeReturn(to, allowedCsv) {
  try {
    const u = new URL(to);
    if (u.username || u.password || !["https:", "http:"].includes(u.protocol)) return DEFAULT_RETURN;
    if (originAllowed(u.origin, allowedCsv) && /^https:/.test(u.origin)) return u.href;
  } catch {}
  return DEFAULT_RETURN;
}

const json = (req, env, status, body) =>
  new Response(JSON.stringify(body), { status, headers: cors(req, env, { "Content-Type": "application/json" }) });

export default {
  async fetch(req, env) {
    const url = new URL(req.url);
    if (req.method === "OPTIONS") {
      return originAllowed(req.headers.get("origin"), env.ALLOWED_ORIGINS)
        ? new Response(null, { status: 204, headers: cors(req, env) })
        : new Response(null, { status: 403 });
    }
    // Browser origin must be allowed (when an Origin header is present).
    const origin = req.headers.get("origin");
    if (origin && !originAllowed(origin, env.ALLOWED_ORIGINS)) return new Response("forbidden origin", { status: 403 });

    // Access gate (fail closed).
    if (env.DEV_ALLOW_NO_ACCESS !== "true") {
      const tok = req.headers.get("cf-access-jwt-assertion");
      if (!env.ACCESS_TEAM_DOMAIN || !env.ACCESS_AUD || !tok || !(await verifyAccessJwt(tok, env))) {
        return json(req, env, 403, { detail: "Cloudflare Access login required" });
      }
    }

    // Login helpers (JWT already validated above, so only a logged-in owner reaches these).
    if (req.method === "GET" && url.pathname === "/auth/status") return json(req, env, 200, { ok: true });
    if (req.method === "GET" && url.pathname === "/auth/return") {
      return new Response(null, { status: 302, headers: { Location: safeReturn(url.searchParams.get("to"), env.ALLOWED_ORIGINS), "Cache-Control": "no-store" } });
    }

    const rel = relPath(url.pathname);
    if (rel === null) return json(req, env, 404, { detail: "not found" });
    const cls = classify(req.method, rel);
    if (cls === "blocked") {
      return json(req, env, 403, { detail: "route not available through the Lead Finder proxy", route: rel });
    }
    const key = cls === "read" ? env.LEAD_FINDER_READ_KEY : cls === "write" ? env.LEAD_FINDER_WRITE_KEY : env.LEAD_FINDER_OPS_KEY;
    if (!key) return json(req, env, 503, { detail: "proxy key not configured" });

    // Rebuild headers from scratch: nothing from the browser (cookies, auth, api keys) is forwarded.
    const up = new Headers();
    up.set("x-api-key", key);
    const ct = req.headers.get("content-type");
    if (ct) up.set("content-type", ct);
    up.set("accept", req.headers.get("accept") || "application/json");
    const target = `${env.UPSTREAM}/kjle/v1${rel}${url.search}`;
    const res = await fetch(target, {
      method: req.method,
      headers: up,
      body: ["GET", "HEAD"].includes(req.method) ? undefined : req.body,
    });
    const out = new Headers(res.headers);
    for (const k of [...out.keys()]) if (k.toLowerCase().startsWith("access-control-")) out.delete(k);
    for (const [k, v] of Object.entries(cors(req, env))) out.set(k, v);
    return new Response(res.body, { status: res.status, headers: out });
  },
};
