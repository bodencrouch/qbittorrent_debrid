"""Background content-hash auto-placement runner."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import time
from typing import Any, Callable

from .ownership import OwnershipRegistry, TorrentRoot
from .placement import (
    TorrentFileNeed,
    apply_placement_plan,
    build_placement_plan,
    torrent_eligible,
)

log = logging.getLogger("qbx.auto_placement")


class AutoPlacementRunner:
    """Schedules and executes budgeted auto-placement passes off the scan loop."""

    def __init__(
        self,
        store: Any,
        stats: Any,
        *,
        qbt_getter: Callable[[], Any],
        inflight_getter: Callable[[], set[str]],
        hash_index_factory: Callable[[], Any],
        record_outcome: Callable[..., None],
        emit: Callable[..., None],
    ) -> None:
        self._store = store
        self._stats = stats
        self._qbt_getter = qbt_getter
        self._inflight_getter = inflight_getter
        self._hash_index_factory = hash_index_factory
        self._record_outcome = record_outcome
        self._emit = emit
        self.last_run_at: float = 0.0
        self.task: asyncio.Task | None = None

    def should_run(self, now: float, force: bool) -> bool:
        mcfg = self._store.config.matcher
        if not mcfg.enabled or not mcfg.auto_placement:
            return False
        if force:
            return True
        interval = max(0, mcfg.interval_minutes) * 60
        if interval <= 0 or self.last_run_at <= 0 or now - self.last_run_at >= interval:
            return True
        return False

    def schedule(
        self,
        torrents: list[dict],
        *,
        force: bool,
        event_batch_id: int | None,
        reason: str,
        limit_hashes: set[str] | None = None,
    ) -> None:
        now = time.time()
        if not self.should_run(now, force):
            return
        if self.task and not self.task.done():
            return
        snapshot = list(torrents)
        self.task = asyncio.create_task(
            self.run(
                snapshot,
                event_batch_id=event_batch_id,
                reason=reason,
                limit_hashes=limit_hashes,
            ),
            name="qbx-auto-placement",
        )

    async def run(
        self,
        torrents: list[dict],
        *,
        event_batch_id: int | None = None,
        reason: str = "interval",
        limit_hashes: set[str] | None = None,
    ) -> None:
        mcfg = self._store.config.matcher
        if not mcfg.enabled or not mcfg.auto_placement:
            return
        now = time.time()
        self.last_run_at = now
        self._stats.last_placement_at = now
        self._stats.placement_scan_count += 1
        self._emit(
            "placement.pass.start",
            f"Auto placement pass ({reason})",
            event_batch_id=event_batch_id,
            reason=reason,
            torrents=len(torrents),
        )
        try:
            await self.run_pass(
                torrents,
                event_batch_id=event_batch_id,
                limit_hashes=limit_hashes,
            )
        except Exception as exc:
            log.exception("auto placement pass failed")
            self._emit(
                "placement.pass.failed",
                f"Auto placement failed: {exc}",
                event_batch_id=event_batch_id,
                error=str(exc),
            )

    async def run_pass(
        self,
        torrents: list[dict],
        *,
        event_batch_id: int | None,
        limit_hashes: set[str] | None,
    ) -> None:
        mcfg = self._store.config.matcher
        qbt = self._qbt_getter()
        inflight_set = self._inflight_getter()
        hash_index = self._hash_index_factory()
        roots = await self.search_roots(torrents)
        if not roots:
            self._emit(
                "placement.pass.skipped",
                "No search roots configured for auto placement",
                event_batch_id=event_batch_id,
            )
            return

        ownership = OwnershipRegistry(
            [
                TorrentRoot(
                    hash=str(t.get("hash") or ""),
                    save_path=str(t.get("save_path") or ""),
                    content_path=str(t.get("content_path") or ""),
                )
                for t in torrents
                if t.get("hash")
            ]
        )

        budget_torrents = max(1, int(mcfg.max_torrents_per_pass))
        budget_hash = max(0, int(mcfg.max_hash_bytes_per_pass))
        budget_recheck = max(0, int(mcfg.max_rechecks_per_pass))
        moves = hardlinks = skips = rechecks = considered = 0
        warmed: set[str] = set()

        pool = torrents
        if limit_hashes:
            pool = [t for t in torrents if str(t.get("hash") or "") in limit_hashes]

        for torrent in pool:
            if considered >= budget_torrents:
                break
            h = str(torrent.get("hash") or "")
            if not h:
                continue
            ok, _skip_reason = torrent_eligible(torrent, inflight=h in inflight_set)
            if not ok:
                continue
            considered += 1
            try:
                files_raw = await qbt.files(h)
            except Exception as exc:
                self._emit(
                    "placement.skip",
                    f"files API failed for {h}: {exc}",
                    event_batch_id=event_batch_id,
                    hash=h,
                    reason="files_api",
                )
                skips += 1
                self._record_outcome(h, placed=False, skip_reason=f"files_api: {exc}")
                continue
            if not files_raw:
                continue
            ownership.set_files(h, [str(f.get("name") or "") for f in files_raw])
            warmed.add(h.lower())
            needs = [
                TorrentFileNeed(
                    index=int(f.get("index", i)),
                    name=str(f.get("name") or ""),
                    size=int(f.get("size") or 0),
                )
                for i, f in enumerate(files_raw)
                if f.get("name") and int(f.get("size") or 0) > 0
            ]
            save_path = torrent.get("save_path") or ""
            if not save_path:
                skips += 1
                continue

            plan = await asyncio.to_thread(
                build_placement_plan,
                torrent_hash=h,
                save_path=save_path,
                files=needs,
                search_roots=roots,
                hash_index=hash_index,
                ownership=ownership,
                require_same_extension=mcfg.require_same_extension,
                max_hash_bytes=budget_hash,
            )
            for action in plan.actions:
                if action.source is None:
                    continue
                for oh in ownership.prefix_may_own(action.source):
                    if oh.lower() == h.lower() or oh.lower() in warmed:
                        continue
                    try:
                        other_files = await qbt.files(oh)
                        ownership.set_files(oh, [str(f.get("name") or "") for f in other_files])
                    except Exception:
                        pass
                    warmed.add(oh.lower())
            if any(a.kind == "move" for a in plan.actions):
                plan = await asyncio.to_thread(
                    build_placement_plan,
                    torrent_hash=h,
                    save_path=save_path,
                    files=needs,
                    search_roots=roots,
                    hash_index=hash_index,
                    ownership=ownership,
                    require_same_extension=mcfg.require_same_extension,
                    max_hash_bytes=budget_hash,
                )

            results = await asyncio.to_thread(apply_placement_plan, plan)
            placed = False
            torrent_skip_reason = ""
            for action in results:
                if action.kind == "move":
                    moves += 1
                    placed = True
                    self._emit(
                        "placement.move",
                        f"Moved {action.source} → {action.expected}",
                        event_batch_id=event_batch_id,
                        hash=h,
                        source=str(action.source),
                        dest=str(action.expected),
                    )
                elif action.kind == "hardlink":
                    hardlinks += 1
                    placed = True
                    self._emit(
                        "placement.hardlink",
                        f"Hardlinked {action.source} → {action.expected}",
                        event_batch_id=event_batch_id,
                        hash=h,
                        source=str(action.source),
                        dest=str(action.expected),
                    )
                elif action.kind == "skip":
                    skips += 1
                    torrent_skip_reason = str(action.reason)
                    self._emit(
                        "placement.skip",
                        f"Skipped {action.torrent_file}: {action.reason}",
                        event_batch_id=event_batch_id,
                        hash=h,
                        reason=action.reason,
                        file=action.torrent_file,
                    )
            self._record_outcome(h, placed=placed, skip_reason=torrent_skip_reason)
            if placed and mcfg.recheck and rechecks < budget_recheck:
                try:
                    await qbt.recheck(h)
                    rechecks += 1
                    self._emit(
                        "placement.recheck",
                        f"Recheck queued after placement for {h}",
                        event_batch_id=event_batch_id,
                        hash=h,
                    )
                except Exception as exc:
                    self._emit(
                        "placement.skip",
                        f"Recheck failed for {h}: {exc}",
                        event_batch_id=event_batch_id,
                        hash=h,
                        reason="recheck_failed",
                    )

        self._stats.placement_moves += moves
        self._stats.placement_hardlinks += hardlinks
        self._stats.placement_skips += skips
        self._emit(
            "placement.pass.done",
            f"Placement pass: {moves} move(s), {hardlinks} hardlink(s), {skips} skip(s)",
            event_batch_id=event_batch_id,
            moves=moves,
            hardlinks=hardlinks,
            skips=skips,
            rechecks=rechecks,
            considered=considered,
        )

    async def search_roots(self, torrents: list[dict]) -> list[Path]:
        raw_paths: list[tuple[str, bool]] = []
        seen_raw: set[str] = set()
        for raw in self._store.config.matcher.folders:
            raw = (raw or "").strip()
            if raw and raw not in seen_raw:
                seen_raw.add(raw)
                raw_paths.append((raw, False))
        for t in torrents:
            for key_name in ("save_path", "content_path"):
                raw = (t.get(key_name) or "").strip()
                if raw and raw not in seen_raw:
                    seen_raw.add(raw)
                    raw_paths.append((raw, key_name == "content_path"))
        return await asyncio.to_thread(self.resolve_roots, raw_paths)

    @staticmethod
    def resolve_roots(raw_paths: list[tuple[str, bool]]) -> list[Path]:
        roots: list[Path] = []
        seen: set[str] = set()
        for raw, is_content_path in raw_paths:
            try:
                p = Path(raw).expanduser().resolve()
            except OSError:
                continue
            if is_content_path and p.is_file():
                p = p.parent
            key = str(p)
            if key not in seen:
                seen.add(key)
                roots.append(p)
        return roots

    def maybe_after_debrid(
        self,
        torrent: dict,
        *,
        event_batch_id: int | None = None,
    ) -> None:
        mcfg = self._store.config.matcher
        if not (mcfg.enabled and mcfg.auto_placement and mcfg.run_after_debrid):
            return
        h = str(torrent.get("hash") or "")
        self.schedule(
            [torrent],
            force=True,
            event_batch_id=event_batch_id,
            reason="post_debrid",
            limit_hashes={h} if h else None,
        )
