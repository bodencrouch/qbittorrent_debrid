"""Title-similarity duplicate-torrent grouping, suppression, and cleanup."""

from __future__ import annotations

import asyncio
from typing import Any, Callable

from .policy import _duplicate_groups, _duplicate_keep_score, _has_tag, _queue_position

TAG_DUPLICATE = "qbx-duplicate"


class DuplicateManager:
    """Owns duplicate-scan scheduling, suppression tags, and group resolution."""

    def __init__(
        self,
        store: Any,
        stats: Any,
        *,
        qbt_getter: Callable[[], Any],
        snapshot_getter: Callable[[], Any],
        queueing_getter: Callable[[], bool | None],
        emit: Callable[..., None],
        remember: Callable[..., None],
        sync_local_tags: Callable[..., None],
        remember_all_threshold: int = 200,
    ) -> None:
        self._store = store
        self._stats = stats
        self._qbt_getter = qbt_getter
        self._snapshot_getter = snapshot_getter
        self._queueing_getter = queueing_getter
        self._emit = emit
        self._remember = remember
        self._sync_local_tags = sync_local_tags
        self._remember_all_threshold = int(remember_all_threshold)
        self.last_run_at: float = 0.0

    def should_run(self, now: float, force: bool) -> bool:
        if force:
            self.last_run_at = now
            self._stats.last_duplicate_at = now
            self._stats.duplicate_scan_count += 1
            return True
        interval = max(0, self._store.config.duplicates.interval_minutes) * 60
        if interval <= 0 or self.last_run_at <= 0 or now - self.last_run_at >= interval:
            self.last_run_at = now
            self._stats.last_duplicate_at = now
            self._stats.duplicate_scan_count += 1
            return True
        return False

    def wait_minutes(self, now: float) -> int:
        interval = max(0, self._store.config.duplicates.interval_minutes) * 60
        if interval <= 0 or self.last_run_at <= 0:
            return 0
        return max(0, int((interval - (now - self.last_run_at)) // 60))

    def suppresses_debrid(self) -> bool:
        cfg = self._store.config.duplicates
        return bool(cfg.enabled and cfg.action in {"pause", "delete"})

    async def clear_stale_suppression(
        self,
        torrents: list[dict],
        *,
        event_batch_id: int | None = None,
    ) -> None:
        if self.suppresses_debrid():
            return
        to_clear = [
            str(t.get("hash") or "")
            for t in torrents
            if t.get("hash") and _has_tag(t, TAG_DUPLICATE)
        ]
        if not to_clear:
            return
        qbt = self._qbt_getter()
        await qbt.remove_tags(to_clear, TAG_DUPLICATE)
        for h in to_clear:
            self._sync_local_tags(h, remove={TAG_DUPLICATE})
        snapshot = self._snapshot_getter()
        resume = [
            h
            for h in to_clear
            if str((snapshot.get(h) or {}).get("state") or "").startswith("paused")
        ]
        if resume:
            await qbt.resume(resume)
        self._emit(
            "duplicates.cleared",
            f"Cleared duplicate suppression on {len(to_clear)} torrent(s)",
            event_batch_id=event_batch_id,
            count=len(to_clear),
            resumed=len(resume),
        )

    async def manage(
        self,
        torrents: list[dict],
        *,
        event_batch_id: int | None = None,
    ) -> set[str]:
        cfg = self._store.config.duplicates
        if not cfg.enabled:
            self._stats.duplicates = 0
            await self.clear_stale_suppression(torrents, event_batch_id=event_batch_id)
            return set()

        duplicate_hashes: set[str] = set()
        quality_order = self._store.config.quality.order
        queueing = self._queueing_getter()
        groups = await asyncio.to_thread(_duplicate_groups, torrents, cfg.min_title_similarity)
        remember_dupes = len(torrents) <= self._remember_all_threshold
        for group in groups:
            keep = max(
                group,
                key=lambda torrent: _duplicate_keep_score(
                    torrent,
                    queueing,
                    quality_order,
                    self._store.config.quality.prefer_debrid,
                ),
            )
            duplicates_in_group: list[dict[str, object]] = []
            for torrent in group:
                h = torrent.get("hash", "")
                if not h or h == keep.get("hash"):
                    continue
                duplicate_hashes.add(h)
                duplicates_in_group.append(
                    {
                        "hash": h,
                        "name": torrent.get("name", h),
                        "queue_position": _queue_position(torrent),
                        "priority": int(torrent.get("priority") or 0),
                    }
                )
                if remember_dupes:
                    self._remember(
                        torrent,
                        "duplicate",
                        f"duplicate of '{keep.get('name', keep.get('hash'))}'",
                        event_batch_id=event_batch_id,
                    )
            if duplicates_in_group:
                self._emit(
                    "duplicates.group",
                    f"Duplicate group kept {keep.get('name', keep.get('hash'))}",
                    event_batch_id=event_batch_id,
                    keep_hash=keep.get("hash", ""),
                    keep_name=keep.get("name", keep.get("hash", "")),
                    keep_queue_position=_queue_position(keep),
                    keep_priority=int(keep.get("priority") or 0),
                    duplicates=duplicates_in_group[:25],
                    duplicate_count=len(duplicates_in_group),
                )

        self._stats.duplicates = len(duplicate_hashes)
        if not duplicate_hashes:
            return duplicate_hashes

        qbt = self._qbt_getter()
        hashes = sorted(duplicate_hashes)
        await qbt.add_tags(hashes, TAG_DUPLICATE)
        if cfg.action == "delete":
            await qbt.delete(hashes, delete_files=False)
            action = "deleted"
        elif cfg.action == "pause":
            await qbt.pause(hashes)
            action = "paused"
        else:
            action = "tagged"
        self._stats.actions += len(hashes) if cfg.action != "tag" else 0
        self._emit(
            "duplicates.managed",
            f"{action.title()} {len(hashes)} title-similar torrent(s)",
            event_batch_id=event_batch_id,
            count=len(hashes),
            action=action,
        )
        return duplicate_hashes
