"""Cross-torrent duplicate-file linking (semantics S10, decision D5).

When the same content exists in two torrents — any filename, path, or
progress — the complete copy is hardlinked into the other torrent's expected
content path so both torrents share one inode on disk.

Write-safety invariants (D5), enforced here and covered by dedicated tests:

- Only COMPLETE, hash-verified copies are ever a link source. Incomplete
  files are never hashed and never linked.
- The target file must hold no verified data (``progress == 0``, or its
  on-disk file is absent/zero). Partial target data is never overwritten
  without hash proof; a byte-identical full-size copy may be replaced with
  a hardlink (that is plain dedupe). Everything else skips ``target_partial``.
- The target torrent is STOPPED before the link and started only after a
  recheck confirms the linked file is complete. On an unconfirmed recheck
  the torrent stays stopped — bad pieces must never download over a shared
  inode.
- Cross-device links are skipped (``exdev``), never silently copied.
- A writable inode is never shared between two actively-downloading
  torrents: the source is complete by construction, and the target is
  rechecked before it may resume.

Persistence follows :mod:`qbx.engine.file_stall` (atomic JSON blobs in the
config dir); the audit trail reuses :class:`qbx.engine.content_dedupe.AuditLog`.
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import posixpath
import time
from pathlib import Path
from typing import TYPE_CHECKING, Awaitable, Callable

from .content_dedupe import AuditLog
from .disk_index import scan_roots
from .hash_index import HashIndex

if TYPE_CHECKING:  # pragma: no cover
    from ..config import ConfigStore
    from ..events import EventBus

log = logging.getLogger("qbx.crosslink")

TAG_LINKED = "qbx-linked"

_STOPPED_STATES = frozenset({"stoppedDL", "pausedDL", "stoppedUP", "pausedUP"})
_ACTIVE_DOWNLOAD_STATES = frozenset({"downloading", "forcedDL"})
_CHECKING_STATES = frozenset({"checkingDL", "checkingUP", "checkingResumeData"})
# How long a torrent gets to enter a checking state after torrents/recheck
# before the wait loop assumes the recheck already finished.
_RECHECK_ENTER_GRACE = 10.0
# Catalog writes are debounced; rows change on every budgeted files sample.
_CATALOG_SAVE_INTERVAL = 30.0


def _atomic_write(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, sort_keys=True))
    tmp.replace(path)


def _load_blob(path: Path) -> dict:
    try:
        if path.exists():
            data = json.loads(path.read_text())
            if isinstance(data, dict):
                return data
    except Exception as exc:
        log.warning("Ignoring unreadable cross-link store %s: %s", path.name, exc)
    return {}


class FileCatalog:
    """Lightweight ``(hash, index) -> size/name/progress`` catalog.

    Fed from ``torrents/files`` responses the interceptor already fetches
    (wanted-file narrowing, file-stall sampling, completion reconcile) —
    never from a library sweep.
    """

    def __init__(self, path: Path, *, min_size_bytes: int = 0) -> None:
        self._path = path
        self._min_size = min_size_bytes
        self._data: dict[str, dict] = _load_blob(path)
        self._dirty = False
        self._last_saved_at = 0.0

    def record(self, torrent_hash: str, files: list[dict], *, save_path: str = "") -> None:
        if not torrent_hash or not files:
            return
        entry = self._data.setdefault(torrent_hash, {})
        if save_path:
            entry["save_path"] = save_path
        entry["updated_at"] = time.time()
        rows: dict[str, dict] = {}
        for position, f in enumerate(files):
            size = int(f.get("size") or 0)
            if self._min_size and size < self._min_size:
                continue
            idx = str(f.get("index", position))
            rows[idx] = {
                "name": str(f.get("name") or ""),
                "size": size,
                "progress": float(f.get("progress") or 0),
                "priority": int(f.get("priority", 1) or 0),
            }
        entry["files"] = rows
        self._dirty = True

    def save_path(self, torrent_hash: str) -> str:
        return str(self._data.get(torrent_hash, {}).get("save_path") or "")

    def has(self, torrent_hash: str) -> bool:
        return torrent_hash in self._data

    def get_file(self, torrent_hash: str, index: int | str) -> dict | None:
        files = self._data.get(torrent_hash, {}).get("files") or {}
        row = files.get(str(index))
        return dict(row) if isinstance(row, dict) else None

    def set_file_priority(self, torrent_hash: str, index: int | str, priority: int) -> None:
        files = self._data.get(torrent_hash, {}).get("files")
        if not isinstance(files, dict):
            return
        row = files.get(str(index))
        if isinstance(row, dict):
            row["priority"] = int(priority)
            self._dirty = True

    def files_for(self, torrent_hash: str) -> dict[str, dict]:
        files = self._data.get(torrent_hash, {}).get("files")
        return dict(files) if isinstance(files, dict) else {}

    def prune(self, active_hashes: set[str]) -> int:
        """Drop catalog entries for hashes not in *active_hashes*."""
        stale = [h for h in self._data if h not in active_hashes]
        for h in stale:
            self._data.pop(h, None)
        if stale:
            self._dirty = True
        return len(stale)

    def complete_by_size(self) -> dict[int, list[tuple[str, str, dict]]]:
        """Return complete files (``progress >= 1``) indexed by exact byte size."""
        out: dict[int, list[tuple[str, str, dict]]] = {}
        for h, entry in self._data.items():
            for idx, row in (entry.get("files") or {}).items():
                size = int(row.get("size") or 0)
                if size <= 0:
                    continue
                if float(row.get("progress") or 0) >= 1:
                    out.setdefault(size, []).append((h, idx, row))
        return out

    def complete_sources(self, size: int, *, exclude_hash: str = "") -> list[tuple[str, str, dict]]:
        """(hash, index, row) for complete files of exactly *size* bytes."""
        return self._match(size, exclude_hash, want_complete=True)

    def incomplete_wanted(self, size: int, *, exclude_hash: str = "") -> list[tuple[str, str, dict]]:
        """(hash, index, row) for wanted, incomplete files of exactly *size* bytes."""
        return self._match(size, exclude_hash, want_complete=False)

    def _match(self, size: int, exclude_hash: str, *, want_complete: bool) -> list[tuple[str, str, dict]]:
        out: list[tuple[str, str, dict]] = []
        if size <= 0:
            return out
        for h, entry in self._data.items():
            if h == exclude_hash:
                continue
            for idx, row in (entry.get("files") or {}).items():
                if int(row.get("size") or 0) != size:
                    continue
                progress = float(row.get("progress") or 0)
                if want_complete:
                    if progress >= 1:
                        out.append((h, idx, row))
                elif progress < 1 and int(row.get("priority", 1) or 0) > 0:
                    out.append((h, idx, row))
        return out

    def occurrences(
        self,
        *,
        size: int,
        name: str,
        exclude_hash: str = "",
    ) -> list[dict]:
        """Every catalogued file of this size, optionally matching basename."""
        out: list[dict] = []
        if size <= 0:
            return out
        base = posixpath.basename((name or "").replace("\\", "/")).lower()
        for h, entry in self._data.items():
            if h == exclude_hash:
                continue
            save = str(entry.get("save_path") or "")
            for idx, row in (entry.get("files") or {}).items():
                if int(row.get("size") or 0) != size:
                    continue
                row_name = str(row.get("name") or "")
                row_base = posixpath.basename(row_name.replace("\\", "/")).lower()
                if base and row_base and row_base != base:
                    continue
                progress = float(row.get("progress") or 0)
                rel = row_name.replace("\\", "/")
                out.append({
                    "hash": h,
                    "index": int(idx) if str(idx).isdigit() else idx,
                    "name": row_name,
                    "path": str(Path(save) / rel) if save else rel,
                    "progress": progress,
                    "complete": progress >= 1,
                })
        return out

    def drop(self, torrent_hash: str) -> None:
        if self._data.pop(torrent_hash, None) is not None:
            self._dirty = True

    def save(self, *, force: bool = False) -> None:
        now = time.time()
        if not self._dirty:
            return
        if not force and now - self._last_saved_at < _CATALOG_SAVE_INTERVAL:
            return
        self._dirty = False
        self._last_saved_at = now
        try:
            _atomic_write(self._path, self._data)
        except OSError as exc:  # pragma: no cover - catalog is helpful, not critical
            log.debug("failed to persist cross-link catalog: %s", exc)


class LinkRegistry:
    """Durable ledger of cross-torrent links: this is "LINKED internally"."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._data: dict[str, dict] = _load_blob(path)

    @staticmethod
    def _key(target_hash: str, target_index: int | str) -> str:
        return f"{target_hash}:{target_index}"

    def is_linked(self, target_hash: str, target_index: int | str) -> bool:
        row = self._data.get(self._key(target_hash, target_index))
        return bool(row) and row.get("outcome") == "linked"

    def record(
        self,
        *,
        target_hash: str,
        target_index: int | str,
        source_path: str,
        source_hash: str = "",
        digest: str = "",
        inode: tuple[int, int] | None = None,
        outcome: str = "linked",
    ) -> dict:
        row = {
            "target_hash": target_hash,
            "target_index": int(target_index),
            "source_path": source_path,
            "source_hash": source_hash,
            "digest": digest,
            "inode": list(inode) if inode else None,
            "linked_at": time.time(),
            "outcome": outcome,
        }
        self._data[self._key(target_hash, target_index)] = row
        try:
            _atomic_write(self._path, self._data)
        except OSError as exc:  # pragma: no cover
            log.debug("failed to persist cross-link registry: %s", exc)
        return row

    def rows(self) -> list[dict]:
        out = sorted(self._data.values(), key=lambda r: float(r.get("linked_at") or 0), reverse=True)
        return out


