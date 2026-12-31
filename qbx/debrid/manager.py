"""Debrid manager: builds providers from config and orchestrates the flow.

The manager keeps the rest of the app provider-agnostic. It picks providers by
priority, submits a magnet, polls until the provider reports the files are
ready, then unrestricts every hoster link into direct download URLs.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

from ..config import AppConfig
from .alldebrid import AllDebrid, AllDebridLegacy
from .base import DebridError, DebridProvider, DebridStatus, TorrentState, WantedFile, matches_wanted
from .premiumize import Premiumize
from .realdebrid import RealDebrid

log = logging.getLogger("qbx.debrid")

_REGISTRY = {
    "realdebrid": RealDebrid,
    "alldebrid": AllDebrid,
    "alldebrid_legacy": AllDebridLegacy,
    "premiumize": Premiumize,
}


@dataclass
class ReadyFile:
    name: str
    size: int
    url: str  # direct, downloadable URL (empty when lazy-unlocked on demand)
    locked_link: str = ""


class DebridManager:
    """Owns provider instances and high-level resolve/unrestrict operations."""

    def __init__(self, config: AppConfig) -> None:
        self._config = config
        self._providers = self._build(config)

    def _build(self, config: AppConfig) -> list[DebridProvider]:
        providers: list[DebridProvider] = []
        for pc in sorted(config.providers, key=lambda p: p.priority):
            if not pc.enabled or not pc.api_key:
                continue
            cls = _REGISTRY.get(pc.name)
            if cls is None:
                log.warning("Unknown debrid provider: %s", pc.name)
                continue
            builder = getattr(cls, "from_config", None)
            if callable(builder):
                providers.append(builder(pc, config.anonymity))
            else:
                providers.append(cls(pc.api_key, config.anonymity))
        return providers

    def reload(self, config: AppConfig) -> None:
        """Rebuild providers after a config change."""
        self._config = config
        self._providers = self._build(config)

    @property
    def enabled(self) -> bool:
        return bool(self._providers)

    @staticmethod
    def is_quota_backoff_response(url: str, resp: object) -> bool:
        """Delegate provider quota-backoff detection across registered adapters."""
        return any(
            cls.is_quota_backoff_response(url, resp)
            for cls in _REGISTRY.values()
            if hasattr(cls, "is_quota_backoff_response")
        )

    def provider(self, name: str) -> DebridProvider | None:
        return next((p for p in self._providers if p.name == name), None)

    async def check_all(self) -> dict[str, dict]:
        """Validate every configured key; return {provider: user_info|error}."""
        out: dict[str, dict] = {}
        for p in self._providers:
            try:
                out[p.name] = {"ok": True, "user": await p.check_key()}
            except DebridError as exc:
                out[p.name] = {"ok": False, "error": str(exc)}
        return out

    def _ordered(self, prefer: str | None = None, *, fallback: bool = True) -> list[DebridProvider]:
        if not prefer:
            return list(self._providers)
        hit = [p for p in self._providers if p.name == prefer]
        if not hit:
            raise DebridError(f"provider not configured: {prefer}")
        if not fallback:
            return hit
        return hit + [p for p in self._providers if p.name != prefer]

    async def lookup_hash(self, info_hash: str) -> list[dict]:
        """Live per-provider presence for one info hash. Never add a magnet."""
        h = (info_hash or "").strip().lower()
        if not h:
            return []

        async def one(provider: DebridProvider) -> dict:
            try:
                finder = getattr(provider, "find_any", None) or provider.find_ready
                status = await finder(h)
            except DebridError as exc:
                return {
                    "provider": provider.name,
                    "present": False,
                    "state": "error",
                    "error": str(exc),
                    "progress": 0.0,
                    "torrent_id": "",
                    "filename": "",
                    "files": 0,
                }
            if status is None:
                return {
                    "provider": provider.name,
                    "present": False,
                    "state": "absent",
                    "error": "",
                    "progress": 0.0,
                    "torrent_id": "",
                    "filename": "",
                    "files": 0,
                }
            raw = status.raw if isinstance(status.raw, dict) else {}
            filename = str(
                raw.get("filename")
                or raw.get("name")
                or raw.get("filename")
                or ""
            )
            return {
                "provider": provider.name,
                "present": True,
                "state": status.state.value if hasattr(status.state, "value") else str(status.state),
                "error": "",
                "progress": float(status.progress or 0),
                "torrent_id": status.torrent_id,
                "filename": filename,
                "files": len(status.files or []),
            }

        if not self._providers:
            return []
        return list(await asyncio.gather(*(one(p) for p in self._providers)))

    async def provider_status_rows(self, info_hash: str) -> list[dict]:
        """Merge live per-provider presence with all configured providers by priority."""
        lookups = await self.lookup_hash(info_hash)
        by_name = {str(row.get("provider")): row for row in lookups}
        providers: list[dict] = []
        for pc in sorted(self._config.providers, key=lambda p: p.priority):
            row = by_name.get(pc.name) or {}
            if not pc.enabled or not pc.api_key:
                providers.append({
                    "provider": pc.name,
                    "enabled": False,
                    "present": False,
                    "state": "disabled",
                    "error": "",
                    "progress": 0.0,
                    "torrent_id": "",
                    "filename": "",
                    "files": 0,
                    "priority": pc.priority,
                    "has_key": bool(pc.api_key),
                })
                continue
            providers.append({
                "provider": pc.name,
                "enabled": True,
                "present": bool(row.get("present")),
                "state": row.get("state") or "absent",
                "error": row.get("error") or "",
                "progress": float(row.get("progress") or 0),
                "torrent_id": row.get("torrent_id") or "",
                "filename": row.get("filename") or "",
                "files": int(row.get("files") or 0),
                "priority": pc.priority,
                "has_key": True,
            })
        return providers

    async def resolve(
        self,
        magnet: str,
        *,
        max_wait_seconds: int = 3600,
        poll_seconds: int = 15,
        wanted_files: list[WantedFile] | None = None,
        prefer: str | None = None,
        fallback: bool = True,
        lazy: bool = False,
    ) -> ReadyFileResult:
        """Add a magnet to the first working provider, poll, and unrestrict.

        Tries providers in priority order; on failure falls through to the next.
        Returns direct download URLs once the provider reports READY. When
        *wanted_files* is given, providers with per-file selection fetch only
        those files, and the returned link set is narrowed to them. When *lazy*
        is True, hoster links are returned in ``locked_link`` without calling
        ``unrestrict()`` upfront.
        """
        if not self._providers:
            raise DebridError("no debrid providers configured")

        last_error: Exception | None = None
        for provider in self._ordered(prefer, fallback=fallback):
            try:
                return await self._resolve_with(
                    provider, magnet, max_wait_seconds, poll_seconds, wanted_files, lazy=lazy
                )
            except DebridError as exc:
                log.warning("provider %s failed to resolve magnet: %s", provider.name, exc)
                last_error = exc
        raise DebridError(f"all providers failed: {last_error}")

    async def refresh(
        self,
        magnet: str,
        info_hash: str,
        *,
        max_wait_seconds: int = 3600,
        poll_seconds: int = 15,
        wanted_files: list[WantedFile] | None = None,
        prefer: str | None = None,
        fallback: bool = True,
        lazy: bool = False,
    ) -> ReadyFileResult:
        """Regenerate URLs from an existing debrid torrent before adding it again."""
        if not self._providers:
            raise DebridError("no debrid providers configured")

        for provider in self._ordered(prefer, fallback=fallback):
            try:
                status = await provider.find_ready(info_hash)
                if status is not None:
                    return await self._ready_result(provider, status, wanted_files, lazy=lazy)
            except DebridError as exc:
                log.warning("provider %s existing torrent lookup failed: %s", provider.name, exc)
        return await self.resolve(
            magnet,
            max_wait_seconds=max_wait_seconds,
            poll_seconds=poll_seconds,
            wanted_files=wanted_files,
            prefer=prefer,
            fallback=fallback,
            lazy=lazy,
        )

    async def refresh_existing(
        self,
        info_hash: str,
        *,
        wanted_files: list[WantedFile] | None = None,
        prefer: str | None = None,
        fallback: bool = True,
        lazy: bool = False,
    ) -> ReadyFileResult | None:
        """Return fresh URLs if a provider already has this hash. Never add a magnet."""
        if not self._providers:
            return None
        for provider in self._ordered(prefer, fallback=fallback):
            try:
                status = await provider.find_ready(info_hash)
                if status is not None:
                    return await self._ready_result(provider, status, wanted_files, lazy=lazy)
            except DebridError as exc:
                log.warning("provider %s existing torrent lookup failed: %s", provider.name, exc)
        return None

    async def _resolve_with(
        self,
        provider: DebridProvider,
        magnet: str,
        max_wait_seconds: int,
        poll_seconds: int,
        wanted_files: list[WantedFile] | None = None,
        *,
        lazy: bool = False,
    ) -> ReadyFileResult:
        torrent_id = await provider.add_magnet(magnet)
        await provider.select_files(torrent_id, wanted_files)

        waited = 0
        status: DebridStatus | None = None
        while waited <= max_wait_seconds:
            try:
                status = await provider.status(torrent_id)
            except DebridError as exc:
                if "network error" not in str(exc).lower():
                    raise
                log.warning(
                    "transient %s status failure for %s, retrying: %s",
                    provider.name,
                    torrent_id,
                    exc,
                )
                await asyncio.sleep(poll_seconds)
                waited += poll_seconds
                continue
            if status.state == TorrentState.READY:
                break
            if status.state == TorrentState.ERROR:
                await self._delete_quiet(provider, torrent_id)
                raise DebridError(f"{provider.name}: torrent entered error state")
            await asyncio.sleep(poll_seconds)
            waited += poll_seconds

        if status is None or status.state != TorrentState.READY:
            await self._delete_quiet(provider, torrent_id)
            raise DebridError(f"{provider.name}: timed out after {max_wait_seconds}s")

        return await self._ready_result(provider, status, wanted_files, lazy=lazy)

    async def _ready_result(
        self,
        provider: DebridProvider,
        status: DebridStatus,
        wanted_files: list[WantedFile] | None = None,
        *,
        lazy: bool = False,
    ) -> ReadyFileResult:
        files = [f for f in status.files if f.direct_url or f.link]
        if wanted_files and files:
            # Providers without per-file caching (AllDebrid/Premiumize) fetch
            # everything; narrow the *returned* link set so only wanted files
            # get unrestricted and webseeded. Fall back to the full set when
            # matching fails so a naming mismatch never bricks delivery.
            narrowed = [f for f in files if matches_wanted(f.name, f.size, wanted_files)]
            if narrowed:
                files = narrowed
            else:
                log.warning(
                    "%s: wanted-file narrowing matched none of %d file(s); returning all",
                    provider.name,
                    len(files),
                )
        ready: list[ReadyFile] = []
        for f in files:
            if f.direct_url:
                # Direct URL already resolved (e.g. AllDebrid myfiles.debrid.it or
                # cached /v4/user/history) — zero /v4/link/unlock calls needed.
                ready.append(ReadyFile(name=f.name, size=f.size, url=f.direct_url, locked_link=""))
            elif lazy:
                ready.append(ReadyFile(name=f.name, size=f.size, url="", locked_link=f.link))
            else:
                url = await provider.unrestrict(f.link)
                ready.append(ReadyFile(name=f.name, size=f.size, url=url, locked_link=f.link))

        if not ready:
            raise DebridError(f"{provider.name}: no downloadable files after unrestrict")

        return ReadyFileResult(provider=provider.name, torrent_id=status.torrent_id, files=ready)

    async def cache_magnet(
        self,
        magnet: str,
        *,
        max_wait_seconds: int = 3600,
        poll_seconds: int = 15,
        round_robin: bool = False,
    ) -> ReadyFileResult:
        """Add magnet to debrid, select files, and return without downloading locally.

        Tries providers in priority order (or round-robin when enabled).
        """
        if not self._providers:
            raise DebridError("no debrid providers configured")

        providers = list(self._providers)
        if round_robin and len(providers) > 1:
            # Rotate so repeated cache-only grabs spread across accounts.
            shift = int(time.time()) % len(providers)
            providers = providers[shift:] + providers[:shift]

        last_error: Exception | None = None
        for provider in providers:
            try:
                return await self._resolve_with(
                    provider, magnet, max_wait_seconds, poll_seconds
                )
            except DebridError as exc:
                log.warning("provider %s failed cache_magnet: %s", provider.name, exc)
                last_error = exc
        raise DebridError(f"all providers failed: {last_error}")

    async def _delete_quiet(self, provider: DebridProvider, torrent_id: str) -> None:
        """Best-effort account cleanup so an error/timeout does not occupy a slot."""
        try:
            await provider.delete(torrent_id)
        except DebridError as exc:
            log.warning(
                "provider %s delete(%s) failed: %s", provider.name, torrent_id, exc
            )


@dataclass
class ReadyFileResult:
    provider: str
    torrent_id: str
    files: list[ReadyFile]
