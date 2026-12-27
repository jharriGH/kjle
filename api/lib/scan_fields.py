"""Extract contact/social fields from an already-fetched HTML page (pure, no I/O).

Used by workers/enrich_daemon. Extracts: email (best single), whatsapp, messenger,
yelp_url, owner_name. No external APIs — string/regex parsing only.
"""
from __future__ import annotations

import html as _html
import json
import re
from typing import Optional
from urllib.parse import unquote, urlsplit

_FREEMAIL = {
    "gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "aol.com", "icloud.com",
    "live.com", "msn.com", "comcast.net", "me.com", "protonmail.com", "proton.me",
    "att.net", "verizon.net", "sbcglobal.net", "ymail.com", "mail.com", "gmx.com",
}
_JUNK_LOCAL = re.compile(
    r"^(no[-_.]?reply|do[-_.]?not[-_.]?reply|donotreply|mailer[-_.]?daemon|postmaster|"
    r"abuse|bounce[s]?|webmaster|root|null|test|user|username|name|email|your[-_.]?email|"
    r"yourname|first[-_.]?last|firstname|lastname|john\.?doe)$", re.I)
_JUNK_DOMAIN = re.compile(
    r"(^|\.)(example\.(com|org|net)|domain\.com|yourdomain\.com|email\.com|mysite\.com|"
    r"sentry\.io|sentry-next\.wixpress\.com|wixpress\.com|godaddy\.com|schema\.org|"
    r"w3\.org|wordpress\.(org|com)|gravatar\.com|test\.com|sample\.com|localhost)$", re.I)
_IMG_EXT = re.compile(r"\.(png|jpe?g|gif|svg|webp|avif|ico|bmp|css|js|woff2?|ttf|eot|map|pdf)$", re.I)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,24}")
_MAILTO_RE = re.compile(r"mailto:([^\"'<>\s?&#]+)", re.I)


def _host_root(host: str) -> str:
    h = (host or "").lower().split(":")[0]
    if h.startswith("www."):
        h = h[4:]
    return h


def clean_email(raw: str) -> Optional[str]:
    e = unquote(_html.unescape(raw or "")).strip().strip(".,;:()[]<>\"'").lower()
    if not _EMAIL_RE.fullmatch(e):
        return None
    local, _, dom = e.partition("@")
    if _JUNK_LOCAL.match(local) or _JUNK_DOMAIN.search(dom) or _IMG_EXT.search(e):
        return None
    if re.search(r"@\d+x\.", e) or re.match(r"^[0-9a-f]{24,}$", local):  # retina img names / hashes
        return None
    return e


def _pick_email(cands: list[str], site_host: str) -> Optional[str]:
    if not cands:
        return None
    root = _host_root(site_host)

    def rank(e: str):
        dom = e.split("@", 1)[1]
        own = bool(root) and (dom == root or dom.endswith("." + root) or root.endswith("." + dom))
        return (0 if own else (2 if dom in _FREEMAIL else 1), cands.index(e))
    return sorted(set(cands), key=rank)[0]


def extract_email(html: str, site_host: str) -> Optional[str]:
    cands: list[str] = []
    for m in _MAILTO_RE.finditer(html):
        e = clean_email(m.group(1))
        if e:
            cands.append(e)
    if not cands:  # page text only when no mailto
        text = re.sub(r"<(script|style)\b.*?</\1>", " ", html, flags=re.S | re.I)
        text = _html.unescape(re.sub(r"<[^>]+>", " ", text))
        for m in _EMAIL_RE.finditer(text):
            e = clean_email(m.group(0))
            if e:
                cands.append(e)
    return _pick_email(cands, site_host)


_WA_NUM = re.compile(
    r"(?:https?:)?//(?:wa\.me/\+?(\d{7,15})|(?:api|web)\.whatsapp\.com/send/?\?[^\"'\s>]*?phone=\+?(\d{7,15}))", re.I)
_WA_NUM_SCHEME = re.compile(r"whatsapp://send\?[^\"'\s>]*?phone=\+?(\d{7,15})", re.I)
_WA_LINK = re.compile(r"(?:https?:)?//wa\.link/([A-Za-z0-9]+)", re.I)
_WA_WIDGET = re.compile(
    r"click[\s\-_]*to[\s\-_]*chat|whatsapp[\s\-_]*(?:chat|widget|button|float)|joinchat|"
    r"wa[-_]chat[-_]widget|getbutton\.io|elfsight[^\"']{0,80}whatsapp|wati\.io|"
    r"class=\"[^\"]*(?:ctc[-_]|whatsapp)[^\"]*\"", re.I)