class DeferredRegistry:
    """Durable ledger of active-overlap deferrals awaiting owner completion."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._data: dict[str, dict] = _load_blob(path)

    @staticmethod
    def _key(target_hash: str, target_index: int | str) -> str:
        return f"{target_hash}:{int(target_index)}"

    def _save(self) -> None:
        try:
            _atomic_write(self._path, self._data)
        except OSError as exc:  # pragma: no cover
            log.debug("failed to persist cross-link deferred registry: %s", exc)

    def is_deferred(self, target_hash: str, target_index: int | str) -> bool:
        return self._key(target_hash, target_index) in self._data

    def get(self, target_hash: str, target_index: int | str) -> dict | None:
        row = self._data.get(self._key(target_hash, target_index))
        return dict(row) if isinstance(row, dict) else None

    def record(
        self,
        *,
        target_hash: str,
        target_index: int | str,
        owner_hash: str,
        owner_index: int | str,
        size: int,
        basename: str,
        deferred_at: float | None = None,
        last_owner_progress: float = 0.0,
        last_owner_progress_at: float | None = None,
    ) -> dict:
        now = time.time() if deferred_at is None else float(deferred_at)
        row = {
            "target_hash": str(target_hash),
            "target_index": int(target_index),
            "owner_hash": str(owner_hash),
            "owner_index": int(owner_index),
            "size": int(size),
            "basename": str(basename),
            "deferred_at": now,
            "last_owner_progress": float(last_owner_progress),
            "last_owner_progress_at": (
                now if last_owner_progress_at is None else float(last_owner_progress_at)
            ),
        }
        self._data[self._key(target_hash, target_index)] = row
        self._save()
        return dict(row)

    def update_owner_progress(
        self,
        target_hash: str,
        target_index: int | str,
        progress: float,
        now: float | None = None,
    ) -> dict | None:
        key = self._key(target_hash, target_index)
        row = self._data.get(key)
        if not isinstance(row, dict):
            return None
        prog = float(progress)
        if prog > float(row.get("last_owner_progress") or 0.0) + 1e-9:
            row["last_owner_progress"] = prog
            row["last_owner_progress_at"] = time.time() if now is None else float(now)
            self._save()
        return dict(row)

    def remove(self, target_hash: str, target_index: int | str) -> dict | None:
        row = self._data.pop(self._key(target_hash, target_index), None)
        if row is not None:
            self._save()
        return dict(row) if isinstance(row, dict) else None

    def by_size(self, size: int, *, exclude_hash: str = "") -> list[dict]:
        if size <= 0:
            return []
        return [
            dict(row)
            for row in self._data.values()
            if int(row.get("size") or 0) == size and str(row.get("target_hash") or "") != exclude_hash
        ]

    def rows(self) -> list[dict]:
        return [
            dict(r)
            for r in sorted(
                self._data.values(),
                key=lambda r: float(r.get("deferred_at") or 0),
                reverse=True,
            )
        ]


class CrossLinkService:
    """Event-driven cross-torrent linking plus the manual locate/apply flow.

    ``qbt`` is passed as a getter so interceptor rebinds are picked up
    without re-wiring. ``share_guard`` is the S8 download-only helper
    (called after a confirmed link so linked torrents never seed).
    """

    def __init__(
        self,
        store: "ConfigStore",
        qbt_getter: Callable[[], object],
        events: "EventBus | None" = None,
        *,
        hash_index_factory: Callable[[], HashIndex] | None = None,
        share_guard: Callable[[list[str]], Awaitable[None]] | None = None,
    ) -> None:
        self._store = store
        self._qbt_getter = qbt_getter
        self._events = events
        self._share_guard = share_guard
        self._hash_index_factory = hash_index_factory
        self._hash_index: HashIndex | None = None
        cfg = store.config.cross_link
        self.catalog = FileCatalog(
            store.dir / "cross-link-catalog.json", min_size_bytes=int(cfg.min_size_bytes)
        )
        self.registry = LinkRegistry(store.dir / "cross-link-registry.json")
        self.deferred = DeferredRegistry(store.dir / "cross-link-deferred.json")
        self.audit = AuditLog(store.dir / "cross-link-audit.jsonl")
        self._inflight: set[str] = set()
        # Test hooks: recheck-wait poll interval and enter grace.
        self.poll_seconds = 1.0
        self.enter_grace_seconds = _RECHECK_ENTER_GRACE

    # -- plumbing ------------------------------------------------------------

    @property
    def _qbt(self):
        return self._qbt_getter()

    @property
    def _cfg(self):
        return self._store.config.cross_link

    def _hash_db(self) -> HashIndex:
        if self._hash_index_factory is not None:
            return self._hash_index_factory()
        if self._hash_index is None:
            self._hash_index = HashIndex(self._store.dir / "file-hashes.sqlite")
        return self._hash_index

    async def _digest(self, path: Path) -> str | None:
        return await asyncio.to_thread(self._hash_db().digest_for, path)

    def _emit(self, kind: str, message: str, **data) -> None:
        if self._events is not None:
            try:
                self._events.emit(kind, message, **data)
            except Exception:  # pragma: no cover
                log.debug("event emit failed", exc_info=True)

    # -- catalog feed (called from interceptor with already-fetched files) ----

    def record_files(self, torrent_hash: str, files: list[dict], *, save_path: str = "") -> None:
        # Catalog even when linking is disabled — the Content tab uses it.
        self.catalog.record(torrent_hash, files, save_path=save_path)
        if self._cfg.enabled:
            self.catalog.save()

    def file_locations(
        self,
        torrent_hash: str,
        files: list[dict],
        *,
        save_path: str = "",
        name_lookup: Callable[[str], str] | None = None,
    ) -> list[dict]:
        """Per-file occurrences across the catalog, plus linked-registry hits."""
        self.catalog.record(torrent_hash, files, save_path=save_path)
        lookup = name_lookup or (lambda _h: "")
        out: list[dict] = []
        for position, f in enumerate(files):
            name = str(f.get("name") or "")
            size = int(f.get("size") or 0)
            idx = int(f.get("index", position) or 0)
            progress = float(f.get("progress") or 0)
            matches = self.catalog.occurrences(size=size, name=name, exclude_hash=torrent_hash)
            for m in matches:
                m["torrent_name"] = lookup(str(m.get("hash") or ""))
            linked = self.registry.is_linked(torrent_hash, idx)
            complete_elsewhere = any(m.get("complete") for m in matches)
            cross_progress = 0.0
            if matches:
                cross_progress = max(float(m.get("progress") or 0) for m in matches)
            out.append({
                "index": idx,
                "name": name,
                "size": size,
                "progress": progress,
                "linked": linked,
                "cross_progress": cross_progress,
                "complete_elsewhere": complete_elsewhere,
                "occurrences": matches,
            })
        return out

    def _target_candidates_for_size(self, size: int, *, exclude_hash: str = "") -> list[tuple[str, int]]:
        """Collect incomplete-wanted and deferred ``(target_hash, target_index)`` pairs."""
        targets: list[tuple[str, int]] = []
        seen: set[tuple[str, int]] = set()
        for t_hash, t_idx, _row in self.catalog.incomplete_wanted(size, exclude_hash=exclude_hash):
            pair = (str(t_hash), int(t_idx))
            if pair not in seen:
                seen.add(pair)
                targets.append(pair)
        for d_row in self.deferred.by_size(size, exclude_hash=exclude_hash):
            pair = (str(d_row["target_hash"]), int(d_row["target_index"]))
            if pair not in seen:
                seen.add(pair)
                targets.append(pair)
        return targets

    async def on_files_observed(
        self,
        torrent_hash: str,
        files: list[dict],
        *,
        save_path: str = "",
    ) -> list[dict]:
        """Catalog observed files and bidirectionally link any immediate matches."""
        self.record_files(torrent_hash, files, save_path=save_path)
        cfg = self._cfg
        if not cfg.enabled or not torrent_hash or not files:
            return []
        effective_save = save_path or self.catalog.save_path(torrent_hash)
        min_size = int(cfg.min_size_bytes)
        budget = max(0, int(cfg.link_budget_per_pass))
        outcomes: list[dict] = []

        # Direction 1: newly completed file inside an incomplete torrent ->
        # link into incomplete-wanted or deferred targets elsewhere.
        if effective_save:
            for f in files:
                if budget <= 0:
                    break
                size = int(f.get("size") or 0)
                if size < min_size or float(f.get("progress") or 0) < 1:
                    continue
                source_path = Path(effective_save) / str(f.get("name") or "")
                for t_hash, t_idx in self._target_candidates_for_size(size, exclude_hash=torrent_hash):
                    if budget <= 0:
                        break
                    outcome = await self.link_file(
                        target_hash=t_hash,
                        target_index=t_idx,
                        source_path=source_path,
                        source_torrent_hash=torrent_hash,
                        trigger="observed",
                    )
                    outcomes.append(outcome)
                    if outcome.get("reason") != "already_linked":
                        budget -= 1

        # Direction 2: newly observed incomplete wanted file ->
        # link from first complete catalogued source on disk.
        for position, f in enumerate(files):
            if budget <= 0:
                break
            size = int(f.get("size") or 0)
            priority = int(f.get("priority", 1) or 0)
            progress = float(f.get("progress") or 0)
            if size < min_size or priority <= 0 or progress >= 1:
                continue
            idx = int(f.get("index", position))
            if self.registry.is_linked(torrent_hash, idx):
                continue
            for s_hash, _s_idx, s_row in self.catalog.complete_sources(size, exclude_hash=torrent_hash):
                s_save = self.catalog.save_path(s_hash)
                if not s_save:
                    continue
                src_path = Path(s_save) / str(s_row.get("name") or "")
                if not src_path.is_file():
                    continue
                outcome = await self.link_file(
                    target_hash=torrent_hash,
                    target_index=idx,
                    source_path=src_path,
                    source_torrent_hash=s_hash,
                    trigger="observed",
                )
                outcomes.append(outcome)
                if outcome.get("reason") != "already_linked":
                    budget -= 1
                break

        if outcomes:
            self.catalog.save(force=True)
        return outcomes

    # -- auto path: completion events -----------------------------------------

    async def on_completed(self, hashes: list[str]) -> list[dict]:
        """Link completed files into same-size wanted-incomplete or deferred files elsewhere.

        Called from the interceptor's completion reconcile. Budgeted,
        idempotent, and never raises into the caller.
        """
        cfg = self._cfg
        if not cfg.enabled or not hashes:
            return []
        outcomes: list[dict] = []
        budget = max(0, int(cfg.link_budget_per_pass))
        try:
            for h in hashes:
                if budget <= 0:
                    break
                try:
                    rows = await self._qbt.torrents(hashes=h)
                    files = await self._qbt.files(h)
                except Exception as exc:
                    log.debug("crosslink completion fetch failed for %s: %s", h, exc)
                    continue
                if not rows or not files:
                    continue
                save_path = str(rows[0].get("save_path") or "")
                self.catalog.record(h, files, save_path=save_path)
                for f in files:
                    if budget <= 0:
                        break
                    size = int(f.get("size") or 0)
                    if size < int(cfg.min_size_bytes) or float(f.get("progress") or 0) < 1:
                        continue
                    source_path = Path(save_path) / str(f.get("name") or "")
                    for t_hash, t_idx in self._target_candidates_for_size(size, exclude_hash=h):
                        if budget <= 0:
                            break
                        outcome = await self.link_file(
                            target_hash=t_hash,
                            target_index=t_idx,
                            source_path=source_path,
                            source_torrent_hash=h,
                            trigger="completion",
                        )
                        outcomes.append(outcome)
                        if outcome.get("reason") != "already_linked":
                            budget -= 1
        except Exception:  # pragma: no cover - reconcile must never die on links
            log.warning("cross-link completion pass failed", exc_info=True)
        finally:
            self.catalog.save(force=True)
        return outcomes

    # -- periodic sweep & active-overlap coordination -------------------------

    async def _refresh_catalog_if_nonregressing(
        self,
        torrent_hash: str,
        *,
        save_path: str = "",
    ) -> None:
        try:
            files = await self._qbt.files(torrent_hash)
        except Exception:
            return
        if not files:
            return
        if self.catalog.has(torrent_hash):
            existing = self.catalog.files_for(torrent_hash)
            max_existing = max((float(r.get("progress") or 0) for r in existing.values()), default=0.0)
            max_new = max((float(f.get("progress") or 0) for f in files), default=0.0)
            if max_new + 1e-9 < max_existing:
                return
        self.catalog.record(torrent_hash, files, save_path=save_path)

    async def _release_deferred(
        self,
        target_hash: str,
        target_index: int,
        *,
        owner_hash: str,
        basename: str,
        reason: str,
    ) -> None:
        try:
            await self._qbt.set_file_priority(target_hash, [target_index], 1)
        except Exception as exc:
            log.debug("failed to restore priority on deferred %s:%s: %s", target_hash, target_index, exc)
        self.deferred.remove(target_hash, target_index)
        self.catalog.set_file_priority(target_hash, target_index, 1)
        self._emit(
            "crosslink.deferral.released",
            f"Released deferred file {basename or target_index} on {target_hash} ({reason})",
            hash=target_hash,
            file_index=target_index,
            owner_hash=owner_hash,
            reason=reason,
        )

    async def sweep(
        self,
        torrents: list[dict],
        *,
        full: bool = False,
        link_budget: int | None = None,
    ) -> dict:
        """Prune stale catalog entries, index missing torrents, reconcile
        deferred overlaps, link complete->incomplete matches, and optionally
        coordinate active downloading overlaps.
        """
        cfg = self._cfg
        if not cfg.enabled:
            return {
                "enabled": False,
                "pruned": 0,
                "indexed": 0,
                "linked": 0,
                "skipped": 0,
                "deferred": 0,
                "released": 0,
            }

        active_map = {str(t.get("hash") or ""): t for t in torrents if t.get("hash")}
        pruned = self.catalog.prune(set(active_map))
        indexed = 0
        linked = 0
        skipped = 0
        deferred = 0
        released = 0
        min_size = int(cfg.min_size_bytes)

        if link_budget is not None:
            budget = max(0, int(link_budget))
        elif full:
            budget = max(int(cfg.link_budget_per_pass), 200)
        else:
            budget = max(0, int(cfg.link_budget_per_pass))

        try:
            # 1) Index metadata torrents (size > 0) missing from catalog.
            missing = [
                (h, t)
                for h, t in active_map.items()
                if not self.catalog.has(h) and int(t.get("size") or t.get("total_size") or 0) > 0
            ]
            to_index = missing if full else missing[:100]
            indexed_hashes: set[str] = set()
            for h, t in to_index:
                try:
                    files = await self._qbt.files(h)
                except Exception:
                    continue
                if files:
                    self.catalog.record(h, files, save_path=str(t.get("save_path") or ""))
                    indexed += 1
                    indexed_hashes.add(h)

            # Keep active downloading torrents and deferred owners fresh.
            refresh_hashes: set[str] = set()
            for d_row in self.deferred.rows():
                oh = str(d_row.get("owner_hash") or "")
                if oh and oh in active_map and oh not in indexed_hashes:
                    refresh_hashes.add(oh)
            if cfg.coordinate_active_overlaps:
                for h, t in active_map.items():
                    if str(t.get("state") or "") in _ACTIVE_DOWNLOAD_STATES and h not in indexed_hashes:
                        refresh_hashes.add(h)
            for h in refresh_hashes:
                await self._refresh_catalog_if_nonregressing(
                    h, save_path=str(active_map[h].get("save_path") or "")
                )

            # 2) Reconcile deferred overlaps.
            now = time.time()
            released_this_sweep: set[tuple[str, int]] = set()
            stalled_owners: set[str] = set()
            stall_limit = max(0, int(cfg.owner_stall_seconds))
            for d_row in self.deferred.rows():
                t_hash = str(d_row.get("target_hash") or "")
                t_idx = int(d_row.get("target_index", 0))
                owner_hash = str(d_row.get("owner_hash") or "")
                owner_idx = int(d_row.get("owner_index", 0))
                basename = str(d_row.get("basename") or "")

                target_t = active_map.get(t_hash)
                if target_t is None or self.registry.is_linked(t_hash, t_idx):
                    self.deferred.remove(t_hash, t_idx)
                    continue
                t_cat_file = self.catalog.get_file(t_hash, t_idx)
                if float(target_t.get("progress") or 0) >= 1.0 or (
                    t_cat_file is not None and float(t_cat_file.get("progress") or 0) >= 1.0
                ):
                    self.deferred.remove(t_hash, t_idx)
                    continue

                owner_t = active_map.get(owner_hash)
                if owner_t is None:
                    await self._release_deferred(
                        t_hash, t_idx, owner_hash=owner_hash, basename=basename, reason="owner_missing"
                    )
                    released += 1
                    released_this_sweep.add((t_hash, t_idx))
                    continue

                owner_row = self.catalog.get_file(owner_hash, owner_idx)
                owner_prog = (
                    float(owner_row.get("progress") or 0)
                    if owner_row is not None
                    else float(owner_t.get("progress") or 0)
                )
                owner_state = str(owner_t.get("state") or "")

                if owner_prog >= 1.0:
                    owner_save = str(owner_t.get("save_path") or self.catalog.save_path(owner_hash) or "")
                    owner_name = str(owner_row.get("name") or "") if owner_row is not None else ""
                    source_path = Path(owner_save) / owner_name if owner_save and owner_name else None
                    dst_save = str(target_t.get("save_path") or self.catalog.save_path(t_hash) or "")
                    if source_path is not None and source_path.is_file():
                        src_dev = _dir_dev(source_path.parent)
                        dst_dev = _dir_dev(Path(dst_save)) if dst_save else None
                        if src_dev is not None and dst_dev is not None and src_dev != dst_dev:
                            skipped += 1
                            await self._release_deferred(
                                t_hash, t_idx, owner_hash=owner_hash, basename=basename, reason="exdev"
                            )
                            released += 1
                            released_this_sweep.add((t_hash, t_idx))
                            continue
                        if budget > 0:
                            outcome = await self.link_file(
                                target_hash=t_hash,
                                target_index=t_idx,
                                source_path=source_path,
                                source_torrent_hash=owner_hash,
                                trigger="sweep",
                            )
                            if outcome.get("ok"):
                                linked += 1
                                budget -= 1
                            elif outcome.get("reason") != "already_linked":
                                skipped += 1
                                budget -= 1
                    continue

                if owner_state in _STOPPED_STATES or owner_state in {"error", "missingFiles"}:
                    await self._release_deferred(
                        t_hash,
                        t_idx,
                        owner_hash=owner_hash,
                        basename=basename,
                        reason=f"owner_{owner_state}",
                    )
                    released += 1
                    released_this_sweep.add((t_hash, t_idx))
                    continue

                last_prog = float(d_row.get("last_owner_progress") or 0.0)
                last_prog_at = float(
                    d_row.get("last_owner_progress_at") or d_row.get("deferred_at") or now
                )
                if owner_prog > last_prog + 1e-9:
                    self.deferred.update_owner_progress(t_hash, t_idx, owner_prog, now)
                elif now - last_prog_at > stall_limit:
                    await self._release_deferred(
                        t_hash, t_idx, owner_hash=owner_hash, basename=basename, reason="owner_stalled"
                    )
                    released += 1
                    released_this_sweep.add((t_hash, t_idx))
                    stalled_owners.add(owner_hash)

            # 3) Complete-to-incomplete linking across catalog (same filesystem only).
            for size, sources in self.catalog.complete_by_size().items():
                if budget <= 0:
                    break
                if size < min_size:
                    continue
                valid_sources: list[tuple[str, Path, int]] = []
                for s_hash, _s_idx, s_row in sources:
                    s_t = active_map.get(s_hash)
                    s_save = str((s_t or {}).get("save_path") or self.catalog.save_path(s_hash) or "")
                    if not s_save:
                        continue
                    src_path = Path(s_save) / str(s_row.get("name") or "")
                    try:
                        st = os.stat(src_path)
                        dir_st = os.stat(src_path.parent)
                    except OSError:
                        continue
                    if int(st.st_size) != size:
                        continue
                    valid_sources.append((s_hash, src_path, int(dir_st.st_dev)))
                if not valid_sources:
                    continue

                for t_hash, t_idx in self._target_candidates_for_size(size):
                    if budget <= 0:
                        break
                    if t_hash not in active_map or self.registry.is_linked(t_hash, t_idx):
                        continue
                    dst_save = str(
                        active_map[t_hash].get("save_path") or self.catalog.save_path(t_hash) or ""
                    )
                    dst_dev = _dir_dev(Path(dst_save)) if dst_save else None
                    peer_sources = [s for s in valid_sources if s[0] != t_hash]
                    if not peer_sources:
                        continue
                    chosen: tuple[str, Path, int] | None = None
                    if dst_dev is not None:
                        for cand in peer_sources:
                            if cand[2] == dst_dev:
                                chosen = cand
                                break
                        if chosen is None:
                            skipped += 1
                            continue
                    else:
                        chosen = peer_sources[0]

                    outcome = await self.link_file(
                        target_hash=t_hash,
                        target_index=t_idx,
                        source_path=chosen[1],
                        source_torrent_hash=chosen[0],
                        trigger="sweep",
                    )
                    if outcome.get("ok"):
                        linked += 1
                        budget -= 1
                    elif outcome.get("reason") != "already_linked":
                        skipped += 1
                        if outcome.get("reason") != "exdev":
                            budget -= 1

            # 4) Active-overlap coordination across simultaneously downloading torrents.
            if cfg.coordinate_active_overlaps:
                groups: dict[tuple[str, int, int], list[dict]] = {}
                for h, t in active_map.items():
                    if str(t.get("state") or "") not in _ACTIVE_DOWNLOAD_STATES:
                        continue
                    if h in stalled_owners:
                        continue
                    save_path = str(t.get("save_path") or self.catalog.save_path(h) or "")
                    if not save_path:
                        continue
                    st_dev = _dir_dev(Path(save_path))
                    if st_dev is None:
                        continue
                    t_prog = float(t.get("progress") or 0)
                    qp = t.get("queue_position")
                    added_on = int(t.get("added_on") or 0)
                    for idx_str, row in self.catalog.files_for(h).items():
                        size = int(row.get("size") or 0)
                        if size < min_size:
                            continue
                        if int(row.get("priority", 1) or 0) <= 0:
                            continue
                        file_prog = float(row.get("progress") or 0)
                        if file_prog >= 1.0:
                            continue
                        basename = posixpath.basename(str(row.get("name") or "").replace("\\", "/"))
                        if not basename:
                            continue
                        idx = int(idx_str) if str(idx_str).isdigit() else 0
                        groups.setdefault((basename.lower(), size, st_dev), []).append({
                            "hash": h,
                            "index": idx,
                            "size": size,
                            "basename": basename,
                            "file_progress": file_prog,
                            "torrent_progress": t_prog,
                            "queue_position": int(qp) if qp is not None else None,
                            "added_on": added_on,
                        })

                for (_base_key, size, _dev), items in groups.items():
                    distinct_hashes = {item["hash"] for item in items}
                    if len(distinct_hashes) < 2:
                        continue
                    items.sort(key=_overlap_owner_sort_key)
                    owner = items[0]
                    for sec in items[1:]:
                        if sec["hash"] == owner["hash"]:
                            continue
                        # Never defer any file that already has progress > 0.
                        if float(sec["file_progress"]) > 0.0:
                            continue
                        pair = (sec["hash"], sec["index"])
                        if pair in released_this_sweep:
                            continue
                        if self.deferred.is_deferred(*pair) or self.registry.is_linked(*pair):
                            continue
                        try:
                            await self._qbt.set_file_priority(sec["hash"], [sec["index"]], 0)
                        except Exception as exc:
                            log.debug("failed to defer %s:%s: %s", sec["hash"], sec["index"], exc)
                            continue
                        defer_ts = time.time()
                        self.deferred.record(
                            target_hash=sec["hash"],
                            target_index=sec["index"],
                            owner_hash=owner["hash"],
                            owner_index=owner["index"],
                            size=size,
                            basename=sec["basename"],
                            deferred_at=defer_ts,
                            last_owner_progress=float(owner["file_progress"]),
                            last_owner_progress_at=defer_ts,
                        )
                        self.catalog.set_file_priority(sec["hash"], sec["index"], 0)
                        deferred += 1
                        self._emit(
                            "crosslink.overlap.deferred",
                            f"Deferred duplicate active download {sec['basename']} on {sec['hash']} to {owner['hash']}",
                            hash=sec["hash"],
                            file_index=sec["index"],
                            owner_hash=owner["hash"],
                            owner_index=owner["index"],
                            size=size,
                            basename=sec["basename"],
                        )
        finally:
            self.catalog.save(force=True)

        return {
            "pruned": pruned,
            "indexed": indexed,
            "linked": linked,
            "skipped": skipped,
            "deferred": deferred,
            "released": released,
        }

    # -- manual path: locate & link -------------------------------------------

    def _search_roots(self) -> list[str]:
        cfg = self._store.config
        return list(cfg.content_dupes.roots) or list(cfg.matcher.folders)

    async def locate_candidates(self, torrent_hash: str, *, max_per_file: int = 5) -> dict:
        """Find on-disk copies for a torrent's wanted, incomplete files.

        Searches the cross-torrent catalog and the configured storage roots.
        Size is the prefilter; complete candidates are digest-hashed (cached).
        """
        cfg = self._cfg
        rows = await self._qbt.torrents(hashes=torrent_hash)
        if not rows:
            return {"hash": torrent_hash, "candidates": [], "reason": "torrent_not_found"}
        save_path = str(rows[0].get("save_path") or "")
        files = await self._qbt.files(torrent_hash)
        self.catalog.record(torrent_hash, files, save_path=save_path)
        self.catalog.save()
        wanted = [
            f
            for f in files
            if int(f.get("priority", 1) or 0) > 0
            and float(f.get("progress") or 0) < 1
            and int(f.get("size") or 0) >= int(cfg.min_size_bytes)
        ]
        if not wanted:
            return {"hash": torrent_hash, "candidates": []}

        roots = self._search_roots()
        size_index = await asyncio.to_thread(scan_roots, roots) if roots else {}

        candidates: list[dict] = []
        for f in wanted:
            size = int(f.get("size") or 0)
            index = int(f.get("index", 0))
            expected = Path(save_path) / str(f.get("name") or "")
            expected_inode = _inode_of(expected)
            seen_paths: set[str] = set()
            found: list[dict] = []

            def _consider(path: Path, *, source: str, source_hash: str = "") -> None:
                key = str(path)
                if key in seen_paths or len(found) >= max_per_file:
                    return
                seen_paths.add(key)
                try:
                    st = path.stat()
                except OSError:
                    return
                if int(st.st_size) != size:
                    return
                if expected_inode and (int(st.st_dev), int(st.st_ino)) == expected_inode:
                    return  # already the torrent's own file
                found.append(
                    {
                        "file_index": index,
                        "torrent_file": {
                            "index": index,
                            "name": str(f.get("name") or ""),
                            "size": size,
                            "progress": float(f.get("progress") or 0),
                        },
                        "on_disk_path": key,
                        "size": size,
                        "source": source,
                        "source_hash": source_hash,
                    }
                )

            for s_hash, s_idx, s_row in self.catalog.complete_sources(size, exclude_hash=torrent_hash):
                s_save = self.catalog.save_path(s_hash)
                if not s_save:
                    continue
                _consider(Path(s_save) / str(s_row.get("name") or ""), source="torrent", source_hash=s_hash)
            for entry in size_index.get(size, []):
                _consider(entry.path, source="disk")

            for cand in found:
                digest = await self._digest(Path(cand["on_disk_path"]))
                cand["digest"] = digest or ""
                cand["digest_confirmed"] = bool(digest)
            candidates.extend(found)

        return {"hash": torrent_hash, "candidates": candidates}

    # -- the safe link flow ----------------------------------------------------

    async def link_file(
        self,
        *,
        target_hash: str,
        target_index: int,
        source_path: Path | str,
        source_torrent_hash: str = "",
        trigger: str = "manual",
    ) -> dict:
        """Hardlink a complete, hash-verified *source_path* into the target
        torrent's expected content path, with D5 write-safety throughout.

        Returns ``{"ok": bool, "reason": str, ...}``; never raises for
        per-target conditions.
        """
        key = f"{target_hash}:{target_index}"
        if key in self._inflight:
            return self._skip(target_hash, target_index, "in_flight", trigger)
        self._inflight.add(key)
        try:
            return await self._link_file_locked(
                target_hash=target_hash,
                target_index=int(target_index),
                source_path=Path(source_path),
                source_torrent_hash=source_torrent_hash,
                trigger=trigger,
            )
        finally:
            self._inflight.discard(key)

    async def _cleanup_deferred_on_failure(
        self,
        target_hash: str,
        target_index: int,
        deferred_row: dict | None,
        priority_restored: bool,
    ) -> None:
        """Restore priority=1 and drop deferral if owner is no longer active/found."""
        if deferred_row is None:
            return
        owner_hash = str(deferred_row.get("owner_hash") or "")
        owner_active = False
        if owner_hash:
            try:
                owner_rows = await self._qbt.torrents(hashes=owner_hash)
            except Exception:
                owner_rows = []
            if owner_rows:
                o = owner_rows[0]
                ostate = str(o.get("state") or "")
                oprog = float(o.get("progress") or 0)
                if oprog < 1.0 and ostate not in _STOPPED_STATES and ostate not in {"error", "missingFiles"}:
                    owner_active = True
        if not owner_active:
            if not priority_restored:
                try:
                    await self._qbt.set_file_priority(target_hash, [target_index], 1)
                except Exception:
                    log.debug("failed to restore priority on %s:%s", target_hash, target_index, exc_info=True)
            self.deferred.remove(target_hash, target_index)

    async def _link_file_locked(
        self,
        *,
        target_hash: str,
        target_index: int,
        source_path: Path,
        source_torrent_hash: str,
        trigger: str,
    ) -> dict:
        cfg = self._cfg
        if self.registry.is_linked(target_hash, target_index):
            self.deferred.remove(target_hash, target_index)
            return self._skip(target_hash, target_index, "already_linked", trigger)

        deferred_row = self.deferred.get(target_hash, target_index)
        is_deferred = deferred_row is not None

        # Target torrent + file, fresh.
        try:
            rows = await self._qbt.torrents(hashes=target_hash)
            files = await self._qbt.files(target_hash)
        except Exception as exc:
            await self._cleanup_deferred_on_failure(target_hash, target_index, deferred_row, False)
            return self._skip(target_hash, target_index, f"qbt_error:{exc}", trigger)
        if not rows:
            if is_deferred:
                self.deferred.remove(target_hash, target_index)
            return self._skip(target_hash, target_index, "torrent_not_found", trigger)
        torrent = rows[0]
        tfile = next((f for f in files if int(f.get("index", -1)) == target_index), None)
        if tfile is None:
            if is_deferred:
                self.deferred.remove(target_hash, target_index)
            return self._skip(target_hash, target_index, "file_not_found", trigger)
        priority = int(tfile.get("priority", 1) or 0)
        if priority <= 0 and not is_deferred:
            return self._skip(target_hash, target_index, "file_not_wanted", trigger)
        progress = float(tfile.get("progress") or 0)
        if progress >= 1:
            if is_deferred:
                self.deferred.remove(target_hash, target_index)
            return self._skip(target_hash, target_index, "target_complete", trigger)
        size = int(tfile.get("size") or 0)

        # Source: must be a complete, readable copy of exactly the right size.
        try:
            src_st = source_path.stat()
        except OSError:
            await self._cleanup_deferred_on_failure(target_hash, target_index, deferred_row, priority > 0)
            return self._skip(target_hash, target_index, "source_missing", trigger)
        if int(src_st.st_size) != size:
            await self._cleanup_deferred_on_failure(target_hash, target_index, deferred_row, priority > 0)
            return self._skip(target_hash, target_index, "source_size_mismatch", trigger)
        digest = await self._digest(source_path)
        if not digest:
            await self._cleanup_deferred_on_failure(target_hash, target_index, deferred_row, priority > 0)
            return self._skip(target_hash, target_index, "source_unreadable", trigger)

        save_path = str(torrent.get("save_path") or "")
        internal_name = str(tfile.get("name") or "")
        target_path = Path(save_path) / internal_name
        target_inode = _inode_of(target_path)
        if target_inode == (int(src_st.st_dev), int(src_st.st_ino)):
            self.registry.record(
                target_hash=target_hash,
                target_index=target_index,
                source_path=str(source_path),
                source_hash=source_torrent_hash,
                digest=digest,
                inode=target_inode,
                outcome="linked",
            )
            if is_deferred:
                self.deferred.remove(target_hash, target_index)
            return self._skip(target_hash, target_index, "already_linked", trigger)

        # D5 write-safety: proceed only when the target holds no verified data
        # (progress == 0, or on-disk absent/zero). Partial data is never
        # overwritten without hash proof.
        dedupe_replace = False
        disk = _disk_state(target_path)
        if disk == "data" and progress > 0:
            same = size == _size_of(target_path) and (await self._digest(target_path)) == digest
            if not same:
                await self._cleanup_deferred_on_failure(target_hash, target_index, deferred_row, priority > 0)
                return self._skip(target_hash, target_index, "target_partial", trigger)
            dedupe_replace = True
        elif disk == "data" and progress == 0:
            # Preallocated / stale bytes with zero verified progress: qBittorrent
            # owns no data here, so replacing the file is safe.
            dedupe_replace = True

        # EXDEV before touching anything: the link must stay on one filesystem.
        link_parent = target_path.parent
        try:
            link_parent.mkdir(parents=True, exist_ok=True)
            if os.stat(link_parent).st_dev != src_st.st_dev:
                await self._cleanup_deferred_on_failure(target_hash, target_index, deferred_row, priority > 0)
                return self._skip(target_hash, target_index, "exdev", trigger)
        except OSError as exc:
            await self._cleanup_deferred_on_failure(target_hash, target_index, deferred_row, priority > 0)
            return self._skip(target_hash, target_index, f"target_dir_error:{exc}", trigger)

        was_running = str(torrent.get("state") or "") not in _STOPPED_STATES

        # Stop the target: never link into a torrent that may be writing.
        try:
            await self._qbt.pause(target_hash)
        except Exception as exc:
            await self._cleanup_deferred_on_failure(target_hash, target_index, deferred_row, priority > 0)
            return self._skip(target_hash, target_index, f"stop_failed:{exc}", trigger)

        priority_restored = priority > 0
        try:
            # Un-defer while paused before rename/link/recheck so qBittorrent checks the file.
            if is_deferred and priority <= 0:
                try:
                    await self._qbt.set_file_priority(target_hash, [target_index], 1)
                    priority_restored = True
                except Exception as exc:
                    await self._cleanup_deferred_on_failure(
                        target_hash, target_index, deferred_row, priority_restored
                    )
                    return await self._abort(
                        target_hash, target_index, f"priority_failed:{exc}", trigger, was_running
                    )

            # Rename before link when the names differ, so the torrent's
            # internal path matches the linked file's name.
            if Path(internal_name).name != source_path.name:
                new_internal = posixpath.join(posixpath.dirname(internal_name), source_path.name)
                new_internal = new_internal.lstrip("/")
                try:
                    await self._qbt.rename_file(target_hash, internal_name, new_internal)
                except Exception as exc:
                    await self._cleanup_deferred_on_failure(
                        target_hash, target_index, deferred_row, priority_restored
                    )
                    return await self._abort(
                        target_hash, target_index, f"rename_failed:{exc}", trigger, was_running
                    )
                internal_name = new_internal
                target_path = Path(save_path) / internal_name
                dedupe_replace = dedupe_replace and target_path.exists()

            # Re-verify the on-disk state now that the torrent is stopped.
            disk = _disk_state(target_path)
            if disk == "data" and not dedupe_replace:
                await self._cleanup_deferred_on_failure(
                    target_hash, target_index, deferred_row, priority_restored
                )
                return await self._abort(target_hash, target_index, "target_partial", trigger, was_running)

            outcome = await asyncio.to_thread(_hardlink, source_path, target_path)
            if outcome != "ok":
                await self._cleanup_deferred_on_failure(
                    target_hash, target_index, deferred_row, priority_restored
                )
                return await self._abort(target_hash, target_index, outcome, trigger, was_running)

            # Recheck with the torrent stopped; start only on a confirmed file.
            try:
                await self._qbt.recheck(target_hash)
            except Exception as exc:
                await self._cleanup_deferred_on_failure(
                    target_hash, target_index, deferred_row, priority_restored
                )
                return await self._abort(target_hash, target_index, f"recheck_failed:{exc}", trigger, was_running)
            confirmed = await self._wait_recheck(
                target_hash, target_index, timeout=float(cfg.recheck_timeout_seconds)
            )
            if not confirmed:
                # D5: an unverified link never resumes. Leave the torrent stopped.
                await self._cleanup_deferred_on_failure(
                    target_hash, target_index, deferred_row, priority_restored
                )
                self.audit.append(
                    "crosslink_recheck_unconfirmed",
                    target_hash=target_hash,
                    target_index=target_index,
                    source=str(source_path),
                    trigger=trigger,
                )
                self._emit(
                    "crosslink.unconfirmed",
                    f"Recheck did not confirm linked file for {target_hash}; torrent left stopped",
                    hash=target_hash,
                    file_index=target_index,
                )
                return {
                    "ok": False,
                    "reason": "recheck_unconfirmed",
                    "target_hash": target_hash,
                    "target_index": target_index,
                }

            await self._qbt.resume(target_hash)
            try:
                await self._qbt.add_tags(target_hash, TAG_LINKED)
            except Exception:
                log.debug("failed to tag %s", target_hash, exc_info=True)
            if self._share_guard is not None:
                try:
                    await self._share_guard([target_hash])
                except Exception:
                    log.debug("share guard failed for %s", target_hash, exc_info=True)

            inode = _inode_of(target_path)
            self.registry.record(
                target_hash=target_hash,
                target_index=target_index,
                source_path=str(source_path),
                source_hash=source_torrent_hash,
                digest=digest,
                inode=inode,
                outcome="linked",
            )
            if is_deferred:
                self.deferred.remove(target_hash, target_index)
            self.audit.append(
                "crosslink_linked",
                target_hash=target_hash,
                target_index=target_index,
                source=str(source_path),
                target=str(target_path),
                digest=digest,
                bytes=size,
                trigger=trigger,
            )
            self._emit(
                "crosslink.linked",
                f"Linked {source_path.name} into {torrent.get('name') or target_hash}",
                hash=target_hash,
                file_index=target_index,
                source=str(source_path),
                bytes=size,
            )
            return {
                "ok": True,
                "reason": "linked",
                "target_hash": target_hash,
                "target_index": target_index,
                "target_path": str(target_path),
                "digest": digest,
                "bytes": size,
            }
        except Exception as exc:  # pragma: no cover - belt and braces
            log.warning("cross-link failed for %s: %s", target_hash, exc, exc_info=True)
            await self._cleanup_deferred_on_failure(
                target_hash, target_index, deferred_row, priority_restored
            )
            return await self._abort(target_hash, target_index, f"error:{exc}", trigger, was_running)

    async def _abort(
        self, target_hash: str, target_index: int, reason: str, trigger: str, was_running: bool
    ) -> dict:
        """Skip after the torrent was stopped: restore its running state."""
        if was_running:
            try:
                await self._qbt.resume(target_hash)
            except Exception:
                log.debug("failed to restart %s after skip", target_hash, exc_info=True)
        return self._skip(target_hash, target_index, reason, trigger)

    def _skip(self, target_hash: str, target_index: int, reason: str, trigger: str) -> dict:
        if reason not in {"already_linked", "in_flight"}:
            self.audit.append(
                "crosslink_skip",
                target_hash=target_hash,
                target_index=target_index,
                reason=reason,
                trigger=trigger,
            )
        return {
            "ok": False,
            "reason": reason,
            "target_hash": target_hash,
            "target_index": target_index,
        }

    async def _wait_recheck(self, torrent_hash: str, file_index: int, *, timeout: float) -> bool:
        """Wait for the recheck to finish, then confirm the file is complete."""
        deadline = time.monotonic() + max(1.0, timeout)
        started = time.monotonic()
        seen_checking = False
        while time.monotonic() < deadline:
            try:
                rows = await self._qbt.torrents(hashes=torrent_hash)
            except Exception:
                rows = []
            state = str(rows[0].get("state") or "") if rows else ""
            if state in _CHECKING_STATES:
                seen_checking = True
            elif seen_checking or time.monotonic() - started > self.enter_grace_seconds:
                break
            await asyncio.sleep(self.poll_seconds)
        else:
            return False
        try:
            files = await self._qbt.files(torrent_hash)
        except Exception:
            return False
        for f in files:
            if int(f.get("index", -1)) == file_index:
                return float(f.get("progress") or 0) >= 1
        return False

    # -- status ----------------------------------------------------------------

    def status(self) -> dict:
        cfg = self._cfg
        return {
            "enabled": bool(cfg.enabled),
            "min_size_bytes": int(cfg.min_size_bytes),
            "link_budget_per_pass": int(cfg.link_budget_per_pass),
            "links": self.registry.rows(),
            "deferred": self.deferred.rows(),
            "audit": self.audit.tail(50),
        }


def _overlap_owner_sort_key(item: dict) -> tuple:
    qp = item.get("queue_position")
    qp_present = 0 if qp is not None else 1
    qp_val = int(qp) if qp is not None else 10**9
    return (
        -float(item.get("file_progress") or 0),
        -float(item.get("torrent_progress") or 0),
        qp_present,
        qp_val,
        int(item.get("added_on") or 0),
        str(item.get("hash") or ""),
        int(item.get("index") or 0),
    )


def _dir_dev(path: Path) -> int | None:
    cur = path
    while True:
        try:
            return int(os.stat(cur).st_dev)
        except OSError:
            parent = cur.parent
            if parent == cur:
                return None
            cur = parent


def _inode_of(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (int(st.st_dev), int(st.st_ino))


def _size_of(path: Path) -> int:
    try:
        return int(path.stat().st_size)
    except OSError:
        return -1


def _disk_state(path: Path) -> str:
    """``absent`` | ``zero`` | ``data`` for the target's on-disk file."""
    try:
        st = path.stat()
    except OSError:
        return "absent"
    return "zero" if int(st.st_size) == 0 else "data"


def _hardlink(source: Path, target: Path) -> str:
    """Create/replace *target* as a hardlink to *source*. Returns a reason.

    Replacement is atomic (tmp link + ``os.replace``) so there is never a
    window where the target path is missing.
    """
    try:
        if target.exists():
            tmp = target.with_name(target.name + ".qbx-link-tmp")
            try:
                if tmp.exists():
                    tmp.unlink()
                os.link(source, tmp)
                os.replace(tmp, target)
            except OSError:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
                raise
        else:
            os.link(source, target)
    except OSError as exc:
        if exc.errno == errno.EXDEV:
            return "exdev"
        return f"link_failed:{exc.errno or exc}"
    return "ok"
