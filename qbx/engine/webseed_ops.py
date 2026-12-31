"""BEP 19 webseed delivery, on-demand unlock/refresh, and raw-multifile repair."""

from __future__ import annotations

import inspect
import logging
import time
from typing import Any, Awaitable, Callable

from .metadata import magnet_for as _magnet_for
from .policy import _is_debrid_url, _priority_key, _result_proxy_files
from .webseed_proxy import WebseedProxyRegistry

log = logging.getLogger("qbx.webseed_ops")


class WebseedDeliveryCoordinator:
    """Coordinates BEP 19 proxy URL registration, lazy unlock, refresh, and repair."""

    def __init__(
        self,
        store: Any,
        registry: WebseedProxyRegistry,
        *,
        qbt_getter: Callable[[], Any],
        debrid_getter: Callable[[], Any],
        snapshot_getter: Callable[[], Any],
        queueing_getter: Callable[[], bool | None],
        add_webseeds: Callable[[str, list[str]], Awaitable[None]],
        remove_webseeds: Callable[[str, list[str]], Awaitable[None]],
        record_repaired_state: Callable[[str, str], None],
        repair_tags: frozenset[str],
    ) -> None:
        self._store = store
        self.registry = registry
        self._qbt_getter = qbt_getter
        self._debrid_getter = debrid_getter
        self._snapshot_getter = snapshot_getter
        self._queueing_getter = queueing_getter
        self._add_webseeds = add_webseeds
        self._remove_webseeds = remove_webseeds
        self._record_repaired_state = record_repaired_state
        self._repair_tags = repair_tags
        self._base_url: str = ""

    def set_base_url(self, url: str) -> None:
        self._base_url = (url or "").strip().rstrip("/")

    def base_url(self) -> str:
        if self._base_url:
            return self._base_url
        srv = self._store.config.server
        return f"http://{srv.host}:{srv.port}"

    def proxy_url(self, torrent_hash: str) -> str:
        return f"{self.base_url().rstrip('/')}/bep19/{torrent_hash.lower()}/"

    async def deliver_urls(
        self,
        torrent_hash: str,
        result: Any,
        *,
        torrent_name: str = "",
    ) -> list[str]:
        files = _result_proxy_files(result)
        if not files:
            return []
        has_lazy = any(not f["url"] and f["locked_link"] for f in files)
        if self._store.config.interceptor.webseed_proxy_enabled and (
            len(files) > 1 or any("?" in f["url"] for f in files) or has_lazy
        ):
            self.registry.register(
                torrent_hash,
                files,
                provider=str(getattr(result, "provider", "") or ""),
                torrent_name=torrent_name,
            )
            return [self.proxy_url(torrent_hash)]
        return list(dict.fromkeys(f["url"] for f in files if f["url"]))

    async def unlock_file(self, info_hash: str, entry: dict) -> str | None:
        """Resolve one lazy BEP 19 file on-demand without burning quota if avoidable."""
        h = (info_hash or "").strip().lower()
        locked_link = str((entry or {}).get("locked_link") or "").strip()
        if not h or not locked_link:
            return None
        mapped = self.registry.get(h) or {}
        provider_name = str(mapped.get("provider") or "").strip().lower()
        provider = self._debrid_getter().provider(provider_name) if provider_name else None
        if provider is None:
            return None
        if getattr(provider, "supports_myfiles", False):
            refreshed = await self.refresh_hash(h)
            if refreshed:
                fname = str((entry or {}).get("name") or "")
                updated = self.registry.resolve_path(h, fname)
                if updated and updated.get("url"):
                    return str(updated["url"])
        new_url = await provider.unrestrict(locked_link)
        if not new_url:
            return None
        self.registry.update_file_url(h, str(entry.get("name") or ""), new_url)
        return new_url

    async def call_debrid_lazy(self, fn: Callable[..., Awaitable[Any]], *args: Any, **kwargs: Any) -> Any:
        try:
            sig = inspect.signature(fn)
            supports_lazy = "lazy" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            supports_lazy = False
        if supports_lazy and self._store.config.interceptor.webseed_proxy_enabled:
            kwargs["lazy"] = True
        return await fn(*args, **kwargs)

    async def refresh_hash(self, info_hash: str) -> bool:
        """Refresh upstream file mappings for a BEP 19 proxied torrent hash (lazy)."""
        h = (info_hash or "").strip().lower()
        if not h:
            return False
        snapshot = self._snapshot_getter()
        torrent = snapshot.get(h) or {}
        torrent_name = str(torrent.get("name") or "")
        debrid = self._debrid_getter()
        result = None
        refresh_existing = getattr(debrid, "refresh_existing", None)
        if callable(refresh_existing):
            try:
                result = await self.call_debrid_lazy(refresh_existing, h)
            except Exception:
                log.debug("refresh_hash refresh_existing failed for %s", h, exc_info=True)
        if result is None and torrent:
            refresh = getattr(debrid, "refresh", None)
            magnet = _magnet_for(torrent)
            if callable(refresh) and magnet:
                cfg = self._store.config.interceptor
                try:
                    result = await self.call_debrid_lazy(
                        refresh,
                        magnet,
                        h,
                        max_wait_seconds=min(int(cfg.max_wait_minutes) * 60, 60),
                        poll_seconds=cfg.poll_seconds,
                    )
                except Exception:
                    log.debug("refresh_hash refresh failed for %s", h, exc_info=True)
        files = _result_proxy_files(result)
        if not files:
            return False
        self.registry.register(
            h,
            files,
            provider=str(getattr(result, "provider", "") or ""),
            torrent_name=torrent_name,
        )
        return True

    async def repair_raw_multifile(self, torrents: list[dict]) -> dict:
        """Replace broken raw multi-file / query-string debrid webseeds with lazy BEP 19 URLs."""
        checked = repaired = cleaned = skipped = failed = 0
        details: list[dict] = []
        qbt = self._qbt_getter()
        refresh_existing = getattr(self._debrid_getter(), "refresh_existing", None)
        queueing = self._queueing_getter()

        ordered = sorted(
            [t for t in (torrents or []) if t.get("hash")],
            key=lambda t: _priority_key(t, queueing),
        )

        for t in ordered:
            h = str(t.get("hash") or "").strip()
            if not h:
                continue
            name = str(t.get("name") or h)
            tags = {s.strip() for s in (t.get("tags") or "").split(",") if s.strip()}
            size = int(t.get("size") or t.get("total_size") or 0)
            if not (tags & self._repair_tags) and size <= 0:
                skipped += 1
                continue
            checked += 1
            try:
                rows = await qbt.webseeds(h)
            except Exception as exc:
                failed += 1
                details.append({"hash": h, "name": name, "status": "failed", "reason": f"webseeds_error: {exc}"})
                continue
            urls = [
                str(r.get("url") or "").strip()
                for r in (rows or [])
                if isinstance(r, dict) and str(r.get("url") or "").strip()
            ]
            raw_debrid = [u for u in urls if _is_debrid_url(u) and "/bep19/" not in u.lower()]
            if not (len(raw_debrid) > 1 or any("?" in u for u in raw_debrid)):
                skipped += 1
                continue
            files: list[dict] = []
            provider_name = ""
            if callable(refresh_existing):
                try:
                    result = await self.call_debrid_lazy(refresh_existing, h)
                except Exception as exc:
                    result = None
                    log.debug("repair refresh_existing failed for %s: %s", h, exc)
                if result is not None:
                    provider_name = str(getattr(result, "provider", "") or "")
                    files = _result_proxy_files(result)
            if not files:
                try:
                    await self._remove_webseeds(h, raw_debrid)
                    cleaned += 1
                    details.append({"hash": h, "name": name, "status": "cleaned_broken", "removed": len(raw_debrid)})
                except Exception as exc:
                    failed += 1
                    details.append({"hash": h, "name": name, "status": "failed", "reason": f"provider_missing_remove_failed: {exc}"})
                continue
            self.registry.register(h, files, provider=provider_name, torrent_name=name)
            proxy_url = self.proxy_url(h)
            try:
                await self._remove_webseeds(h, raw_debrid)
                await self._add_webseeds(h, [proxy_url])
            except Exception as exc:
                failed += 1
                details.append({"hash": h, "name": name, "status": "failed", "reason": f"qbt_update_error: {exc}"})
                continue
            self._record_repaired_state(h, proxy_url)
            repaired += 1
            details.append(
                {
                    "hash": h,
                    "name": name,
                    "status": "repaired",
                    "removed": len(raw_debrid),
                    "proxy_url": proxy_url,
                    "files": len(files),
                }
            )
        return {
            "checked": checked,
            "repaired": repaired,
            "cleaned": cleaned,
            "skipped": skipped,
            "failed": failed,
            "details": details,
        }
