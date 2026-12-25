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


def harden_client(client, label: str = "db"):
    """Idempotently wrap client.postgrest.session.request with 1 retry."""
    session = client.postgrest.session
    if getattr(session, "_kjle_hardened", False):
        return client
    original = session.request

    def request_with_retry(*args, **kwargs):
        try:
            return original(*args, **kwargs)
        except _RETRYABLE as exc:
            log.warning("[db:%s] transport error %s - reconnecting, retry 1/1",
                        label, type(exc).__name__)
            time.sleep(_RETRY_BACKOFF_S)
            return original(*args, **kwargs)  # fresh connection; 2nd failure propagates

    session.request = request_with_retry
    session._kjle_hardened = True
    return client
