"""AllDebrid provider (API v4 / v4.1 + myfiles.debrid.it HTTP folder).

Docs: https://docs.alldebrid.com/  Base: https://api.alldebrid.com
Auth: ``Authorization: Bearer <apikey>``.

Rate limits (AllDebrid docs):
    12 requests/second and 600 requests/minute; HTTP 429/503 when exceeded.
    ``_AllDebridRateLimiter`` enforces conservative client-side pacing
    (default 4 req/s, 240 req/min) plus ``Retry-After`` cooldowns across both
    ``api.alldebrid.com`` and ``myfiles.debrid.it``.

Delivery strategies:
    1. **Priority method (``AllDebrid`` with ``myfiles`` mode)**:
       Resolves ready magnet files directly to already-unlocked
       ``/v4/user/history`` URLs (zero new unlocks) and to the user's
       ``https://myfiles.debrid.it/<token>/magnets/...`` HTTP folder tree.
       Never calls ``/v4/link/unlock`` so daily link-generation quotas are
       preserved.
    2. **Legacy method (``AllDebridLegacy`` / ``delivery_strategy="legacy_unlock"``)**:
       Preserves the original ``/v4/link/unlock`` URL-generation flow for
       accounts without ``myfiles_url`` or explicit fallback.
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
import html
import logging
import re
import time
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit

import httpx

from ..anonymity import scrub_magnet
from ..config import AnonymityConfig
from .base import DebridError, DebridFile, DebridProvider, DebridStatus, TorrentState

__all__ = [
    "AllDebrid",
    "AllDebridLegacy",
    "MyFilesEntry",
    "parse_myfiles_index",
    "_redact_myfiles_url",
    "_AllDebridRateLimiter",
]

log = logging.getLogger("qbx.debrid.ad")

BASE = "https://api.alldebrid.com"
_FIND_READY_LIST_TTL = 60.0
_HISTORY_CACHE_TTL = 120.0
_MYFILES_INDEX_TTL = 120.0
_MYFILES_MAX_DEPTH = 8
_RATE_LIMIT_STATUSES = frozenset({429, 503})

# Matches nginx-style directory listing lines emitted by myfiles.debrid.it:
#   <a href="file.mp4">file.mp4</a>   30-DEC-2026 10:05   123456
_INDEX_LINE_RE = re.compile(
    r'<a\s+href="([^"]+)"[^>]*>([^<]*)</a>([^\r\n]*)',
    re.IGNORECASE,
)


@dataclass(frozen=True)
class MyFilesEntry:
    name: str
    href: str
    url: str
    is_dir: bool
    size: int = 0


def _redact_myfiles_url(url: str) -> str:
    """Strip the personal token segment from a myfiles.debrid.it URL before logging."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        segs = [s for s in parts.path.split("/") if s]
        if segs:
            segs[0] = "***"
        redacted_path = "/" + "/".join(segs) + ("/" if parts.path.endswith("/") else "")
        return f"{parts.scheme}://{parts.netloc}{redacted_path}"
    except Exception:
        return "https://myfiles.debrid.it/***"


def _normalize_myfiles_base(myfiles_url: str) -> str:
    raw = (myfiles_url or "").strip()
    if not raw:
        return ""
    if not raw.endswith("/"):
        raw += "/"
    return raw


def _norm_relpath(raw: str) -> str:
    text = unquote(str(raw or "")).replace("\\", "/")
    parts = [p for p in text.split("/") if p and p != "."]
    return "/".join(parts)


def parse_myfiles_index(html_text: str, base_url: str) -> list[MyFilesEntry]:
    """Parse an AllDebrid ``myfiles.debrid.it`` HTML directory listing."""
    base = base_url if base_url.endswith("/") else base_url + "/"
    entries: list[MyFilesEntry] = []
    for match in _INDEX_LINE_RE.finditer(html_text or ""):
        href = html.unescape(match.group(1)).strip()
        if not href or href in ("../", "./", "/") or href.startswith("?"):
            continue
        is_dir = href.endswith("/")
        decoded_name = unquote(href.rstrip("/")).strip()
        if not decoded_name:
            decoded_name = html.unescape(match.group(2)).strip().rstrip("/")
        tail = (match.group(3) or "").strip()
        size = 0
        if not is_dir and tail:
            tokens = tail.split()
            if tokens and tokens[-1].isdigit():
                size = int(tokens[-1])
        entries.append(
            MyFilesEntry(
                name=decoded_name,
                href=href,
                url=urljoin(base, href),
                is_dir=is_dir,
                size=size,
            )
        )
    return entries


