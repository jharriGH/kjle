"""
KJLE — request-path concurrency isolation.

Root cause of the 2026-12 send-stall: write endpoints (POST /outreach/signals,
PATCH /leads/{id}, ...) are `async def` handlers that call the *synchronous*
supabase client. Each call blocks the worker's event loop for the whole
PostgREST round trip, so with 2 workers a batch writer loop starves /dnc/check
and /healthz (HTTP 000/499) even though CPU is ~5%.

Fix: sync DB work runs in threads, split into separate capacity pools so bulk
writers can never occupy the capacity that DNC checks need:

    WRITE_LIMITER  bulk writers (signals / lead PATCH / mailable). Small cap;
                   excess callers wait in the async layer (no thread held) and
                   get a retryable 503 after WRITE_QUEUE_TIMEOUT_S.
    DNC_LIMITER    /dnc/check reads. Reserved, never shared with writers.

Everything else keeps using anyio's default pool (40 threads/worker).
Per-worker in-flight PostgREST calls are bounded by these caps, which keeps
total DB connections well under the Supabase cap.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Callable

import anyio
from anyio import to_thread
from fastapi import HTTPException

logger = logging.getLogger(__name__)


def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


WRITE_CONCURRENCY = _int_env("KJLE_WRITE_CONCURRENCY", 4)
DNC_CONCURRENCY = _int_env("KJLE_DNC_CONCURRENCY", 16)
WRITE_QUEUE_TIMEOUT_S = float(os.environ.get("KJLE_WRITE_QUEUE_TIMEOUT_S", "25"))
DNC_TIMEOUT_S = float(os.environ.get("KJLE_DNC_TIMEOUT_S", "10"))

# CapacityLimiter must be created inside a running loop on some anyio
# versions, so build lazily per process.
_write_limiter: anyio.CapacityLimiter | None = None
_dnc_limiter: anyio.CapacityLimiter | None = None


def _limiters() -> tuple[anyio.CapacityLimiter, anyio.CapacityLimiter]:
    global _write_limiter, _dnc_limiter
    if _write_limiter is None:
        _write_limiter = anyio.CapacityLimiter(WRITE_CONCURRENCY)
        _dnc_limiter = anyio.CapacityLimiter(DNC_CONCURRENCY)
    return _write_limiter, _dnc_limiter  # type: ignore[return-value]


def _busy(msg: str, retry_after: int) -> HTTPException:
    return HTTPException(
        status_code=503,
        detail={"error": {"code": "busy", "message": msg, "retryable": True}},
        headers={"Retry-After": str(retry_after)},
    )


async def run_write(fn: Callable[..., Any], *args: Any) -> Any:
    """Run a sync write handler body in the bounded WRITE pool. Callers beyond
    capacity queue without holding a thread; after WRITE_QUEUE_TIMEOUT_S they
    get a retryable 503 (backpressure) instead of piling up."""
    write_limiter, _ = _limiters()
    try:
        with anyio.fail_after(WRITE_QUEUE_TIMEOUT_S):
            await write_limiter.acquire()
    except TimeoutError:
        raise _busy("write queue saturated, retry shortly", 5)
    try:
        return await to_thread.run_sync(fn, *args)
    finally:
        write_limiter.release()


async def run_dnc(fn: Callable[..., Any], *args: Any) -> Any:
    """Run a sync DNC-check body in the reserved DNC pool with a hard
    response deadline. Fails with retryable 503 (callers fail closed)."""
    _, dnc_limiter = _limiters()
    try:
        with anyio.fail_after(DNC_TIMEOUT_S):
            return await to_thread.run_sync(fn, *args, limiter=dnc_limiter)
    except TimeoutError:
        raise _busy("dnc check timed out, retry", 1)


async def aexec(builder: Any) -> Any:
    """Await a postgrest query builder's .execute() off the event loop, in the
    reserved DNC pool. Use inside async handlers that must stay non-blocking:
        res = await aexec(db.table("t").select("*").eq("k", v))"""
    _, dnc_limiter = _limiters()
    return await to_thread.run_sync(builder.execute, limiter=dnc_limiter)
