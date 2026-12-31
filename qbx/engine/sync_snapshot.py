"""Shared read-only view over qBittorrent's delta-sync torrent snapshot.

Decouples callers (``server.py``, ``Interceptor``, ``cross_link.py``) from
private ``_sync_torrents`` / ``_snapshot_*`` attributes inside ``Interceptor``.
"""

from __future__ import annotations

import time
from typing import Callable


class QbtSyncSnapshot:
    """Exposes staleness-gated reads over an in-memory ``hash -> torrent`` map."""

    def __init__(
        self,
        torrents_by_hash: dict[str, dict] | Callable[[], dict[str, dict]],
        *,
        last_sync_at_getter: Callable[[], float],
        max_age_seconds_getter: Callable[[], float],
        emit: Callable[..., None] | None = None,
    ) -> None:
        self._torrents_source = torrents_by_hash
        self._last_sync_at_getter = last_sync_at_getter
        self._max_age_seconds_getter = max_age_seconds_getter
        self._emit = emit
        self.stale_at: float = 0.0

    @property
    def torrents_by_hash(self) -> dict[str, dict]:
        if callable(self._torrents_source):
            return self._torrents_source()
        return self._torrents_source

    def ready(self, now: float | None = None) -> bool:
        """True when sync/maindata fed the snapshot recently enough to trust."""
        last_sync_at = float(self._last_sync_at_getter() or 0.0)
        if not self.torrents_by_hash or last_sync_at <= 0:
            return False
        current = time.time() if now is None else float(now)
        age = current - last_sync_at
        max_age = float(self._max_age_seconds_getter())
        if age > max_age:
            if not self.stale_at:
                self.stale_at = current
                if callable(self._emit):
                    self._emit(
                        "sync.snapshot.stale",
                        f"Sync snapshot is {int(age)}s old (max {int(max_age)}s); "
                        "falling back to torrents/info",
                        age_seconds=int(age),
                        max_age_seconds=int(max_age),
                    )
            return False
        if self.stale_at:
            self.stale_at = 0.0
            if callable(self._emit):
                self._emit(
                    "sync.snapshot.fresh",
                    "Sync snapshot is current again; serving scans from the snapshot",
                )
        return True

    def torrents(self, category: str | None = None) -> list[dict]:
        rows = list(self.torrents_by_hash.values())
        if category is not None:
            rows = [t for t in rows if t.get("category") == category]
        return rows

    def get(self, torrent_hash: str) -> dict | None:
        row = self.torrents_by_hash.get(torrent_hash)
        if row is not None:
            return row
        return self.torrents_by_hash.get((torrent_hash or "").lower())

    def torrent_name(self, torrent_hash: str) -> str:
        row = self.get(torrent_hash) or {}
        return str(row.get("name") or "")