def match_top_level_entries(
    top_entries: list[MyFilesEntry],
    magnet_name: str,
    files: list[DebridFile],
) -> list[MyFilesEntry]:
    """Match a magnet against top-level ``magnets/`` entries."""
    wanted_name = (magnet_name or "").strip().rstrip("/")
    wanted_low = wanted_name.lower()
    stripped_prefix = re.sub(r"^(?:\[[^\]]+\]\s*)+", "", wanted_name).strip()
    stripped_low = stripped_prefix.lower()

    matched = [e for e in top_entries if e.name == wanted_name]
    if not matched and wanted_low:
        matched = [e for e in top_entries if e.name.lower() == wanted_low]
    if not matched and stripped_low and stripped_low != wanted_low:
        matched = [e for e in top_entries if e.name.lower() == stripped_low]
    if not matched and len(files) == 1:
        single_base = _norm_relpath(files[0].name).rsplit("/", 1)[-1].lower()
        matched = [e for e in top_entries if not e.is_dir and e.name.lower() == single_base]
    return matched


def _match_files_to_myfiles(
    files: list[DebridFile],
    tree: list[tuple[str, int, str]],
) -> dict[int, str]:
    """Match ``DebridFile`` entries to ``(rel_path, size, url)`` from myfiles.debrid.it."""
    norm_tree = [(_norm_relpath(rel), size, url) for rel, size, url in tree]
    by_exact: dict[str, list[tuple[str, int, str]]] = {}
    by_exact_ci: dict[str, list[tuple[str, int, str]]] = {}
    by_stripped_ci: dict[str, list[tuple[str, int, str]]] = {}
    by_base_ci: dict[str, list[tuple[str, int, str]]] = {}

    for item in norm_tree:
        rel, _, _ = item
        by_exact.setdefault(rel, []).append(item)
        rel_low = rel.lower()
        by_exact_ci.setdefault(rel_low, []).append(item)
        if "/" in rel_low:
            stripped = rel_low.split("/", 1)[1]
            by_stripped_ci.setdefault(stripped, []).append(item)
        base_low = rel_low.rsplit("/", 1)[-1]
        by_base_ci.setdefault(base_low, []).append(item)

    def _pick(candidates: list[tuple[str, int, str]], size: int) -> str | None:
        if not candidates:
            return None
        unique_urls = list(dict.fromkeys(c[2] for c in candidates if c[2]))
        if len(unique_urls) == 1:
            return unique_urls[0]
        if size:
            sized_urls = list(dict.fromkeys(c[2] for c in candidates if c[1] == size and c[2]))
            if len(sized_urls) == 1:
                return sized_urls[0]
        return None

    matched: dict[int, str] = {}
    for idx, f in enumerate(files):
        f_norm = _norm_relpath(f.name)
        f_low = f_norm.lower()
        f_stripped = f_low.split("/", 1)[1] if "/" in f_low else f_low
        f_base = f_low.rsplit("/", 1)[-1]

        url = (
            _pick(by_exact.get(f_norm, []), f.size)
            or _pick(by_exact_ci.get(f_low, []), f.size)
            or _pick(by_stripped_ci.get(f_low, []), f.size)
            or _pick(by_exact_ci.get(f_stripped, []), f.size)
            or _pick(by_stripped_ci.get(f_stripped, []), f.size)
        )
        if not url:
            suffix_hits = [
                item
                for item in norm_tree
                if item[0].lower().endswith("/" + f_low) or f_low.endswith("/" + item[0].lower())
            ]
            url = _pick(suffix_hits, f.size)
        if not url:
            url = _pick(by_base_ci.get(f_base, []), f.size)
        if url:
            matched[idx] = url
    return matched


def _state_from_code(code: int) -> TorrentState:
    """Map AllDebrid statusCode -> normalized TorrentState (0-3 processing, 4 ready, >=5 error)."""
    if code == 4:
        return TorrentState.READY
    if code == 0:
        return TorrentState.QUEUED
    if code in (1, 2, 3):
        return TorrentState.DOWNLOADING
    return TorrentState.ERROR


