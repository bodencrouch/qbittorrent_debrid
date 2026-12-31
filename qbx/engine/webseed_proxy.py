"""BEP 19 HTTP Webseed Proxy for multi-file and query-string debrid URLs.

libtorrent implements BEP 19 webseeding by appending ``/<torrent_name>/<file_path>``
to a webseed URL. Debrid providers such as AllDebrid serve per-file direct URLs
like ``https://*.debrid.it/dl?file=<id>`` which return 404 when a path suffix is
appended. This module maps ``/bep19/<info_hash>/<file_path>`` back to the exact
per-file upstream URL and streams bytes (including ``Range`` / ``206`` and
``HEAD``) to qBittorrent.
"""

from __future__ import annotations

import asyncio
import fcntl
import ipaddress
import json
import logging
import os
import socket
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import unquote, urlsplit

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from ..anonymity import httpx_kwargs
from ..debrid.manager import DebridManager

log = logging.getLogger("qbx.webseed_proxy")

_SIOCGIFADDR = 0x8915
_REFRESH_COOLDOWN_SECONDS = 60.0
_REFRESH_TRIGGER_STATUSES = frozenset({403, 404, 410})
_RATE_LIMIT_STATUSES = frozenset({429, 503})
_STREAM_CHUNK_BYTES = 65536
_FORWARD_REQUEST_HEADERS = ("range", "if-range")
_FORWARD_RESPONSE_HEADERS = (
    "content-length",
    "content-range",
    "accept-ranges",
    "content-type",
    "etag",
    "last-modified",
)


def _normalize_relpath(raw: str) -> str:
    """URL-unquote, normalize slashes, and strip leading slashes."""
    text = unquote(str(raw or "")).replace("\\", "/")
    parts = [part for part in text.split("/") if part and part != "."]
    return "/".join(parts)


def _normalize_file_entry(
    item: Any, *, default_unlocked_at: float = 0.0
) -> dict[str, Any] | None:
    """Normalize a mapped file entry, returning None when neither URL nor locked_link is set."""
    if not isinstance(item, dict):
        return None
    url = str(item.get("url") or "").strip()
    locked_link = str(item.get("locked_link") or "").strip()
    if not url and not locked_link:
        return None
    return {
        "name": str(item.get("name") or ""),
        "size": int(item.get("size") or 0),
        "url": url,
        "locked_link": locked_link,
        "unlocked_at": float(item.get("unlocked_at") or (default_unlocked_at if url else 0.0)),
    }


def _backoff_host_key(url: str, fallback: str) -> str:
    """Derive a host-scoped backoff key for rate-limited or quota-gated hosts."""
    try:
        host = (urlsplit(url or "").hostname or "").strip().lower()
    except Exception:
        host = ""
    return host or fallback


def _retry_after_seconds(resp: httpx.Response, default: float) -> float:
    raw = (resp.headers.get("retry-after") or "").strip()
    if raw:
        try:
            return max(5.0, min(float(raw), 300.0))
        except ValueError:
            pass
    return max(5.0, float(default))


def _retry_after_503(seconds: float) -> Response:
    """Return a clean 503 response instructing clients to back off."""
    return Response(status_code=503, headers={"Retry-After": str(int(seconds))})


