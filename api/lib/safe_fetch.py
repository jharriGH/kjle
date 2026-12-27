"""SSRF-safe HTML fetch (httpx only, no external APIs).

- http/https only, ports 80/443/8080/8443 only
- hostname resolved once per hop; EVERY resolved address must be globally routable
  (blocks RFC-1918, loopback, link-local/metadata 169.254.x, CGNAT, multicast, reserved, ULA)
- the connection is PINNED to the validated IP (URL host replaced by the IP; Host header and
  TLS SNI/cert verification keep the original hostname) -> no DNS-rebinding window
- redirects followed manually (max 4), each hop re-validated
- body capped (default 1.5 MB), HTML-ish content types only
"""
from __future__ import annotations

import asyncio
import ipaddress
import random
import socket
from typing import Optional, Tuple
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

MAX_BYTES = 1_500_000
MAX_REDIRECTS = 4
_ALLOWED_PORTS = {80, 443, 8080, 8443}
_UAS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15",
]
_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


class UnsafeURL(Exception):
    pass


def ip_is_public(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if getattr(a, "ipv4_mapped", None):
        a = a.ipv4_mapped
    return a.is_global and not (a.is_multicast or a.is_loopback or a.is_link_local
                                or a.is_private or a.is_reserved or a.is_unspecified)


async def resolve_public(host: str, port: int) -> str:
    """Resolve host; return one validated public IP or raise UnsafeURL."""
    try:
        ipaddress.ip_address(host.strip("[]"))
        infos = [(None, None, None, None, (host.strip("[]"), port))]
    except ValueError:
        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except socket.gaierror as e:
            raise UnsafeURL(f"dns: {e}")
    ips = [i[4][0] for i in infos]
    if not ips or not all(ip_is_public(ip) for ip in ips):
        raise UnsafeURL("non-public address")
    return ips[0]


def _normalize(website: str) -> str:
    w = (website or "").strip()
    return w if w.startswith(("http://", "https://")) else f"https://{w}"


async def _get_once(client: httpx.AsyncClient, url: str, ua: str):
    """One pinned GET. Returns (status, location, text|None, final_url)."""
    sp = urlsplit(url)
    if sp.scheme not in ("http", "https") or not sp.hostname:
        raise UnsafeURL("scheme")
    port = sp.port or (443 if sp.scheme == "https" else 80)
    if port not in _ALLOWED_PORTS:
        raise UnsafeURL("port")
    ip = await resolve_public(sp.hostname, port)
    ip_host = f"[{ip}]" if ":" in ip else ip
    netloc = f"{ip_host}:{sp.port}" if sp.port else ip_host
    pinned = urlunsplit((sp.scheme, netloc, sp.path or "/", sp.query, ""))
    headers = {**_HEADERS, "User-Agent": ua, "Host": sp.netloc.split("@")[-1]}
    ext = {"sni_hostname": sp.hostname} if sp.scheme == "https" else {}
    async with client.stream("GET", pinned, headers=headers, extensions=ext) as resp:
        if resp.status_code in (301, 302, 303, 307, 308):
            return resp.status_code, resp.headers.get("location"), None, url
        if resp.status_code != 200:
            return resp.status_code, None, None, url
        ctype = resp.headers.get("content-type", "").lower()
        if ctype and not any(t in ctype for t in ("html", "xml", "text/plain")):
            return 415, None, None, url
        buf = bytearray()
        async for chunk in resp.aiter_bytes():
            buf += chunk
            if len(buf) >= MAX_BYTES:
                break
        enc = resp.encoding or "utf-8"
        return 200, None, bytes(buf).decode(enc, errors="replace"), url


async def safe_fetch_html(website: str) -> Tuple[Optional[str], Optional[str]]:
    """Drop-in for website_audit._fetch_html_free: (html, final_url) or (None, None)."""
    url = _normalize(website)
    uas = random.sample(_UAS, 2)
    for attempt, ua in enumerate(uas):
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(connect=15.0, read=15.0, write=10.0, pool=5.0),
                follow_redirects=False, verify=True,
            ) as client:
                cur = url
                for _ in range(MAX_REDIRECTS + 1):
                    status, loc, text, final = await _get_once(client, cur, ua)
                    if loc:
                        cur = urljoin(cur, loc)
                        continue
                    if status == 200:
                        return text, final
                    if attempt == 0 and (status in (403, 429) or status >= 500):
                        await asyncio.sleep(2)
                        break
                    return None, None
                else:
                    return None, None
        except UnsafeURL:
            return None, None
        except (httpx.TimeoutException, httpx.ConnectError):
            if attempt == 0:
                await asyncio.sleep(2)
                continue
            return None, None
        except Exception:
            return None, None
    return None, None
