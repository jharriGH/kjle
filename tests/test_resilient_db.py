"""Retry-on-disconnect wrapper + off-loop DB execution."""
import asyncio
import time

import httpx
import pytest

from api.lib.resilient_db import harden_client
from api.lib.concurrency import aexec


class _Session:
    def __init__(self, fails, exc=httpx.RemoteProtocolError):
        self.calls, self.fails, self.exc = 0, fails, exc

    def request(self, *a, **k):
        self.calls += 1
        if self.calls <= self.fails:
            raise self.exc("Server disconnected without sending a response.")
        return "ok"


class _Client:
    def __init__(self, session):
        class _P:
            pass
        self.postgrest = _P()
        self.postgrest.session = session


def test_one_disconnect_self_heals():
    s = _Session(fails=1)
    c = harden_client(_Client(s))
    assert c.postgrest.session.request("GET", "/x") == "ok"
    assert s.calls == 2


def test_second_failure_propagates_only_one_retry():
    s = _Session(fails=2)
    c = harden_client(_Client(s))
    with pytest.raises(httpx.RemoteProtocolError):
        c.postgrest.session.request("GET", "/x")
    assert s.calls == 2


def test_non_transport_errors_not_retried():
    s = _Session(fails=5, exc=ValueError)
    c = harden_client(_Client(s))
    with pytest.raises(ValueError):
        c.postgrest.session.request("GET", "/x")
    assert s.calls == 1


def test_idempotent_hardening():
    s = _Session(fails=0)
    c = _Client(s)
    harden_client(c); first = s.request
    harden_client(c)
    assert s.request is first


def test_aexec_does_not_block_event_loop():
    class _B:
        def execute(self):
            time.sleep(0.4)
            return "done"

    async def main():
        ticks = 0
        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.02); ticks += 1
        t = asyncio.create_task(ticker())
        r = await aexec(_B())
        t.cancel()
        return r, ticks

    r, ticks = asyncio.run(main())
    assert r == "done" and ticks >= 10


def test_real_client_uses_http1_bounded_pool():
    import os
    os.environ.setdefault("SUPABASE_URL", "https://x.supabase.co")
    os.environ.setdefault("SUPABASE_SERVICE_KEY", "a.b.c")
    from supabase import create_client
    c = create_client("https://x.supabase.co", "eyJhbGciOi.eyJyb2xlIjoi.c2ln")
    harden_client(c, "t", max_conn=7)
    sess = c.postgrest.session
    assert sess._kjle_hardened
    assert str(sess.base_url).startswith("https://x.supabase.co")
    assert "apikey" in {k.lower() for k in sess.headers}
    assert sess._transport._pool._http2 is False
    assert sess._transport._pool._max_connections == 7
