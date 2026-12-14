"""
KJLE - M3 key gate: usage tracking, read-key gate, scope enforcement.
(card 5100). Everything is flag-gated and defaults to LOG-ONLY.

Env flags (read on every request, so a Render env change needs no redeploy):
  KJLE_REQUIRE_READ_KEY   off | log | enforce   (default log)
      PII read routes. log = allow, record anonymous / under-scoped hits.
      enforce = 401 unless a valid ACTIVE key holding read | contacts:read | read_only
      (or the master key) is presented.
  KJLE_ENFORCE_SCOPES     off | log | enforce   (default log)
      Write routes. log = allow, record would-deny events. enforce = 403 when a
      valid key lacks every accepted scope (master always passes).
  KJLE_KEY_TRACKING       on | off              (default on)
      Usage tracking (api_keys.last_used_at/request_count + api_key_access_log).

Tracking is fire-and-forget: the request path only does a dict lookup + queue put.
A daemon thread batches DB writes every few seconds. A tracking failure can never
fail or slow a request. Raw keys are never stored or logged (prefix only).

Token sources: `x-api-key: <key>` or `Authorization: Bearer <key>`.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import re
import os
import queue
import threading
import time
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

logger = logging.getLogger(__name__)

READ_SCOPES = frozenset({"read", "contacts:read", "read_only"})
ADMIN_SCOPES = frozenset({"admin", "*"})

_CACHE_TTL = 60.0
_NEG_TTL = 30.0
_cache: dict[str, tuple[float, Optional[dict]]] = {}

_MASTER_TOKENS_LOCK = threading.Lock()


def _mode(name: str, default: str = "log") -> str:
    v = (os.environ.get(name) or default).strip().lower()
    return v if v in ("off", "log", "enforce") else default


def _master_tokens() -> set[str]:
    out = set()
    for n in ("API_SECRET_KEY", "OUTREACH_API_KEY", "API_SECRET_KEY_NEXT"):
        v = os.environ.get(n)
        if v:
            out.add(v)
    # Same fallback the route modules use when API_SECRET_KEY is unset.
    if not os.environ.get("API_SECRET_KEY"):
        out.add("kjle-prod-2026-secret")
    return out


def _next_key() -> str:
    """Dual-key window: API_SECRET_KEY_NEXT (inert when unset/empty)."""
    return (os.environ.get("API_SECRET_KEY_NEXT") or "").strip()


def _is_next(token: Optional[str]) -> bool:
    n = _next_key()
    return bool(n and token and hmac.compare_digest(token.encode(), n.encode()))


def _current_master() -> str:
    return os.environ.get("API_SECRET_KEY") or "kjle-prod-2026-secret"


def _current_bearer_master() -> str:
    return os.environ.get("OUTREACH_API_KEY") or _current_master()


def _alias_next_headers(scope) -> Optional[str]:
    """If the request carries API_SECRET_KEY_NEXT (x-api-key or Bearer), rewrite the
    header IN PLACE to the current master value so EVERY existing master-auth path
    (route modules compare against API_SECRET_KEY) accepts the new key too.
    Returns the original NEXT token if rewritten, else None. No-op when NEXT unset."""
    if not _next_key():
        return None
    out, hit = [], None
    for k, v in scope.get("headers") or []:
        if k == b"x-api-key":
            tok = v.decode("latin-1").strip()
            if _is_next(tok):
                hit = tok
                v = _current_master().encode("latin-1")
        elif k == b"authorization":
            raw = v.decode("latin-1")
            if raw.lower().startswith("bearer "):
                tok = raw[7:].strip()
                if _is_next(tok):
                    hit = tok
                    v = ("Bearer " + _current_bearer_master()).encode("latin-1")
        out.append((k, v))
    if hit:
        scope["headers"] = out
    return hit


# Endpoints that were public and spend money / mutate config / expose ops data.
# (method regex or None, path regex). Gate = master or admin scope.
_LOCK_PREFIX = "/kjle/v1"
_LOCK_RULES = [
    (None, r"/admin/settings(/.*)?"),
    (None, r"/ava-router(/.*)?"),
    (None, r"/costs(/.*)?"),
    (None, r"/integrations(/.*)?"),
    ("POST|PUT|PATCH|DELETE", r"/enrichment/.*"),
    (None, r"/scheduler/run/.*"),
    (None, r"/webhooks/(register|list|fire/.*|test/.*|[^/]+)"),
    (None, r"/push/.*"),
    (None, r"/csv/.*"),
    (None, r"/commander/chat"),
    (None, r"/website-audit/batch(-free)?"),
    (None, r"/export/log"),
    (None, r"/campaigns/performance(/.*)?"),
]
# Intentionally NOT locked: external Truelist callback.
_LOCK_EXEMPT = {f"{_LOCK_PREFIX}/webhooks/truelist/batch-complete"}
_LOCK_RE = [(re.compile(m) if m else None, re.compile("^" + re.escape(_LOCK_PREFIX) + p + "$")) for m, p in _LOCK_RULES]


def is_locked(method: str, path: str) -> bool:
    path = path.rstrip("/") or "/"
    if path in _LOCK_EXEMPT:
        return False
    for m, pr in _LOCK_RE:
        if pr.match(path) and (m is None or m.fullmatch(method.upper())):
            return True
    return False


# ── lf_ops: Access-fronted Lead Finder admin key ─────────────────────────────
# A key with scope "lf_ops" is treated as master ONLY for this explicit
# (method, path) allowlist (the Lead Finder admin/ops routes, derived from the
# kjle-empire-hub source). Everything else with an lf_ops key -> 403.
LF_OPS_SCOPE = "lf_ops"
_LF = _LOCK_PREFIX
_LF_OPS_RULES = [
    ("GET|POST", r"/auth/keys"),
    ("DELETE", r"/auth/keys/[^/]+"),
    ("POST", r"/auth/keys/[^/]+/rotate"),
    ("GET|POST", r"/admin/settings"),
    ("GET", r"/scheduler/[^/]+"),
    ("POST", r"/scheduler/run/[^/]+"),
    ("GET|POST", r"/budget/(summary|guardrails)"),
    ("DELETE", r"/budget/guardrails/[^/]+"),
    ("GET|POST", r"/push/.+"),
    ("GET", r"/integrations"),
    ("POST", r"/integrations/[^/]+/test"),
    ("POST", r"/export/reachinbox"),
    ("POST", r"/leads/[^/]+/(dnc|reclassify)"),
    ("GET", r"/leads/stats"),
    ("GET|POST", r"/segments/saved"),
    ("GET|POST", r"/scrape/(start|jobs)"),
    ("GET", r"/scrape/jobs/[^/]+"),
    ("GET|POST", r"/ingest/localscraper/.+"),
    ("GET|POST", r"/enrichment/.+"),
    ("GET|POST|PUT|DELETE", r"/ava-router/.+"),
    ("GET", r"/csv/imports"),
]
_LF_OPS_RE = [(re.compile(m), re.compile("^" + re.escape(_LF) + p + "$")) for m, p in _LF_OPS_RULES]


def lf_ops_allowed(method: str, path: str) -> bool:
    path = path.rstrip("/") or "/"
    return any(m.fullmatch(method.upper()) and pr.match(path) for m, pr in _LF_OPS_RE)


def _has_lf_ops(info: Optional[dict]) -> bool:
    return bool(info and not info.get("master") and LF_OPS_SCOPE in (info.get("scope") or set()))


def _alias_to_master_headers(scope) -> None:
    """Rewrite x-api-key / Bearer to the current master so route-level master auth passes."""
    out = []
    for k, v in scope.get("headers") or []:
        if k == b"x-api-key":
            v = _current_master().encode("latin-1")
        elif k == b"authorization" and v.decode("latin-1").lower().startswith("bearer "):
            v = ("Bearer " + _current_bearer_master()).encode("latin-1")
        out.append((k, v))
    scope["headers"] = out


def extract_token(request: Request) -> Optional[str]:
    t = request.headers.get("x-api-key")
    if t:
        return t.strip()
    a = request.headers.get("authorization") or ""
    if a.lower().startswith("bearer "):
        return a[7:].strip() or None
    return None


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def resolve_key(token: Optional[str]) -> Optional[dict]:
    """token -> {id,prefix,label,scope(set),master} or None if unknown/inactive.
    Cached ~60s (revocations take up to 60s to bite in enforce mode)."""
    if not token:
        return None
    if token in _master_tokens():
        return {"id": None, "prefix": "master", "label": "master", "scope": {"*"}, "master": True}
    h = _hash(token)
    now = time.monotonic()
    hit = _cache.get(h)
    if hit and hit[0] > now:
        return hit[1]
    info: Optional[dict] = None
    try:
        from ..database import get_db
        rows = (
            get_db().table("api_keys").select("id,label,key_prefix,scope,is_active")
            .eq("key_hash", h).limit(1).execute().data or []
        )
        if rows and rows[0].get("is_active"):
            r = rows[0]
            info = {
                "id": r["id"], "prefix": r.get("key_prefix") or "", "label": r.get("label") or "",
                "scope": set(r.get("scope") or []), "master": False,
            }
    except Exception as exc:  # DB hiccup: do not cache, treat as unresolved
        logger.warning("key_gate resolve failed: %s", exc)
        return None
    if len(_cache) > 2000:
        _cache.clear()
    _cache[h] = (now + (_CACHE_TTL if info else _NEG_TTL), info)
    return info


def _scope_ok(info: dict, accepted: frozenset | set) -> bool:
    if info.get("master"):
        return True
    s = info["scope"]
    return bool(s & set(accepted)) or bool(s & ADMIN_SCOPES)


# ── Recorder (fire-and-forget) ───────────────────────────────────────────────
_q: "queue.Queue[dict]" = queue.Queue(maxsize=5000)
_thread_started = False
_thread_lock = threading.Lock()


def _ip_prefix(request: Request) -> str:
    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "") or "")
    ip = ip.split(",")[0].strip()
    if ":" in ip:
        return ":".join(ip.split(":")[:3]) + "::/48"
    parts = ip.split(".")
    return ".".join(parts[:3]) + ".0/24" if len(parts) == 4 else ip[:20]


def record(request: Request, kind: str, info: Optional[dict], route: str,
           status: Optional[int] = None, required: Optional[str] = None,
           detail: Optional[str] = None) -> None:
    """Enqueue an access-log event. Never raises, never blocks."""
    if os.environ.get("KJLE_KEY_TRACKING", "on").lower() == "off":
        return
    try:
        _ensure_thread()
        _q.put_nowait({
            "kind": kind,
            "key_id": (info or {}).get("id"),
            "key_prefix": (info or {}).get("prefix"),
            "consumer": (info or {}).get("label"),
            "method": request.method,
            "route": route[:200],
            "origin": (request.headers.get("origin") or request.headers.get("referer") or "")[:200] or None,
            "user_agent": (request.headers.get("user-agent") or "")[:200] or None,
            "ip_prefix": _ip_prefix(request),
            "status_code": status,
            "required": required,
            "detail": detail,
            "ts": datetime.now(timezone.utc).isoformat(),
        })
    except Exception:
        pass


def _ensure_thread() -> None:
    global _thread_started
    if _thread_started:
        return
    with _thread_lock:
        if _thread_started:
            return
        threading.Thread(target=_flush_loop, name="key-gate-flush", daemon=True).start()
        _thread_started = True


def _flush_loop() -> None:
    while True:
        time.sleep(5.0)
        batch: list[dict] = []
        try:
            while len(batch) < 500:
                batch.append(_q.get_nowait())
        except queue.Empty:
            pass
        if not batch:
            continue
        try:
            from ..database import get_db
            db = get_db()
            db.table("api_key_access_log").insert(batch).execute()
            # usage counters for real (non-master) keys that authenticated
            use: dict[str, dict] = {}
            for e in batch:
                if e["kind"] == "use" and e["key_id"]:
                    u = use.setdefault(e["key_id"], {"n": 0, "ts": e["ts"]})
                    u["n"] += 1
                    u["ts"] = max(u["ts"], e["ts"])
            for kid, u in use.items():
                cur = db.table("api_keys").select("request_count").eq("id", kid).limit(1).execute().data or []
                base = (cur[0].get("request_count") or 0) if cur else 0
                db.table("api_keys").update(
                    {"last_used_at": u["ts"], "request_count": base + u["n"]}
                ).eq("id", kid).execute()
        except Exception as exc:
            logger.warning("key_gate flush failed (%d events dropped): %s", len(batch), exc)


# ── ASGI middleware: usage tracking for every key-auth path ──────────────────
class KeyUsageMiddleware:
    """Pure ASGI. On any /kjle/v1 request carrying a key, resolve it (cached; DB
    lookup off the event loop on a miss) and enqueue a 'use' event after the
    response starts. Does not alter the request or response."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope.get("path", "").startswith("/kjle/v1"):
            return await self.app(scope, receive, send)
        # Dual-key window: alias NEXT -> current master before any route auth runs.
        next_tok = _alias_next_headers(scope)
        tracking = os.environ.get("KJLE_KEY_TRACKING", "on").lower() != "off"
        status_holder = {"s": None}
        NEXT_INFO = {"id": None, "prefix": "master_next", "label": "master", "scope": {"*"}, "master": True}

        # lf_ops: explicit method+path allowlist -> master; anything else -> 403.
        lf_info = None
        if not next_tok:
            try:
                _req = Request(scope)
                _tok = extract_token(_req)
                _info = await run_in_threadpool(resolve_key, _tok) if _tok else None
                if _has_lf_ops(_info):
                    _route = scope.get("path", "")
                    if lf_ops_allowed(scope.get("method", "GET"), _route):
                        lf_info = dict(_info, prefix="lf_ops")
                        _alias_to_master_headers(scope)
                    else:
                        record(_req, "denied", dict(_info, prefix="lf_ops"), _route, status=403,
                               required="lf_ops allowlist", detail="lf_ops route not allowlisted")
                        resp = JSONResponse({"detail": "lf_ops key not permitted on this route"}, status_code=403)
                        return await resp(scope, receive, send)
            except Exception:
                pass

        # Lock still-public admin/spend routes (flag KJLE_REQUIRE_READ_KEY; log by default).
        lock_mode = _mode("KJLE_REQUIRE_READ_KEY")
        if lock_mode != "off" and is_locked(scope.get("method", "GET"), scope.get("path", "")):
            try:
                req = Request(scope)
                token = next_tok or extract_token(req)
                info = None
                if token:
                    info = NEXT_INFO if next_tok else await run_in_threadpool(resolve_key, token)
                ok = bool(info and (info.get("master") or (info["scope"] & ADMIN_SCOPES)))
                if not ok:
                    r = scope.get("path", "")
                    kind = "locked_anonymous" if not token else ("locked_bad_key" if not info else "locked_would_deny")
                    if lock_mode == "enforce":
                        code = 401 if not info else 403
                        record(req, "denied", info, r, status=code, required="admin|master", detail=kind)
                        resp = JSONResponse({"detail": "Master/admin API key required"}, status_code=code)
                        return await resp(scope, receive, send)
                    record(req, kind, info, r, required="admin|master", detail="lock log-mode")
            except Exception:
                pass

        if not tracking:
            return await self.app(scope, receive, send)

        async def _send(message):
            if message["type"] == "http.response.start":
                status_holder["s"] = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, _send)
        finally:
            try:
                req = Request(scope)
                token = next_tok or extract_token(req)
                if token:
                    if lf_info:
                        info = lf_info
                    elif next_tok:
                        info = NEXT_INFO
                    else:
                        hit = _cache.get(_hash(token))
                        if token in _master_tokens() or (hit and hit[0] > time.monotonic()):
                            info = resolve_key(token)
                        else:
                            info = await run_in_threadpool(resolve_key, token)
                    r = scope.get("route")
                    route = getattr(r, "path", None) or scope.get("path", "")
                    if info:
                        record(req, "use", info, route, status=status_holder["s"])
                    else:
                        record(req, "bad_key", None, route, status=status_holder["s"])
            except Exception:
                pass