def extract_whatsapp(html: str) -> Optional[str]:
    h = _html.unescape(html)
    m = _WA_NUM.search(h)
    if m:
        return f"https://wa.me/{m.group(1) or m.group(2)}"
    m = _WA_NUM_SCHEME.search(h)
    if m:
        return f"https://wa.me/{m.group(1)}"
    m = _WA_LINK.search(h)
    if m:
        return f"https://wa.link/{m.group(1)}"
    if re.search(r"wa\.me/|api\.whatsapp\.com|web\.whatsapp\.com|whatsapp://", h, re.I) or _WA_WIDGET.search(h):
        return "widget"
    return None


_MME = re.compile(r"(?:https?:)?//(?:www\.)?m\.me/([A-Za-z0-9._\-]{3,})", re.I)
_FB_MSG = re.compile(r"facebook\.com/messages/t/([A-Za-z0-9._\-]+)", re.I)
_FB_PLUGIN = re.compile(r"fb-customerchat|customerchat\.js|xfbml\.customerchat|messenger-chat|"
                        r"data-messenger|MessengerExtensions", re.I)
_FB_PAGE_ID = re.compile(r"page_id[\"'=\s:]+[\"']?(\d{6,20})", re.I)


def extract_messenger(html: str) -> Optional[str]:
    h = _html.unescape(html)
    m = _MME.search(h)
    if m and m.group(1).lower() not in ("share", "share.php"):
        return f"https://m.me/{m.group(1)}"
    m = _FB_MSG.search(h)
    if m:
        return f"https://m.me/{m.group(1)}"
    if _FB_PLUGIN.search(h):
        pid = _FB_PAGE_ID.search(h)
        return f"https://m.me/{pid.group(1)}" if pid else "widget"
    return None


_YELP = re.compile(r"https?://(?:www\.)?yelp\.com/biz/([A-Za-z0-9\-_%]+)", re.I)


def extract_yelp(html: str) -> Optional[str]:
    m = _YELP.search(_html.unescape(html))
    return f"https://www.yelp.com/biz/{m.group(1)}" if m else None


_NAME = r"([A-Z][a-z]{1,20}(?:\s[A-Z]\.?)?\s[A-Z][a-zA-Z'\-]{1,24})"
_OWNER_PATTERNS = [
    re.compile(r"\b(?i:owner|founder|proprietor|president|ceo)\s*(?:&\s*\w+\s*)?[:\-–—|]\s*" + _NAME),
    re.compile(r"\b(?i:owned|founded|operated|run)\s+(?i:by)\s+" + _NAME),
    re.compile(_NAME + r",?\s+(?:is\s+(?:the\s+)?|,\s*)?(?i:owner|founder|proprietor)\b"),
]
_NAME_BAD = re.compile(r"\b(our|the|team|family|company|services?|llc|inc|group|contact|about|us|"
                       r"customer|home|read|more|your|local|licensed)\b", re.I)


def _valid_name(n: str) -> bool:
    return 2 <= len(n.split()) <= 3 and not _NAME_BAD.search(n)


def extract_owner(html: str) -> Optional[str]:
    # JSON-LD founder / owner Person
    for blk in re.findall(r"<script[^>]+application/ld\+json[^>]*>(.*?)</script>", html, re.S | re.I):
        try:
            data = json.loads(blk.strip())
        except Exception:
            continue
        stack = [data]
        while stack:
            d = stack.pop()
            if isinstance(d, list):
                stack.extend(d)
            elif isinstance(d, dict):
                for key in ("founder", "owner"):
                    v = d.get(key)
                    for item in (v if isinstance(v, list) else [v]):
                        nm = item.get("name") if isinstance(item, dict) else item
                        if isinstance(nm, str) and _valid_name(nm.strip()) and re.fullmatch(_NAME, nm.strip()):
                            return nm.strip()
                stack.extend(x for x in d.values() if isinstance(x, (dict, list)))
    text = re.sub(r"<(script|style)\b.*?</\1>", " ", html, flags=re.S | re.I)
    text = re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", text)))
    for pat in _OWNER_PATTERNS:
        m = pat.search(text)
        if m and _valid_name(m.group(1)):
            return m.group(1)
    return None


def extract_fields(html: str, final_url: Optional[str], lead_has_email: bool, lead_has_owner: bool) -> dict:
    """Return only the keys that were found."""
    host = urlsplit(final_url or "").hostname or ""
    out: dict = {}
    if not lead_has_email:
        e = extract_email(html, host)
        if e:
            out["email"] = e
    for key, fn in (("whatsapp", extract_whatsapp), ("messenger", extract_messenger), ("yelp_url", extract_yelp)):
        v = fn(html)
        if v:
            out[key] = v
    if not lead_has_owner:
        o = extract_owner(html)
        if o:
            out["owner_name"] = o
    return out
