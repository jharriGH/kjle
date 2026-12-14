// Route classification for kjle-hub-proxy. Pure functions (unit-tested).
// Paths are relative to /kjle/v1. Anything not matched is BLOCKED (403) - default deny.

const LEAD_RESERVED = "stats|eligible-for-campaign|provider-breakdown|mailable|bulk|enrichment|mark-contacted|bizreply-feedback|search";

const READ_GET = [
  /^\/leads$/,
  /^\/leads\/search\/q$/,
  new RegExp(`^\\/leads\\/(?!(?:${LEAD_RESERVED})$)[^/]+$`),
  /^\/contacts(?:\/category-breakdown|\/seniority-breakdown)?$/,
  /^\/export\/(?:csv|history)$/,
  /^\/pain\/(?:top|hot-leads|distribution|by-niche|benchmarks)$/,
  /^\/segments\/(?:summary|by-niche|hot|warm|cold)$/,
  /^\/segments\/[^/]+\/leads$/,
  /^\/pipeline\/status$/,
];

// Writes accepted by a scoped (non-admin, non-master) key on kjle-api today (verified live 2026-12-14).
// NOTE: /dnc/* writes are master-only at kjle-api (_dnc_auth) so the dnc:write scope cannot be used yet.
const WRITE_SCOPED = [
  ["PATCH", /^\/leads\/(?!(?:stats)$)[^/]+$/], // write
];

// Lead Finder admin/ops routes (kjle-api treats an lf_ops key as master ONLY for exactly these).
// MUST mirror api/lib/key_gate.py _LF_OPS_RULES. The ops key is injected only after Access JWT validation.
const OPS = [
  ["GET|POST", /^\/auth\/keys$/],
  ["DELETE", /^\/auth\/keys\/[^/]+$/],
  ["POST", /^\/auth\/keys\/[^/]+\/rotate$/],
  ["GET|POST", /^\/admin\/settings$/],
  ["GET", /^\/scheduler\/[^/]+$/],
  ["POST", /^\/scheduler\/run\/[^/]+$/],
  ["GET|POST", /^\/budget\/(?:summary|guardrails)$/],
  ["DELETE", /^\/budget\/guardrails\/[^/]+$/],
  ["GET|POST", /^\/push\/.+$/],
  ["GET", /^\/integrations$/],
  ["POST", /^\/integrations\/[^/]+\/test$/],
  ["POST", /^\/export\/reachinbox$/],
  ["POST", /^\/leads\/[^/]+\/(?:dnc|reclassify)$/],
  ["GET", /^\/leads\/stats$/],
  ["GET|POST", /^\/segments\/saved$/],
  ["GET|POST", /^\/scrape\/(?:start|jobs)$/],
  ["GET", /^\/scrape\/jobs\/[^/]+$/],
  ["GET|POST", /^\/ingest\/localscraper\/.+$/],
  ["GET|POST", /^\/enrichment\/.+$/],
  ["GET|POST|PUT|DELETE", /^\/ava-router\/.+$/],
  ["GET", /^\/csv\/imports$/],
].map(([m, r]) => [new Set(m.split("|")), r]);

export function classify(method, path) {
  const m = method.toUpperCase();
  if ((m === "GET" || m === "HEAD") && READ_GET.some((r) => r.test(path))) return "read";
  if (WRITE_SCOPED.some(([mm, r]) => mm === m && r.test(path))) return "write";
  if (OPS.some(([ms, r]) => ms.has(m) && r.test(path))) return "ops";
  return "blocked";
}

export function relPath(pathname) {
  const p = pathname.replace(/\/+$/, "");
  return p.startsWith("/kjle/v1") ? p.slice("/kjle/v1".length) || "/" : null;
}

export function originAllowed(origin, allowedCsv) {
  if (!origin) return false;
  return (allowedCsv || "").split(",").map((s) => s.trim()).filter(Boolean).includes(origin);
}

// Master-only/admin routes the Lead Finder calls today (documented; all return 403 here).
export const BLOCKED_KNOWN = [
  "/auth/keys*", "/admin/settings*", "/scheduler/run/*", "/scheduler/status", "/budget/*", "/push/*",
  "/export/reachinbox", "/leads/{id}/dnc", "/leads/{id}/reclassify", "/leads/stats", "/segments/saved",
  "/scrape/start", "/scrape/jobs", "/ingest/localscraper/job/*/cancel", "/integrations*", "/csv/imports",
  "/enrichment/*", "/ava-router/*",
];
