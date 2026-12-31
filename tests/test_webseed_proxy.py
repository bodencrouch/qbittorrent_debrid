"""Tests for BEP 19 HTTP webseed proxy, registry, bind resolution, and repair."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from qbx.config import ConfigStore
from qbx.engine.interceptor import Interceptor, _is_debrid_url
from qbx.engine.webseed_proxy import (
    WebseedProxyRegistry,
    register_bep19_routes,
    resolve_proxy_bind,
)
from qbx.events import EventBus
from qbx.server import create_app


@dataclass
class _FakeReadyFile:
    name: str
    size: int
    url: str


@dataclass
class _FakeReadyResult:
    provider: str
    torrent_id: str
    files: list[_FakeReadyFile]


def test_registry_persistence_and_path_matching(tmp_path: Path):
    map_path = tmp_path / "webseed-map.json"
    reg = WebseedProxyRegistry(map_path)
    h = "AABBCCDD11223344556677889900AABBCCDD1122"
    reg.register(
        h,
        [
            {"name": "Season 01/Episode 01.mkv", "size": 1000, "url": "https://cdn.debrid.it/dl?file=ep1"},
            {"name": "Season 01/Subtitles/en.srt", "size": 50, "url": "https://cdn.debrid.it/dl?file=sub1"},
            {"name": "Season 02/Subtitles/en.srt", "size": 60, "url": "https://cdn.debrid.it/dl?file=sub2"},
            {"name": "Extras/Making Of.mkv", "size": 500, "url": "https://cdn.debrid.it/dl?file=extra"},
        ],
        provider="alldebrid",
        torrent_name="My Show Pack",
    )
    assert map_path.is_file()

    # Reload from disk to verify atomic persistence.
    reloaded = WebseedProxyRegistry(map_path)
    assert reloaded.status() == {
        "mapped_torrents": 1,
        "mapped_files": 4,
        "hashes": [h.lower()],
    }

    # 1. Exact normalized path (with URL encoding).
    hit = reloaded.resolve_path(h, "Season%2001/Episode%2001.mkv")
    assert hit is not None and hit["url"] == "https://cdn.debrid.it/dl?file=ep1"

    # 2. Leading <torrent_name>/ stripped (BEP 19 multi-file style).
    hit = reloaded.resolve_path(h, "My%20Show%20Pack/Season%2001/Episode%2001.mkv")
    assert hit is not None and hit["url"] == "https://cdn.debrid.it/dl?file=ep1"

    # 2b. Leading arbitrary first segment stripped.
    hit = reloaded.resolve_path(h, "DifferentRoot/Season 01/Subtitles/en.srt")
    assert hit is not None and hit["url"] == "https://cdn.debrid.it/dl?file=sub1"

    # 3. Suffix match (deeper request prefix or deeper stored path).
    hit = reloaded.resolve_path(h, "Top/Nested/Extras/Making Of.mkv")
    assert hit is not None and hit["url"] == "https://cdn.debrid.it/dl?file=extra"
    hit = reloaded.resolve_path(h, "Making Of.mkv")
    assert hit is not None and hit["url"] == "https://cdn.debrid.it/dl?file=extra"

    # 4. Case-insensitive match.
    hit = reloaded.resolve_path(h, "my show pack/season 01/episode 01.mkv")
    assert hit is not None and hit["url"] == "https://cdn.debrid.it/dl?file=ep1"

    # 5. Unique basename succeeds; ambiguous basename (`en.srt` in two seasons) returns None.
    hit = reloaded.resolve_path(h, "unrelated/Episode 01.mkv")
    assert hit is not None and hit["url"] == "https://cdn.debrid.it/dl?file=ep1"
    assert reloaded.resolve_path(h, "unrelated/en.srt") is None

    # Drop removes entry and persists.
    assert reloaded.drop(h) is True
    assert reloaded.drop(h) is False
    assert WebseedProxyRegistry(map_path).status()["mapped_torrents"] == 0


def test_resolve_proxy_bind(monkeypatch):
    monkeypatch.setattr(
        "qbx.engine.webseed_proxy.interface_ipv4",
        lambda iface: "172.16.0.2" if iface == "CloudflareWARP" else None,
    )

    assert resolve_proxy_bind(
        {"current_network_interface": "CloudflareWARP"},
        default_host="127.0.0.1",
        default_port=8484,
        proxy_port=8485,
    ) == ("172.16.0.2", 8485, True)

    assert resolve_proxy_bind(
        {"network_interface": "CloudflareWARP"},
        default_host="127.0.0.1",
        default_port=8484,
        proxy_port=8485,
    ) == ("172.16.0.2", 8485, True)

    # Same host as default -> no dedicated server needed.
    assert resolve_proxy_bind(
        {"current_network_interface": "CloudflareWARP"},
        default_host="172.16.0.2",
        default_port=8484,
        proxy_port=8485,
    ) == ("172.16.0.2", 8484, False)

    # Unset / any / lo / missing interface -> fallback to default.
    for prefs in (None, {}, {"current_network_interface": ""}, {"current_network_interface": "any"}, {"current_network_interface": "lo"}, {"current_network_interface": "nonexistent0"}):
        assert resolve_proxy_bind(
            prefs,
            default_host="127.0.0.1",
            default_port=8484,
            proxy_port=8485,
        ) == ("127.0.0.1", 8484, False)


def test_bep19_routes_head_range_streaming_and_refresh_retry(tmp_path: Path, monkeypatch):
    payload = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    reg = WebseedProxyRegistry(tmp_path / "webseed-map.json")
    h = "0123456789abcdef0123456789abcdef01234567"
    reg.register(
        h,
        [
            {"name": "Pack/clip.bin", "size": len(payload), "url": "https://cdn.debrid.it/dl?file=stale"},
        ],
        provider="alldebrid",
        torrent_name="Pack",
    )

    upstream_calls: list[tuple[str, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        rng = request.headers.get("range")
        upstream_calls.append((request.method, str(request.url), rng))
        if "file=stale" in str(request.url):
            return httpx.Response(410, content=b"gone")
        if request.method == "HEAD":
            return httpx.Response(
                200,
                headers={
                    "content-length": str(len(payload)),
                    "accept-ranges": "bytes",
                    "content-type": "application/octet-stream",
                    "etag": '"abc"',
                },
            )
        if rng == "bytes=10-19":
            chunk = payload[10:20]
            return httpx.Response(
                206,
                content=chunk,
                headers={
                    "content-length": str(len(chunk)),
                    "content-range": f"bytes 10-19/{len(payload)}",
                    "accept-ranges": "bytes",
                    "content-type": "application/octet-stream",
                    "etag": '"abc"',
                },
            )
        return httpx.Response(
            200,
            content=payload,
            headers={
                "content-length": str(len(payload)),
                "accept-ranges": "bytes",
                "content-type": "application/octet-stream",
            },
        )

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def fake_async_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr("qbx.engine.webseed_proxy.httpx.AsyncClient", fake_async_client)

    refresh_calls: list[str] = []

    async def refresh_cb(info_hash: str) -> bool:
        refresh_calls.append(info_hash)
        reg.register(
            info_hash,
            [
                {"name": "Pack/clip.bin", "size": len(payload), "url": "https://cdn.debrid.it/dl?file=fresh"},
            ],
            provider="alldebrid",
            torrent_name="Pack",
        )
        return True

    app = FastAPI()
    register_bep19_routes(app, reg, refresh_callback=refresh_cb)

    with TestClient(app) as client:
        # Unmapped path -> 404.
        assert client.get(f"/bep19/{h}/Pack/missing.bin").status_code == 404

        # First GET hits stale URL (410), refreshes via callback, retries fresh URL with Range -> 206.
        r = client.get(f"/bep19/{h}/Pack/clip.bin", headers={"Range": "bytes=10-19"})
        assert r.status_code == 206
        assert r.content == b"ABCDEFGHIJ"
        assert r.headers["content-range"] == f"bytes 10-19/{len(payload)}"
        assert r.headers["accept-ranges"] == "bytes"
        assert r.headers["etag"] == '"abc"'
        assert refresh_calls == [h]

        # HEAD returns headers and empty body without re-refreshing.
        head = client.head(f"/bep19/{h}/Pack/clip.bin")
        assert head.status_code == 200
        assert head.content == b""
        assert head.headers["content-length"] == str(len(payload))
        assert head.headers["accept-ranges"] == "bytes"
        assert refresh_calls == [h]

        # Full GET streams full body.
        full = client.get(f"/bep19/{h}/Pack/clip.bin")
        assert full.status_code == 200
        assert full.content == payload


@pytest.mark.asyncio
async def test_deliver_webseed_urls_single_vs_multifile_and_query(tmp_path: Path):
    store = ConfigStore(tmp_path)
    store.update({"server": {"host": "127.0.0.1", "port": 8484}})
    interceptor = Interceptor(store, qbt=None, debrid=None, events=EventBus())  # type: ignore[arg-type]
    interceptor.set_bep19_base_url("http://172.16.0.2:8485")
    h = "deadbeef" * 5

    # Single-file without query string -> direct passthrough (preserves legacy behavior).
    single = _FakeReadyResult(
        provider="realdebrid",
        torrent_id="1",
        files=[_FakeReadyFile(name="movie.mkv", size=100, url="https://rd.example/file.mkv")],
    )
    assert await interceptor._deliver_webseed_urls(h, single, torrent_name="movie.mkv") == [
        "https://rd.example/file.mkv"
    ]

    # Single-file WITH query string -> proxied via BEP 19.
    single_q = _FakeReadyResult(
        provider="alldebrid",
        torrent_id="2",
        files=[_FakeReadyFile(name="movie.mkv", size=100, url="https://cdn.debrid.it/dl?file=abc")],
    )
    urls = await interceptor._deliver_webseed_urls(h, single_q, torrent_name="movie.mkv")
    assert urls == [f"http://172.16.0.2:8485/bep19/{h}/"]
    assert _is_debrid_url(urls[0]) is True

    # Multi-file without query strings -> proxied via BEP 19.
    multi = _FakeReadyResult(
        provider="alldebrid",
        torrent_id="3",
        files=[
            _FakeReadyFile(name="a.mkv", size=10, url="https://cdn.example/a.mkv"),
            _FakeReadyFile(name="b.mkv", size=20, url="https://cdn.example/b.mkv"),
        ],
    )
    urls_multi = await interceptor._deliver_webseed_urls(h, multi, torrent_name="Pack")
    assert urls_multi == [f"http://172.16.0.2:8485/bep19/{h}/"]
    assert interceptor.webseed_proxy.resolve_path(h, "Pack/b.mkv")["url"] == "https://cdn.example/b.mkv"

    # Disabled proxy -> raw URLs returned.
    store.update({"interceptor": {"webseed_proxy_enabled": False}})
    assert await interceptor._deliver_webseed_urls(h, multi, torrent_name="Pack") == [
        "https://cdn.example/a.mkv",
        "https://cdn.example/b.mkv",
    ]


@pytest.mark.asyncio
async def test_repair_raw_multifile_webseeds(tmp_path: Path):
    store = ConfigStore(tmp_path)
    h_broken = "1111111111111111111111111111111111111111"
    h_clean = "2222222222222222222222222222222222222222"
    h_already = "3333333333333333333333333333333333333333"

    class FakeQbt:
        def __init__(self) -> None:
            self.removed: list[tuple[str, list[str]]] = []
            self.added: list[tuple[str, list[str]]] = []

        async def webseeds(self, h: str):
            if h == h_broken:
                return [
                    {"url": "https://cdn1.debrid.it/dl?file=1"},
                    {"url": "https://cdn1.debrid.it/dl?file=2"},
                ]
            if h == h_clean:
                return [{"url": "https://download.real-debrid.com/d/ABC/movie.mkv"}]
            if h == h_already:
                return [{"url": f"http://172.16.0.2:8485/bep19/{h_already}/"}]
            return []

        async def remove_webseeds(self, h: str, urls: list[str]):
            self.removed.append((h, list(urls)))

        async def add_webseeds(self, h: str, urls: list[str]):
            self.added.append((h, list(urls)))

    class FakeDebrid:
        async def refresh_existing(self, h: str):
            if h == h_broken:
                return _FakeReadyResult(
                    provider="alldebrid",
                    torrent_id="ad1",
                    files=[
                        _FakeReadyFile(name="Pack/f1.mkv", size=100, url="https://cdn2.debrid.it/dl?file=new1"),
                        _FakeReadyFile(name="Pack/f2.mkv", size=200, url="https://cdn2.debrid.it/dl?file=new2"),
                    ],
                )
            return None

    qbt = FakeQbt()
    interceptor = Interceptor(store, qbt, FakeDebrid(), EventBus())  # type: ignore[arg-type]
    interceptor.set_bep19_base_url("http://172.16.0.2:8485")

    report = await interceptor.repair_raw_multifile_webseeds(
        [
            {"hash": h_broken, "name": "Pack", "tags": "qbx-webseed", "size": 300},
            {"hash": h_clean, "name": "Single", "tags": "qbx-webseed", "size": 100},
            {"hash": h_already, "name": "Already", "tags": "qbx-webseed", "size": 100},
        ]
    )

    assert report["checked"] == 3
    assert report["repaired"] == 1
    assert report["skipped"] == 2
    assert report["failed"] == 0
    assert qbt.removed == [
        (h_broken, ["https://cdn1.debrid.it/dl?file=1", "https://cdn1.debrid.it/dl?file=2"])
    ]
    assert qbt.added == [(h_broken, [f"http://172.16.0.2:8485/bep19/{h_broken}/"])]
    assert interceptor.webseed_proxy.resolve_path(h_broken, "Pack/f2.mkv")["url"] == "https://cdn2.debrid.it/dl?file=new2"


def test_server_webseed_proxy_status_and_repair_endpoints(tmp_path: Path):
    store = ConfigStore(tmp_path)
    store.update({
        "configured": True,
        "server": {"host": "127.0.0.1", "port": 8484, "api_token": "secret-tok"},
        "interceptor": {"enabled": False, "manage_without_debrid": False},
    })
    app = create_app(store)
    with TestClient(app) as client:
        state = client.app.state.qbx
        # /bep19/... does NOT require api_token (libtorrent sends no Bearer token).
        assert client.get("/bep19/0000000000000000000000000000000000000000/a.mkv").status_code == 404

        # Status endpoint requires token and returns proxy metadata.
        assert client.get("/api/webseed-proxy/status").status_code == 401
        status = client.get(
            "/api/webseed-proxy/status",
            headers={"x-api-token": "secret-tok"},
        ).json()
        assert status["enabled"] is True
        assert status["base_url"] == "http://127.0.0.1:8484"
        assert status["dedicated_server"] is False
        assert status["mapped_torrents"] == 0

        # Repair endpoint delegates to interceptor.repair_raw_multifile_webseeds.
        async def fake_torrents(**kwargs):
            return []

        state.qbt.torrents = fake_torrents  # type: ignore[method-assign]
        rep = client.post(
            "/api/webseed-proxy/repair",
            headers={"x-api-token": "secret-tok"},
        ).json()
        assert rep == {"checked": 0, "repaired": 0, "cleaned": 0, "skipped": 0, "failed": 0, "details": []}


def test_resolve_proxy_bind_uses_configured_fallback_interface_when_prefs_none(monkeypatch):
    monkeypatch.setattr(
        "qbx.engine.webseed_proxy.interface_ipv4",
        lambda iface: "172.16.0.2" if iface == "CloudflareWARP" else None,
    )
    # When qBittorrent preferences timed out (None), configured fallback_interface wins.
    assert resolve_proxy_bind(
        None,
        default_host="127.0.0.1",
        default_port=8484,
        proxy_port=8485,
        fallback_interface="CloudflareWARP",
    ) == ("172.16.0.2", 8485, True)

    # Explicit qbt_prefs interface still takes precedence over fallback_interface.
    monkeypatch.setattr(
        "qbx.engine.webseed_proxy.interface_ipv4",
        lambda iface: "10.0.0.5" if iface == "wg0" else "172.16.0.2",
    )
    assert resolve_proxy_bind(
        {"current_network_interface": "wg0"},
        default_host="127.0.0.1",
        default_port=8484,
        proxy_port=8485,
        fallback_interface="CloudflareWARP",
    ) == ("10.0.0.5", 8485, True)


def test_config_webseed_proxy_interface_defaults_empty_and_persists(tmp_path: Path):
    store = ConfigStore(tmp_path)
    assert store.config.interceptor.webseed_proxy_interface == ""
    store.update({"interceptor": {"webseed_proxy_interface": "CloudflareWARP"}})
    reloaded = ConfigStore(tmp_path)
    assert reloaded.config.interceptor.webseed_proxy_interface == "CloudflareWARP"


def test_bep19_lazy_unlock_caches_and_backs_off(tmp_path: Path, monkeypatch):
    import httpx
    from qbx.engine.webseed_proxy import WebseedProxyRegistry, register_bep19_routes
    from fastapi import FastAPI

    h = "a" * 40
    reg = WebseedProxyRegistry(tmp_path / "webseed-map.json")
    reg.register(
        h,
        [
            {"name": "Pack/f1.mp4", "size": 5, "url": "", "locked_link": "https://alldebrid.com/f/1"},
            {"name": "Pack/f2.mp4", "size": 5, "url": "", "locked_link": "https://alldebrid.com/f/2"},
        ],
        provider="alldebrid",
        torrent_name="Pack",
    )
    unlock_calls: list[str] = []
    fail_mode = {"fail": False}

    async def fake_unlock(info_hash: str, entry: dict):
        unlock_calls.append(entry["locked_link"])
        if fail_mode["fail"]:
            raise RuntimeError("MAX_DAILY_DOWNLOAD")
        return "https://cdn.example/f1"

    class FakeResp:
        status_code = 200
        headers = {"content-length": "5", "accept-ranges": "bytes", "content-type": "video/mp4"}

        async def aiter_bytes(self, n):
            yield b"hello"

        async def aclose(self):
            pass

    class FakeClient:
        def __init__(self, **kw):
            pass

        def build_request(self, method, url, headers=None):
            return (method, url, headers)

        async def send(self, req, stream=True):
            return FakeResp()

        async def aclose(self):
            pass

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    app = FastAPI()
    register_bep19_routes(app, reg, unlock_callback=fake_unlock, refresh_cooldown_seconds=60.0)
    with TestClient(app) as client:
        # First GET unlocks ONLY f1.mp4, never f2.mp4.
        r1 = client.get(f"/bep19/{h}/Pack/f1.mp4")
        assert r1.status_code == 200
        assert r1.content == b"hello"
        assert unlock_calls == ["https://alldebrid.com/f/1"]

        # Second GET reuses cached unlocked URL (0 extra unlocks).
        r2 = client.get(f"/bep19/{h}/Pack/f1.mp4")
        assert r2.status_code == 200
        assert len(unlock_calls) == 1

        # Provider error on f2.mp4 returns 503 with Retry-After and sets backoff.
        fail_mode["fail"] = True
        r3 = client.get(f"/bep19/{h}/Pack/f2.mp4")
        assert r3.status_code == 503
        assert r3.headers.get("retry-after") == "60"
        assert len(unlock_calls) == 2

        # Immediate retry hits backoff and does NOT hammer provider.
        r4 = client.get(f"/bep19/{h}/Pack/f2.mp4")
        assert r4.status_code == 503
        assert len(unlock_calls) == 2


async def test_debrid_manager_lazy_skips_unrestrict():
    from qbx.debrid.base import DebridFile, DebridStatus, TorrentState
    from qbx.debrid.manager import DebridManager

    class NoUnlockProvider:
        name = "alldebrid"
        unrestrict_called = 0

        async def find_ready(self, info_hash: str):
            return DebridStatus(
                provider="alldebrid",
                torrent_id="1",
                state=TorrentState.READY,
                progress=100.0,
                files=[
                    DebridFile(name="a.mp4", size=10, link="https://alldebrid.com/f/a"),
                    DebridFile(name="b.mp4", size=20, link="https://alldebrid.com/f/b"),
                ],
                raw={},
            )

        async def unrestrict(self, link: str):
            self.unrestrict_called += 1
            return "https://direct/" + link

    mgr = DebridManager.__new__(DebridManager)
    prov = NoUnlockProvider()
    mgr._providers = [prov]
    res = await mgr.refresh_existing("abc", lazy=True)
    assert res is not None
    assert prov.unrestrict_called == 0
    assert res.files[0].url == ""
    assert res.files[0].locked_link == "https://alldebrid.com/f/a"
    assert res.files[1].locked_link == "https://alldebrid.com/f/b"


async def test_process_torrents_runs_periodic_webseed_repair_once_per_window(tmp_path: Path):
    from tests.test_interceptor import FakeDebrid, FakeQbt

    store = ConfigStore(tmp_path)
    store.update({
        "configured": True,
        "interceptor": {"enabled": True, "webseed_proxy_enabled": True},
        "cross_link": {"enabled": False},
        "duplicates": {"enabled": False},
    })
    qbt = FakeQbt([])
    interceptor = Interceptor(store, qbt, FakeDebrid())
    calls: list[int] = []

    async def fake_repair(torrents):
        calls.append(len(torrents))
        return {"checked": 0, "repaired": 0, "cleaned": 0, "skipped": 0, "failed": 0, "details": []}

    interceptor.repair_raw_multifile_webseeds = fake_repair  # type: ignore[method-assign]
    await interceptor._process_torrents([], completion_source="scan")
    assert len(calls) == 1
    # Within 30m window -> skipped
    await interceptor._process_torrents([], completion_source="scan")
    assert len(calls) == 1
    # After 30m window -> runs again
    interceptor._last_webseed_repair_at -= 1801.0
    await interceptor._process_torrents([], completion_source="scan")
    assert len(calls) == 2