class _AllDebridRateLimiter:
    """Async sliding-window rate limiter + Retry-After cooldown for AllDebrid.

    AllDebrid enforces 12 req/s and 600 req/min. Default client budgets
    (4 req/s, 240 req/min) leave generous headroom so concurrent polls and
    myfiles directory lookups never trigger 429/503 throttling.
    """

    def __init__(
        self,
        *,
        max_per_second: int = 4,
        max_per_minute: int = 240,
    ) -> None:
        self._max_per_second = max(1, int(max_per_second))
        self._max_per_minute = max(self._max_per_second, int(max_per_minute))
        self._sec_window: deque[float] = deque()
        self._min_window: deque[float] = deque()
        self._cooldown_until: float = 0.0
        self._lock: asyncio.Lock | None = None

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def set_cooldown(self, seconds: float) -> None:
        wait = max(1.0, min(float(seconds), 120.0))
        until = time.monotonic() + wait
        if until > self._cooldown_until:
            self._cooldown_until = until

    async def acquire(self) -> None:
        async with self._get_lock():
            while True:
                now = time.monotonic()
                if now < self._cooldown_until:
                    await asyncio.sleep(self._cooldown_until - now)
                    continue
                while self._sec_window and now - self._sec_window[0] >= 1.0:
                    self._sec_window.popleft()
                while self._min_window and now - self._min_window[0] >= 60.0:
                    self._min_window.popleft()
                wait_for = 0.0
                if len(self._sec_window) >= self._max_per_second:
                    wait_for = max(wait_for, 1.0 - (now - self._sec_window[0]) + 0.01)
                if len(self._min_window) >= self._max_per_minute:
                    wait_for = max(wait_for, 60.0 - (now - self._min_window[0]) + 0.05)
                if wait_for > 0.0:
                    await asyncio.sleep(wait_for)
                    continue
                self._sec_window.append(now)
                self._min_window.append(now)
                return


def _retry_after_from_response(resp: httpx.Response, attempt: int) -> float:
    raw = (resp.headers.get("retry-after") or "").strip()
    if raw:
        try:
            return max(1.0, min(float(raw), 120.0))
        except ValueError:
            pass
    return min(2.0 * (2**attempt), 60.0)