# ── Dependencies ─────────────────────────────────────────────────────────────
def require_read_key(request: Request) -> None:
    """PII read gate. See module docstring (KJLE_REQUIRE_READ_KEY)."""
    mode = _mode("KJLE_REQUIRE_READ_KEY")
    if mode == "off":
        return
    token = extract_token(request)
    info = resolve_key(token) if token else None
    if info and _scope_ok(info, READ_SCOPES):
        return
    route = getattr(request.scope.get("route"), "path", None) or request.url.path
    if not token:
        kind, why = "anonymous", "no key presented"
    elif not info:
        kind, why = "bad_key", "unknown/revoked key"
    else:
        kind, why = "would_deny", "key lacks read|contacts:read|read_only"
    if mode == "enforce":
        record(request, "denied", info, route, status=401, required="read", detail=why)
        raise HTTPException(status_code=401, detail="Valid API key with read scope required")
    record(request, kind, info, route, required="read", detail=why)


def require_scope(*accepted: str, own_auth: bool = True):
    """Write-route scope gate (KJLE_ENFORCE_SCOPES). Key passes if it holds ANY of
    `accepted` (or admin/master). Missing/invalid key: when own_auth=True the
    route's own auth deals with it (we stay silent); when False (route has no
    other auth) it counts as a deny."""
    acc = frozenset(accepted)
    label = "|".join(sorted(acc))

    def _dep(request: Request) -> None:
        mode = _mode("KJLE_ENFORCE_SCOPES")
        if mode == "off":
            return
        token = extract_token(request)
        info = resolve_key(token) if token else None
        if info and _scope_ok(info, acc):
            return
        if own_auth and not info:
            return
        route = getattr(request.scope.get("route"), "path", None) or request.url.path
        why = "no key" if not token else ("unknown/revoked key" if not info else "scope missing")
        if mode == "enforce":
            record(request, "denied", info, route, status=403 if info else 401, required=label, detail=why)
            raise HTTPException(status_code=403 if info else 401, detail=f"API key scope required: one of {label}")
        record(request, "would_deny", info, route, required=label, detail=why)

    return _dep


def require_read_key_for_paths(*paths: str):
    """Router-level wrapper: apply require_read_key only to the given full paths
    (used where a route file cannot be edited directly)."""
    ps = frozenset(paths)

    def _dep(request: Request) -> None:
        # Match on the full URL path (route.path may or may not carry the router prefix).
        if request.url.path.rstrip("/") in ps:
            require_read_key(request)

    return _dep
