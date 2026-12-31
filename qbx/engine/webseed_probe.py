"""Cached webseed URL lookup and concurrent HTTP liveness probing."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

from ..anonymity import httpx_kwargs

_WEBSEED_DEAD_STATUS = frozenset({404, 410})
_WEBSEED_HEALTHCHECK_CONCURRENCY = 4


class WebseedProber:
    """Owns the per-torrent webseed URL TTL cache and HEAD/Range liveness probe."""

    def __init__(self, *, concurrency: int = _WEBSEED_HEALTHCHECK_CONCURRENCY) -> None:
        self.cache: dict[str, tuple[float, list[str]]] = {}
        self._concurrency = max(1, int(concurrency))

    def invalidate(self, torrent_hash: str) -> None:
        self.cache.pop(torrent_hash, None)

    async def get_urls(self, qbt: Any, torrent_hash: str, *, ttl_seconds: int) -> set[str]:
        ttl = max(0, int(ttl_seconds))
        now = time.time()
        cached = self.cache.get(torrent_hash)
        if cached is not None and ttl and now - cached[0] < ttl:
            return set(cached[1])
        urls = {
            str(item.get("url") or "")
            for item in await qbt.webseeds(torrent_hash)
            if item.get("url")
        }
        if ttl:
            self.cache[torrent_hash] = (now, sorted(urls))
        return urls

    async def probe_urls(self, urls: list[str], anonymity: Any) -> list[dict]:
        """HEAD/GET-range each URL and return live status (never guesses)."""
        unique = list(dict.fromkeys(u for u in urls if u))
        if not unique:
            return []
        kwargs = httpx_kwargs(anonymity)
        kwargs["timeout"] = 10.0
        kwargs["follow_redirects"] = True
        limiter = asyncio.Semaphore(self._concurrency)
        async with httpx.AsyncClient(**kwargs) as client:

            async def _one(url: str) -> dict:
                started = time.time()
                async with limiter:
                    status, error, method = await self.probe_status(client, url)
                latency = int((time.time() - started) * 1000)
                ok = status is not None and 200 <= status < 400
                dead = status in _WEBSEED_DEAD_STATUS
                return {
                    "url": url,
                    "ok": ok,
                    "dead": dead,
                    "status_code": status,
                    "latency_ms": latency,
                    "method": method,
                    "error": error or "",
                }

            return list(await asyncio.gather(*(_one(u) for u in unique)))

    async def probe_status(
        self, client: httpx.AsyncClient, url: str
    ) -> tuple[int | None, str, str]:
        """Return (status_code, error, method). DNS/timeout is not a dead URL."""
        try:
            resp = await client.head(url)
            if resp.status_code in _WEBSEED_DEAD_STATUS:
                return resp.status_code, "", "HEAD"
            if 200 <= resp.status_code < 400:
                return resp.status_code, "", "HEAD"
            if resp.status_code not in (405, 501):
                return resp.status_code, "", "HEAD"
        except httpx.RequestError as exc:
            head_err = str(exc)
        else:
            head_err = ""
        try:
            stream = getattr(client, "stream", None)
            if stream is not None:
                async with client.stream(
                    "GET", url, headers={"Range": "bytes=0-0"}
                ) as resp:
                    status = resp.status_code
                    aiter = getattr(resp, "aiter_bytes", None)
                    if aiter is not None:
                        async for _chunk in resp.aiter_bytes(64):
                            break
                    return status, "", "GET"
            resp = await client.get(url, headers={"Range": "bytes=0-0"})
            return resp.status_code, "", "GET"
        except (httpx.RequestError, AttributeError) as exc:
            return None, head_err or str(exc), "GET"

    async def find_dead(self, urls: set[str], anonymity: Any) -> set[str]:
        if not urls:
            return set()
        probed = await self.probe_urls(sorted(urls), anonymity)
        return {row["url"] for row in probed if row.get("dead")}
