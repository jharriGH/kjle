"""
KJLE - self-healing PostgREST transport.

Supabase/PostgREST (HTTP/2, pooled) periodically drops idle connections. The
next request on the dead pooled connection raises httpx.RemoteProtocolError
("Server disconnected without sending a response"). httpcore evicts the dead
connection on that error, so ONE retry opens a fresh connection and succeeds.

harden_client() wraps the postgrest session's request() with exactly one
retry on transport-level disconnects. Covers every table()/rpc() call made
through the client (request handlers, scheduler jobs, batch client).
Only transport errors are retried - never HTTP/API errors - and nothing but
the exception class name is logged (no URLs, headers or keys).
"""
from __future__ import annotations

import logging
import random
import time

import httpx

log = logging.getLogger("kjle")

_RETRYABLE = (
    httpx.RemoteProtocolError,
    httpx.ReadError,
    httpx.WriteError,
    httpx.ConnectError,
    httpx.CloseError,
)

_RETRY_BACKOFF_S = 0.15


def _h1_session(old, max_conn: int):
    """Replace the default HTTP/2 session. With h2 every concurrent request
    multiplexes over ONE connection, so when it dies all in-flight requests
    fail together (and an immediate retry can hit the same dying connection).
    HTTP/1.1 gives independent bounded connections that fail individually."""
    return httpx.Client(
        base_url=old.base_url, headers=old.headers, timeout=old.timeout,
        follow_redirects=True, http2=False,
        limits=httpx.Limits(max_connections=max_conn,
                            max_keepalive_connections=max_conn,
                            keepalive_expiry=10),
    )


def harden_client(client, label: str = "db", max_conn: int = 12):
    """Idempotently switch to a bounded HTTP/1.1 session and wrap request()
    with 1 retry on transport-level disconnects."""
    pg = client.postgrest
    if getattr(pg.session, "_kjle_hardened", False):
        return client
    if isinstance(pg.session, httpx.Client):
        old = pg.session
        pg.session = _h1_session(old, max_conn)
        try:
            old.close()
        except Exception:
            pass
    session = pg.session
    original = session.request

    def request_with_retry(*args, **kwargs):
        try:
            return original(*args, **kwargs)
        except _RETRYABLE as exc:
            log.warning("[db:%s] transport error %s - reconnecting, retry 1/1",
                        label, type(exc).__name__)
            time.sleep(_RETRY_BACKOFF_S + random.random() * 0.25)
            return original(*args, **kwargs)  # fresh connection; 2nd failure propagates

    session.request = request_with_retry
    session._kjle_hardened = True
    return client