class AllDebridLegacy(DebridProvider):
    """Legacy AllDebrid provider using ``/v4/link/unlock`` URL generation.

    Kept for explicit fallback or accounts without a configured
    ``myfiles.debrid.it`` HTTP folder. Prefer :class:`AllDebrid` with
    ``myfiles_url`` configured to avoid burning daily ``/v4/link/unlock`` limits.
    """

    name = "alldebrid_legacy"

    def __init__(
        self,
        api_key: str,
        anonymity: AnonymityConfig,
        *,
        rate_limiter: _AllDebridRateLimiter | None = None,
    ) -> None:
        super().__init__(api_key, anonymity)
        self._headers = {"Authorization": f"Bearer {self.api_key}"}
        self._rate_limiter = rate_limiter or _AllDebridRateLimiter()
        self._ready_list_cache: tuple[float, object] | None = None

    async def _rate_limited_request(
        self,
        method: str,
        url: str,
        *,
        label: str,
        for_download: bool = False,
        **request_kwargs: Any,
    ) -> httpx.Response:
        """Execute an HTTP request under the shared rate limiter with 429/503 backoff."""
        last_resp: httpx.Response | None = None
        for attempt in range(4):
            await self._rate_limiter.acquire()
            async with self._client(for_download=for_download) as client:
                resp = await self._request_with_retries(client, method, url, **request_kwargs)
            last_resp = resp
            if resp.status_code in _RATE_LIMIT_STATUSES:
                wait_s = _retry_after_from_response(resp, attempt)
                self._rate_limiter.set_cooldown(wait_s)
                if attempt < 3:
                    log.warning(
                        "AllDebrid %s returned %d; backing off %.1fs (attempt %d/4)",
                        label,
                        resp.status_code,
                        wait_s,
                        attempt + 1,
                    )
                    continue
            break
        assert last_resp is not None
        return last_resp

    async def _call(self, path: str, *, data: dict | None = None) -> dict:
        resp = await self._rate_limited_request(
            "POST",
            f"{BASE}{path}",
            label=path,
            headers=self._headers,
            data=data or {},
        )
        if resp.status_code >= 400:
            raise DebridError(f"AllDebrid {path} -> {resp.status_code}: {resp.text[:200]}")
        payload = resp.json()
        if payload.get("status") != "success":
            err = payload.get("error", {})
            raise DebridError(f"AllDebrid {path}: {err.get('code')} {err.get('message')}")
        return payload.get("data", {})

    async def check_key(self) -> dict:
        data = await self._call("/v4/user")
        return data.get("user", data)

    async def quota(self) -> dict:
        return await self._call("/v4/user")

    async def add_magnet(self, magnet: str) -> str:
        magnet = scrub_magnet(magnet, self.anonymity)
        data = await self._call("/v4/magnet/upload", data={"magnets[]": magnet})
        magnets = data.get("magnets", [])
        if not magnets:
            raise DebridError("AllDebrid magnet/upload returned no magnets")
        first = magnets[0]
        if "error" in first:
            raise DebridError(f"AllDebrid magnet/upload: {first['error'].get('message')}")
        self._ready_list_cache = None
        return str(first["id"])

    async def select_all(self, torrent_id: str) -> None:
        return None

    async def _build_status(self, torrent_id: str, magnet: dict) -> DebridStatus:
        code = int(magnet.get("statusCode", -1))
        state = _state_from_code(code)
        files: list[DebridFile] = []
        if state == TorrentState.READY:
            files = await self._files(torrent_id)
            await self._enrich_ready_files(magnet, files)
        size = int(magnet.get("size", 0)) or 1
        progress = 100.0 if state == TorrentState.READY else min(
            99.0, int(magnet.get("downloaded", 0)) / size * 100
        )
        return DebridStatus(
            provider=self.name,
            torrent_id=torrent_id,
            state=state,
            progress=progress,
            files=files,
            raw=magnet,
        )

    async def _enrich_ready_files(self, magnet: dict, files: list[DebridFile]) -> None:
        """Hook for subclasses to populate ``direct_url`` without calling link/unlock."""
        return None

    async def status(self, torrent_id: str) -> DebridStatus:
        data = await self._call("/v4.1/magnet/status", data={"id": torrent_id})
        magnets = data.get("magnets")
        magnet = magnets[0] if isinstance(magnets, list) else magnets
        if not magnet:
            raise DebridError("AllDebrid magnet/status: magnet not found")
        return await self._build_status(torrent_id, magnet)

    async def _cached_magnet_list(self) -> list[dict]:
        now = time.time()
        cached = self._ready_list_cache
        if cached is not None and now - cached[0] < _FIND_READY_LIST_TTL:
            data = cached[1]
        else:
            data = await self._call("/v4.1/magnet/status")
            self._ready_list_cache = (now, data)
        magnets = data.get("magnets") or [] if isinstance(data, dict) else []
        if isinstance(magnets, dict):
            magnets = [magnets]
        return [m for m in magnets if isinstance(m, dict)]

    async def find_ready(self, info_hash: str) -> DebridStatus | None:
        magnets = await self._cached_magnet_list()
        wanted = info_hash.lower()
        for magnet in magnets:
            if (
                str(magnet.get("hash") or "").lower() == wanted
                and int(magnet.get("statusCode", -1)) == 4
            ):
                return await self._build_status(str(magnet["id"]), magnet)
        return None

    async def find_any(self, info_hash: str) -> DebridStatus | None:
        magnets = await self._cached_magnet_list()
        wanted = info_hash.lower()
        for magnet in magnets:
            if str(magnet.get("hash") or "").lower() != wanted:
                continue
            code = int(magnet.get("statusCode") or 0)
            return DebridStatus(
                provider=self.name,
                torrent_id=str(magnet.get("id") or ""),
                state=_state_from_code(code),
                progress=float(magnet.get("downloaded") or magnet.get("progress") or 0),
                files=[],
                raw=magnet,
            )
        return None

    async def _files(self, torrent_id: str) -> list[DebridFile]:
        data = await self._call("/v4.1/magnet/files", data={"id[]": torrent_id})
        magnets = data.get("magnets", [])
        entry = magnets[0] if magnets else {}
        out: list[DebridFile] = []
        _flatten(entry.get("files", []), "", out)
        return out

    async def unrestrict(self, link: str) -> str:
        """Legacy URL generator via ``/v4/link/unlock`` (consumes daily unlock quota)."""
        data = await self._call("/v4/link/unlock", data={"link": link})
        if data.get("link"):
            return data["link"]
        raise DebridError(f"AllDebrid link/unlock returned no link: {data}")

    async def delete(self, torrent_id: str) -> None:
        try:
            await self._call("/v4/magnet/delete", data={"id": torrent_id})
            self._ready_list_cache = None
        except DebridError as exc:  # pragma: no cover - best effort
            log.warning("AD delete failed: %s", exc)


