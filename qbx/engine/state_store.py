"""Atomic, dirty-tracked JSON persistence for interceptor per-torrent state."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
import time

log = logging.getLogger("qbx.state_store")


class TorrentStateStore:
    """Owns ``interceptor-state.json`` with debounced off-thread atomic writes."""

    def __init__(self, path: Path, *, min_interval_seconds: float = 15.0) -> None:
        self.path = Path(path)
        self.min_interval_seconds = float(min_interval_seconds)
        self.dirty: bool = False
        self.last_saved_at: float = 0.0
        self._save_lock = asyncio.Lock()
        self.data: dict[str, dict] = self.load()

    def load(self) -> dict[str, dict]:
        try:
            if self.path.exists():
                raw = json.loads(self.path.read_text())
                if isinstance(raw, dict):
                    return {str(k): v for k, v in raw.items() if isinstance(v, dict)}
        except Exception as exc:
            log.warning("Ignoring unreadable interceptor state: %s", exc)
        return {}

    def mark_dirty(self) -> None:
        """Flag state as needing an off-thread flush without blocking the event loop."""
        self.dirty = True

    def write_snapshot(self, snapshot: dict) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(snapshot, sort_keys=True))
            tmp.replace(self.path)
        except Exception as exc:  # pragma: no cover - state is helpful, not critical
            log.debug("failed to persist interceptor state: %s", exc)

    async def flush(self, *, force: bool = False, min_interval_seconds: float | None = None) -> None:
        if not self.dirty:
            return
        interval = self.min_interval_seconds if min_interval_seconds is None else float(min_interval_seconds)
        now = time.time()
        if not force and now - self.last_saved_at < interval:
            return
        async with self._save_lock:
            if not self.dirty:
                return
            self.dirty = False
            self.last_saved_at = now
            snapshot = dict(self.data)
            await asyncio.to_thread(self.write_snapshot, snapshot)
