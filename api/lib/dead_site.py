"""Dead-site signal helpers (ContactEnginez scan -> leads.website_status)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

DEAD_SITE_WINDOW_DAYS = 30
WEBSITE_STATUSES = frozenset({"dead", "parked", "redirect", "live"})


def derive_website_status(
    site_dead: Optional[bool],
    is_parked: Optional[bool],
    status_code: Optional[int],
    reachable: Optional[bool],
    explicit: Optional[str] = None,
) -> Optional[str]:
    if site_dead:
        return "dead"
    if is_parked:
        return "parked"
    if status_code is not None and 300 <= status_code < 400:
        return "redirect"
    if reachable or (status_code is not None and 200 <= status_code < 300):
        return "live"
    if site_dead is False:
        return "live"
    if explicit in WEBSITE_STATUSES:
        return explicit
    return None


def dead_site_cutoff_iso(days: int = DEAD_SITE_WINDOW_DAYS) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def dead_site_keep_or(cutoff_iso: str) -> str:
    """PostgREST or() that keeps everything except recently-checked dead sites."""
    return (
        "website_status.is.null,website_status.neq.dead,"
        f"website_checked_at.is.null,website_checked_at.lt.{cutoff_iso}"
    )