class AllDebrid(AllDebridLegacy):
    """Priority AllDebrid provider using ``myfiles.debrid.it`` + history reuse.

    When ``myfiles_url`` is configured (or ``delivery_strategy == "myfiles"``),
    ready magnet files are resolved to:
      1. Already-unlocked ``link_dl`` entries from ``/v4/user/history`` (cached),
      2. Direct HTTP URLs under ``https://myfiles.debrid.it/<token>/magnets/...``
         (cached directory index, scoped only to the matched magnet folder).

    This avoids ``/v4/link/unlock`` entirely so daily link-generation limits are
    not consumed by qBittorrent webseed injection or refreshes.
    """

    name = "alldebrid"

    def __init__(
        self,
        api_key: str,
        anonymity: AnonymityConfig,
        *,
        myfiles_url: str = "",
        delivery_strategy: str = "auto",
        rate_limiter: _AllDebridRateLimiter | None = None,
    ) -> None:
        super().__init__(api_key, anonymity, rate_limiter=rate_limiter)
        self.myfiles_url = _normalize_myfiles_base(myfiles_url)
        self.delivery_strategy = (delivery_strategy or "auto").strip().lower()
        self._history_map_cache: tuple[float, dict[str, str]] | None = None
        self._myfiles_dir_cache: dict[str, tuple[float, list[MyFilesEntry]]] = {}

    @classmethod
    def from_config(cls, pc: Any, anonymity: AnonymityConfig) -> "AllDebrid":
        return cls(
            pc.api_key,
            anonymity,
            myfiles_url=getattr(pc, "myfiles_url", ""),
            delivery_strategy=getattr(pc, "delivery_strategy", "auto"),
        )

    @staticmethod
    def is_quota_backoff_response(url: str, resp: httpx.Response) -> bool:
        if resp.status_code != 404:
            return False
        if "myfiles.debrid.it" not in (url or "").lower():
            return False
        return "application/json" in (resp.headers.get("content-type") or "").lower()

    @property
    def supports_myfiles(self) -> bool:
        return self.uses_myfiles

    @property
    def uses_myfiles(self) -> bool:
        if self.delivery_strategy == "legacy_unlock":
            return False
        if self.delivery_strategy == "myfiles":
            return True
        return bool(self.myfiles_url)

    async def _cached_history_map(self) -> dict[str, str]:
        """Return ``{locked_link: link_dl}`` from ``/v4/user/history`` (cached)."""
        now = time.time()
        cached = self._history_map_cache
        if cached is not None and now - cached[0] < _HISTORY_CACHE_TTL:
            return cached[1]
        mapping: dict[str, str] = {}
        try:
            data = await self._call("/v4/user/history")
            for item in data.get("links") or []:
                if not isinstance(item, dict):
                    continue
                if str(item.get("host") or "").lower() == "error":
                    continue
                src = str(item.get("link") or "").strip()
                dl = str(item.get("link_dl") or "").strip()
                if src and dl:
                    mapping[src] = dl
        except DebridError as exc:
            log.debug("AllDebrid /v4/user/history lookup failed: %s", exc)
        self._history_map_cache = (now, mapping)
        return mapping

    async def _list_myfiles_dir(self, dir_url: str) -> list[MyFilesEntry]:
        """Fetch and cache one ``myfiles.debrid.it`` HTML directory listing."""
        url = dir_url if dir_url.endswith("/") else dir_url + "/"
        now = time.time()
        cached = self._myfiles_dir_cache.get(url)
        if cached is not None and now - cached[0] < _MYFILES_INDEX_TTL:
            return cached[1]

        resp = await self._rate_limited_request(
            "GET",
            url,
            label=f"myfiles {_redact_myfiles_url(url)}",
            for_download=True,
        )
        if resp.status_code >= 400:
            raise DebridError(
                f"AllDebrid myfiles {_redact_myfiles_url(url)} -> {resp.status_code}"
            )
        entries = parse_myfiles_index(resp.text, url)
        self._myfiles_dir_cache[url] = (now, entries)
        return entries

    async def _collect_myfiles_tree(
        self,
        root_dir_url: str,
        *,
        prefix: str = "",
        depth: int = 0,
    ) -> list[tuple[str, int, str]]:
        """Recursively collect ``(rel_path, size, url)`` under one magnet folder."""
        if depth > _MYFILES_MAX_DEPTH:
            return []
        entries = await self._list_myfiles_dir(root_dir_url)
        out: list[tuple[str, int, str]] = []
        for entry in entries:
            rel = f"{prefix}{entry.name}" if prefix else entry.name
            if entry.is_dir:
                out.extend(
                    await self._collect_myfiles_tree(
                        entry.url,
                        prefix=f"{rel}/",
                        depth=depth + 1,
                    )
                )
            else:
                out.append((rel, entry.size, entry.url))
        return out

    async def _resolve_magnet_myfiles(
        self,
        magnet_name: str,
        files: list[DebridFile],
    ) -> dict[int, str]:
        """Match ``files`` indices to direct URLs inside ``myfiles.debrid.it/.../magnets/``."""
        if not self.myfiles_url or not files:
            return {}
        magnets_root = urljoin(self.myfiles_url, "magnets/")
        try:
            top_entries = await self._list_myfiles_dir(magnets_root)
        except DebridError as exc:
            log.warning("AllDebrid myfiles magnets/ listing failed: %s", exc)
            return {}

        matched_entries = match_top_level_entries(top_entries, magnet_name, files)
        if not matched_entries:
            return {}

        # Single-file magnet directly in magnets/<filename>: 0 extra requests.
        if len(files) == 1:
            direct_file = next((e for e in matched_entries if not e.is_dir), None)
            if direct_file is not None:
                return {0: direct_file.url}

        # Multi-file (or folder-wrapped) magnet: collect only the matched folder(s).
        tree: list[tuple[str, int, str]] = []
        for entry in matched_entries:
            if entry.is_dir:
                try:
                    tree.extend(await self._collect_myfiles_tree(entry.url))
                except DebridError as exc:
                    log.warning(
                        "AllDebrid myfiles folder walk failed for %s: %s",
                        _redact_myfiles_url(entry.url),
                        exc,
                    )
            else:
                tree.append((entry.name, entry.size, entry.url))
        if not tree:
            return {}

        return _match_files_to_myfiles(files, tree)

    async def _enrich_ready_files(self, magnet: dict, files: list[DebridFile]) -> None:
        if not self.uses_myfiles or not files:
            return

        # 1. Reuse already-unlocked URLs from /v4/user/history (zero new unlocks).
        history_map = await self._cached_history_map()
        missing_any = False
        for f in files:
            cached_dl = history_map.get(f.link)
            if cached_dl:
                f.direct_url = cached_dl
            else:
                missing_any = True

        # 2. Resolve remaining files from myfiles.debrid.it/magnets/ (zero /v4/link/unlock).
        if missing_any and self.myfiles_url:
            magnet_name = str(magnet.get("filename") or magnet.get("name") or "").strip()
            resolved = await self._resolve_magnet_myfiles(magnet_name, files)
            for idx, url in resolved.items():
                if not files[idx].direct_url:
                    files[idx].direct_url = url

    async def unrestrict(self, link: str) -> str:
        """Resolve a hoster link without burning /v4/link/unlock when in myfiles mode."""
        if not self.uses_myfiles:
            return await super().unrestrict(link)
        history_map = await self._cached_history_map()
        cached_dl = history_map.get(link)
        if cached_dl:
            return cached_dl
        if self.delivery_strategy == "myfiles":
            raise DebridError(
                "AllDebrid myfiles mode forbids /v4/link/unlock; "
                "configure alldebrid_legacy if link generation is required"
            )
        return await super().unrestrict(link)


def _flatten(nodes: list[dict], prefix: str, out: list[DebridFile]) -> None:
    """Flatten AllDebrid's recursive file tree (``n``/``s``/``l`` or ``n``/``e``)."""
    for node in nodes:
        name = node.get("n", "")
        if "e" in node:  # folder
            _flatten(node["e"], f"{prefix}{name}/", out)
        elif node.get("l"):  # file with a link
            out.append(
                DebridFile(name=f"{prefix}{name}", size=int(node.get("s", 0)), link=node["l"])
            )