class WebseedProxyRegistry:
    """Persistent info_hash -> per-file upstream URL registry."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._lock = threading.RLock()
        self._entries: dict[str, dict[str, Any]] = {}
        self._load()

    @property
    def path(self) -> Path:
        return self._path

    def _load(self) -> None:
        if not self._path.is_file():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception:
            log.debug("failed to load webseed map from %s", self._path, exc_info=True)
            return
        if not isinstance(raw, dict):
            return
        loaded: dict[str, dict[str, Any]] = {}
        for key, value in raw.items():
            if not isinstance(key, str) or not isinstance(value, dict):
                continue
            files_raw = value.get("files")
            if not isinstance(files_raw, list):
                continue
            files = [
                norm
                for item in files_raw
                if (norm := _normalize_file_entry(item)) is not None
            ]
            loaded[key.strip().lower()] = {
                "provider": str(value.get("provider") or ""),
                "torrent_name": str(value.get("torrent_name") or ""),
                "updated_at": float(value.get("updated_at") or 0.0),
                "files": files,
            }
        self._entries = loaded

    def _save_locked(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.parent / f".{self._path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        payload = json.dumps(self._entries, indent=2, sort_keys=True)
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, self._path)

    def register(
        self,
        info_hash: str,
        files: list[dict[str, Any]],
        *,
        provider: str = "",
        torrent_name: str = "",
    ) -> dict[str, Any]:
        h = (info_hash or "").strip().lower()
        if not h:
            raise ValueError("info_hash required")
        now = time.time()
        normalized_files = [
            norm
            for f in (files or [])
            if (norm := _normalize_file_entry(f, default_unlocked_at=now)) is not None
        ]
        entry: dict[str, Any] = {
            "provider": str(provider or ""),
            "torrent_name": str(torrent_name or ""),
            "updated_at": time.time(),
            "files": normalized_files,
        }
        with self._lock:
            self._entries[h] = entry
            self._save_locked()
            return dict(entry, files=[dict(item) for item in normalized_files])

    def update_file_url(self, info_hash: str, file_name: str, new_url: str) -> bool:
        """Atomically cache an on-demand unlocked URL for one mapped file."""
        h = (info_hash or "").strip().lower()
        target = str(file_name or "")
        url = str(new_url or "").strip()
        if not h or not url:
            return False
        with self._lock:
            entry = self._entries.get(h)
            if not entry:
                return False
            for item in entry.get("files") or []:
                if str(item.get("name") or "") == target:
                    item["url"] = url
                    item["unlocked_at"] = time.time()
                    entry["updated_at"] = time.time()
                    self._save_locked()
                    return True
        return False

    def get(self, info_hash: str) -> dict[str, Any] | None:
        h = (info_hash or "").strip().lower()
        if not h:
            return None
        with self._lock:
            entry = self._entries.get(h)
            if entry is None:
                return None
            return dict(entry, files=[dict(item) for item in entry.get("files") or []])

    def resolve_path(self, info_hash: str, request_path: str) -> dict[str, Any] | None:
        h = (info_hash or "").strip().lower()
        if not h:
            return None
        with self._lock:
            entry = self._entries.get(h)
            if not entry:
                return None
            files = [dict(item) for item in entry.get("files") or []]
            torrent_name = str(entry.get("torrent_name") or "")

        if not files:
            return None

        req = _normalize_relpath(request_path)
        if not req:
            return files[0] if len(files) == 1 else None

        candidates = [(item, _normalize_relpath(item.get("name") or "")) for item in files]
        torrent_prefix = _normalize_relpath(torrent_name)

        # 1. Exact normalized relative path match.
        for item, f_norm in candidates:
            if f_norm and f_norm == req:
                return item

        # 2. Strip leading <torrent_name>/ or first path segment.
        stripped_candidates: list[str] = []
        if torrent_prefix and req.startswith(torrent_prefix + "/"):
            stripped_candidates.append(req[len(torrent_prefix) + 1 :])
        if "/" in req:
            tail = req.split("/", 1)[1]
            if tail and tail not in stripped_candidates:
                stripped_candidates.append(tail)
        for stripped in stripped_candidates:
            for item, f_norm in candidates:
                if f_norm and f_norm == stripped:
                    return item

        # 3. Suffix match (either direction).
        for item, f_norm in candidates:
            if f_norm and (req.endswith("/" + f_norm) or f_norm.endswith("/" + req)):
                return item

        # 4. Case-insensitive exact, stripped-prefix, or suffix match.
        req_low = req.lower()
        stripped_low = [s.lower() for s in stripped_candidates]
        for item, f_norm in candidates:
            f_low = f_norm.lower()
            if not f_low:
                continue
            if f_low == req_low or f_low in stripped_low:
                return item
        for item, f_norm in candidates:
            f_low = f_norm.lower()
            if f_low and (req_low.endswith("/" + f_low) or f_low.endswith("/" + req_low)):
                return item

        # 5. Unique basename match.
        req_base = req.rsplit("/", 1)[-1]
        exact_base_hits = [
            item
            for item, f_norm in candidates
            if f_norm and f_norm.rsplit("/", 1)[-1] == req_base
        ]
        if len(exact_base_hits) == 1:
            return exact_base_hits[0]
        if not exact_base_hits:
            req_base_low = req_base.lower()
            ci_base_hits = [
                item
                for item, f_norm in candidates
                if f_norm and f_norm.rsplit("/", 1)[-1].lower() == req_base_low
            ]
            if len(ci_base_hits) == 1:
                return ci_base_hits[0]

        return None

    def drop(self, info_hash: str) -> bool:
        h = (info_hash or "").strip().lower()
        if not h:
            return False
        with self._lock:
            if h not in self._entries:
                return False
            del self._entries[h]
            self._save_locked()
            return True

    def status(self) -> dict[str, Any]:
        with self._lock:
            hashes = sorted(self._entries.keys())
            mapped_files = sum(
                len(entry.get("files") or []) for entry in self._entries.values()
            )
            return {
                "mapped_torrents": len(hashes),
                "mapped_files": mapped_files,
                "hashes": hashes,
            }


def _valid_ipv4(value: str) -> str | None:
    try:
        return str(ipaddress.IPv4Address(value.strip()))
    except Exception:
        return None


def interface_ipv4(interface_name: str) -> str | None:
    """Resolve the IPv4 address of a Linux network interface."""
    iface = (interface_name or "").strip()
    if not iface:
        return None

    # Primary: Linux SIOCGIFADDR ioctl (no subprocess overhead).
    encoded = iface.encode("utf-8", errors="ignore")
    if 0 < len(encoded) < 16:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            ifreq = struct.pack("256s", encoded[:15])
            res = fcntl.ioctl(sock.fileno(), _SIOCGIFADDR, ifreq)
            ip = socket.inet_ntoa(res[20:24])
            valid = _valid_ipv4(ip)
            if valid:
                return valid
        except OSError:
            pass
        finally:
            sock.close()

    # Fallback: `ip -4 -o addr show dev <iface>`.
    try:
        proc = subprocess.run(
            ["ip", "-4", "-o", "addr", "show", "dev", iface],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    for line in proc.stdout.splitlines():
        parts = line.split()
        if "inet" in parts:
            idx = parts.index("inet")
            if idx + 1 < len(parts):
                addr = parts[idx + 1].split("/", 1)[0]
                valid = _valid_ipv4(addr)
                if valid:
                    return valid
    return None


def resolve_proxy_bind(
    qbt_prefs: dict[str, Any] | None,
    *,
    default_host: str,
    default_port: int,
    proxy_port: int,
    fallback_interface: str = "",
) -> tuple[str, int, bool]:
    """Determine where the BEP 19 proxy should be reachable by qBittorrent."""
    prefs = qbt_prefs if isinstance(qbt_prefs, dict) else {}
    iface = str(
        prefs.get("current_network_interface")
        or prefs.get("network_interface")
        or ""
    ).strip()
    if not iface:
        iface = str(fallback_interface or "").strip()
    if iface and iface.lower() not in {"any", "lo", "loopback"}:
        ip = interface_ipv4(iface)
        if ip and ip != default_host:
            return (ip, int(proxy_port), True)
    return (default_host, int(default_port), False)


def _upstream_client_kwargs(anonymity_getter: Callable[[], Any] | None) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    if callable(anonymity_getter):
        try:
            anon = anonymity_getter()
            if anon is not None:
                kwargs = httpx_kwargs(anon, for_download=True)
        except Exception:
            log.debug("failed to read anonymity config for webseed proxy", exc_info=True)
    kwargs["follow_redirects"] = True
    kwargs["timeout"] = httpx.Timeout(connect=20.0, read=60.0, write=30.0, pool=30.0)
    return kwargs


def register_bep19_routes(
    app: FastAPI,
    registry: WebseedProxyRegistry | Callable[[], WebseedProxyRegistry],
    *,
    refresh_callback: Callable[[str], Awaitable[bool]] | None = None,
    unlock_callback: Callable[[str, dict[str, Any]], Awaitable[str | None]] | None = None,
    anonymity_getter: Callable[[], Any] | None = None,
    refresh_cooldown_seconds: float = _REFRESH_COOLDOWN_SECONDS,
    max_concurrent_unlocks: int = 2,
) -> None:
    """Mount unauthenticated BEP 19 proxy endpoints onto *app*."""
    refresh_locks: dict[str, asyncio.Lock] = {}
    last_refresh_at: dict[str, float] = {}
    unlock_locks: dict[tuple[str, str], asyncio.Lock] = {}
    unlock_backoff_until: dict[str, float] = {}
    upstream_backoff_until: dict[str, float] = {}
    unlock_semaphore = asyncio.Semaphore(max(1, int(max_concurrent_unlocks)))

    def _get_registry() -> WebseedProxyRegistry:
        return registry() if callable(registry) else registry

    async def _open_upstream(
        method: str,
        url: str,
        forward_headers: dict[str, str],
    ) -> tuple[httpx.AsyncClient, httpx.Response]:
        kwargs = _upstream_client_kwargs(anonymity_getter)
        client = httpx.AsyncClient(**kwargs)
        try:
            req = client.build_request(method, url, headers=forward_headers)
            resp = await client.send(req, stream=True)
            return client, resp
        except Exception:
            await client.aclose()
            raise

    async def _maybe_refresh(info_hash: str) -> None:
        if refresh_callback is None:
            return
        h = info_hash.lower()
        lock = refresh_locks.setdefault(h, asyncio.Lock())
        async with lock:
            now = time.monotonic()
            if now - last_refresh_at.get(h, -refresh_cooldown_seconds) < refresh_cooldown_seconds:
                return
            last_refresh_at[h] = now
            try:
                await refresh_callback(h)
            except Exception:
                log.warning("BEP 19 upstream refresh failed for %s", h, exc_info=True)

    async def _unlock_one(
        reg: WebseedProxyRegistry,
        info_hash: str,
        file_path: str,
        entry: dict[str, Any],
        *,
        force: bool = False,
    ) -> str | None:
        if unlock_callback is None or not entry.get("locked_link"):
            return entry.get("url") or None
        h = info_hash.lower()
        fname = str(entry.get("name") or "")
        key = (h, fname)
        lock = unlock_locks.setdefault(key, asyncio.Lock())
        async with lock:
            # Re-check registry inside lock in case a concurrent Range request unlocked it.
            latest = reg.resolve_path(h, file_path)
            if not force and latest and latest.get("url"):
                return str(latest["url"])
            now = time.monotonic()
            backoff_key = h
            if now < unlock_backoff_until.get(backoff_key, 0.0):
                return None
            async with unlock_semaphore:
                try:
                    new_url = await unlock_callback(h, latest or entry)
                except Exception as exc:
                    log.warning("BEP 19 on-demand unlock failed for %s/%s: %s", h[:8], fname, exc)
                    unlock_backoff_until[backoff_key] = time.monotonic() + refresh_cooldown_seconds
                    return None
                if not new_url:
                    unlock_backoff_until[backoff_key] = time.monotonic() + refresh_cooldown_seconds
                    return None
                reg.update_file_url(h, fname, new_url)
                return str(new_url)

    async def _resolve_retry_url(
        reg: WebseedProxyRegistry,
        info_hash: str,
        file_path: str,
        entry: dict[str, Any],
    ) -> str | None:
        if unlock_callback is not None and entry.get("locked_link"):
            retry_url = await _unlock_one(reg, info_hash, file_path, entry, force=True)
            if retry_url:
                return retry_url
        if refresh_callback is None:
            return None
        await _maybe_refresh(info_hash)
        refreshed_entry = reg.resolve_path(info_hash, file_path)
        if refreshed_entry is None:
            raise HTTPException(status_code=404, detail="mapped file not found after refresh")
        return str(refreshed_entry.get("url") or "").strip() or None

    async def _maybe_backoff_upstream(
        url: str,
        client: httpx.AsyncClient,
        upstream: httpx.Response,
        host_key: str,
    ) -> Response | None:
        if (
            upstream.status_code not in _RATE_LIMIT_STATUSES
            and not DebridManager.is_quota_backoff_response(url, upstream)
        ):
            return None
        wait_s = _retry_after_seconds(upstream, refresh_cooldown_seconds)
        upstream_backoff_until[host_key] = time.monotonic() + wait_s
        await upstream.aclose()
        await client.aclose()
        return _retry_after_503(wait_s)

    @app.api_route("/bep19/{info_hash}/{file_path:path}", methods=["GET", "HEAD"])
    async def bep19_proxy(request: Request, info_hash: str, file_path: str):
        reg = _get_registry()
        h = (info_hash or "").strip().lower()
        entry = reg.resolve_path(h, file_path)
        if entry is None:
            raise HTTPException(status_code=404, detail="mapped file not found")

        target_url = str(entry.get("url") or "").strip()
        if not target_url:
            unlocked = await _unlock_one(reg, h, file_path, entry, force=False)
            if not unlocked:
                return _retry_after_503(refresh_cooldown_seconds)
            target_url = unlocked

        # Respect active per-host rate-limit or daily-quota cooldowns so
        # qBittorrent backs off cleanly instead of hammering upstream.
        host_key = _backoff_host_key(target_url, h)
        now = time.monotonic()
        backoff_until = upstream_backoff_until.get(host_key, 0.0)
        if now < backoff_until:
            return _retry_after_503(max(5.0, backoff_until - now))

        method = request.method.upper()
        forward_headers = {
            name: request.headers[name]
            for name in _FORWARD_REQUEST_HEADERS
            if name in request.headers
        }

        try:
            client, upstream = await _open_upstream(method, target_url, forward_headers)
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"upstream request failed: {exc}") from exc

        backoff_resp = await _maybe_backoff_upstream(target_url, client, upstream, host_key)
        if backoff_resp is not None:
            return backoff_resp

        can_retry = (unlock_callback is not None and entry.get("locked_link")) or (
            refresh_callback is not None
        )
        if upstream.status_code in _REFRESH_TRIGGER_STATUSES and can_retry:
            await upstream.aclose()
            await client.aclose()
            retry_url = await _resolve_retry_url(reg, h, file_path, entry)
            if not retry_url:
                return _retry_after_503(refresh_cooldown_seconds)
            try:
                client, upstream = await _open_upstream(method, retry_url, forward_headers)
            except httpx.HTTPError as exc:
                raise HTTPException(
                    status_code=502, detail=f"upstream retry failed: {exc}"
                ) from exc
            backoff_resp = await _maybe_backoff_upstream(retry_url, client, upstream, host_key)
            if backoff_resp is not None:
                return backoff_resp

        resp_headers = {
            name: upstream.headers[name]
            for name in _FORWARD_RESPONSE_HEADERS
            if name in upstream.headers
        }

        if method == "HEAD":
            status_code = upstream.status_code
            try:
                await upstream.aclose()
            finally:
                await client.aclose()
            return Response(status_code=status_code, headers=resp_headers)

        async def _stream_body():
            try:
                async for chunk in upstream.aiter_bytes(_STREAM_CHUNK_BYTES):
                    yield chunk
            finally:
                try:
                    await upstream.aclose()
                finally:
                    await client.aclose()

        return StreamingResponse(
            _stream_body(),
            status_code=upstream.status_code,
            headers=resp_headers,
            media_type=upstream.headers.get("content-type"),
        )


class Bep19ProxyServer:
    """Dedicated uvicorn server hosting BEP 19 routes on qBittorrent's bound interface."""

    def __init__(
        self,
        bind_host: str,
        bind_port: int,
        registry: WebseedProxyRegistry,
        *,
        refresh_callback: Callable[[str], Awaitable[bool]] | None = None,
        unlock_callback: Callable[[str, dict[str, Any]], Awaitable[str | None]] | None = None,
        anonymity_getter: Callable[[], Any] | None = None,
    ) -> None:
        self.bind_host = bind_host
        self.bind_port = int(bind_port)
        self.app = FastAPI(title="qbx-bep19-proxy")
        register_bep19_routes(
            self.app,
            registry,
            refresh_callback=refresh_callback,
            unlock_callback=unlock_callback,
            anonymity_getter=anonymity_getter,
        )
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task | None = None

    @property
    def base_url(self) -> str:
        return f"http://{self.bind_host}:{self.bind_port}"

    @property
    def running(self) -> bool:
        return bool(self._task and not self._task.done())

    def start(self) -> None:
        if self.running:
            return
        config = uvicorn.Config(
            self.app,
            host=self.bind_host,
            port=self.bind_port,
            log_level="warning",
            access_log=False,
        )
        server = uvicorn.Server(config)
        # Never clobber the main application's signal handlers.
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        self._server = server
        self._task = asyncio.create_task(server.serve(), name="qbx-bep19-proxy")
        log.info("Starting dedicated BEP 19 webseed proxy on %s:%d", self.bind_host, self.bind_port)

    async def stop(self) -> None:
        task = self._task
        server = self._server
        self._task = None
        self._server = None
        if server is not None:
            server.should_exit = True
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(task, timeout=5.0)
            except asyncio.TimeoutError:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            except asyncio.CancelledError:
                pass
            except Exception:
                log.debug("BEP 19 proxy server stop raised", exc_info=True)
