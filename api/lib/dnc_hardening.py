"""
DNC hardening (TASK-DNCHARDEN-1210, OE handoff card 4504).

1. DncCache  - per-identifier TTL cache. suppressed=True cached up to 10 min,
               not-suppressed only 60 s. Every in-process suppression WRITE path
               calls evict_*() so a fresh opt-out is never masked. A global epoch
               guards the read-then-store race (a lookup that began before an
               eviction can never store its stale result).
2. AuditQueue - fire-and-forget batched writer for dnc_audit_log so a check never
               waits on (or fails because of) an audit insert.
"""
from __future__ import annotations

import copy
import logging
import queue
import threading
import time
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

TTL_SUPPRESSED_S = 600.0
TTL_CLEAR_S = 60.0
MAX_ENTRIES = 50_000


class DncCache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._store: dict[tuple[str, str], dict[str, tuple[float, Any]]] = {}
        self._epoch = 0
        self.hits = 0
        self.misses = 0

    def begin(self) -> int:
        """Token to pass to put(); put is dropped if any eviction happened since."""
        with self._lock:
            return self._epoch

    def get(self, kind: str, ident: str, variant: str = "") -> Optional[Any]:
        now = time.monotonic()
        with self._lock:
            ent = self._store.get((kind, ident), {}).get(variant)
            if ent and ent[0] > now:
                self.hits += 1
                return copy.deepcopy(ent[1])
            self.misses += 1
            return None

    def put(self, kind: str, ident: str, value: Any, suppressed: bool,
            token: int, variant: str = "") -> None:
        ttl = TTL_SUPPRESSED_S if suppressed else TTL_CLEAR_S
        with self._lock:
            if token != self._epoch:
                return  # an opt-out landed mid-lookup; do not store possibly-stale
            if len(self._store) >= MAX_ENTRIES:
                now = time.monotonic()
                for k in [k for k, v in self._store.items()
                          if all(e[0] <= now for e in v.values())]:
                    del self._store[k]
                if len(self._store) >= MAX_ENTRIES:
                    self._store.clear()
            self._store.setdefault((kind, ident), {})[variant] = (
                time.monotonic() + ttl, copy.deepcopy(value))

    def evict(self, kind: str, ident: Optional[str]) -> None:
        if not ident:
            return
        with self._lock:
            self._epoch += 1
            self._store.pop((kind, ident), None)

    def evict_phone(self, phone: Optional[str]) -> None:
        self.evict("phone", phone)

    def evict_email(self, email: Optional[str]) -> None:
        """Email opt-out also changes the domain-level check for its domain."""
        if not email:
            return
        e = email.strip().lower()
        self.evict("email", e)
        if "@" in e:
            self.evict("domain", e.rsplit("@", 1)[1].lstrip("@"))

    def evict_domain(self, domain: Optional[str]) -> None:
        if domain:
            self.evict("domain", domain.strip().lower().lstrip("@"))


cache = DncCache()


class AuditQueue:
    """Bounded queue + one daemon thread; batches rows into a single insert."""

    def __init__(self, insert_batch: Callable[[list], None],
                 maxsize: int = 5000, batch: int = 50, linger_s: float = 0.5) -> None:
        self._q: "queue.Queue[dict]" = queue.Queue(maxsize=maxsize)
        self._insert = insert_batch
        self._batch = batch
        self._linger = linger_s
        self._t: Optional[threading.Thread] = None
        self._start_lock = threading.Lock()
        self.dropped = 0

    def _ensure(self) -> None:
        if self._t and self._t.is_alive():
            return
        with self._start_lock:
            if self._t and self._t.is_alive():
                return
            self._t = threading.Thread(target=self._run, name="dnc-audit", daemon=True)
            self._t.start()

    def put(self, row: dict) -> None:
        try:
            self._ensure()
            self._q.put_nowait(row)
        except Exception:  # full or any error: audit must never affect the check
            self.dropped += 1
            logger.warning("dnc: audit queue full/err, row dropped (total=%d)", self.dropped)

    def _run(self) -> None:
        while True:
            rows = [self._q.get()]
            deadline = time.monotonic() + self._linger
            while len(rows) < self._batch:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                try:
                    rows.append(self._q.get(timeout=rem))
                except queue.Empty:
                    break
            try:
                self._insert(rows)
            except Exception as e:
                logger.warning("dnc: audit batch insert failed (%d rows): %s", len(rows), e)
