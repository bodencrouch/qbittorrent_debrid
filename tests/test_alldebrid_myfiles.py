"""Tests for AllDebrid priority myfiles.debrid.it delivery, legacy fallback, and rate limiting."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from qbx.config import (
    REDACTED,
    AnonymityConfig,
    AppConfig,
    ConfigStore,
    DebridProviderConfig,
)
from qbx.debrid.alldebrid import (
    AllDebrid,
    AllDebridLegacy,
    _AllDebridRateLimiter,
    _redact_myfiles_url,
    parse_myfiles_index,
)
from qbx.debrid.base import DebridError
from qbx.debrid.manager import DebridManager
from qbx.engine.webseed_proxy import WebseedProxyRegistry, register_bep19_routes


SAMPLE_ROOT_HTML = """<html>
<head><title>Index of tok123/magnets/</title></head>
<body><pre><a href="../">../</a>
<a href="Part%207/">Part 7/</a>    30-DEC-2026 10:05    -
<a href="Movie.2026.1080p.HEVC.mkv">Movie.2026.1080p.HEVC.mkv</a>    30-DEC-2026 10:05    2147483648
</pre></body></html>"""

SAMPLE_NESTED_OUTER_HTML = """<html><body><pre><a href="../">../</a>
<a href="Part%207/">Part 7/</a>    30-DEC-2026 10:05    -
</pre></body></html>"""

SAMPLE_NESTED_INNER_HTML = """<html><body><pre><a href="../">../</a>
<a href="Sub%20Dir/">Sub Dir/</a>    30-DEC-2026 10:05    -
</pre></body></html>"""

SAMPLE_NESTED_LEAF_HTML = """<html><body><pre><a href="../">../</a>
<a href="clip%20one.mp4">clip one.mp4</a>    30-DEC-2026 10:05    5000000
<a href="clip%20two.mp4">clip two.mp4</a>    30-DEC-2026 10:05    6000000
</pre></body></html>"""


def test_parse_myfiles_index_handles_dirs_files_and_encoding():
    entries = parse_myfiles_index(SAMPLE_ROOT_HTML, "https://myfiles.debrid.it/tok123/magnets/")
    assert len(entries) == 2
    assert entries[0].name == "Part 7"
    assert entries[0].is_dir is True
    assert entries[0].url == "https://myfiles.debrid.it/tok123/magnets/Part%207/"
    assert entries[1].name == "Movie.2026.1080p.HEVC.mkv"
    assert entries[1].is_dir is False
    assert entries[1].size == 2147483648
    assert entries[1].url == "https://myfiles.debrid.it/tok123/magnets/Movie.2026.1080p.HEVC.mkv"


def test_redact_myfiles_url_hides_token():
    assert (
        _redact_myfiles_url("https://myfiles.debrid.it/secret999/magnets/Part%207/")
        == "https://myfiles.debrid.it/***/magnets/Part%207/"
    )


def test_alldebrid_myfiles_multifile_resolves_without_link_unlock(monkeypatch):
    calls: list[str] = []
    ad = AllDebrid(
        "fake-api-key",
        AnonymityConfig(enabled=False),
        myfiles_url="https://myfiles.debrid.it/tok123/",
        delivery_strategy="myfiles",
    )

    async def fake_call(path: str, *, data: dict | None = None) -> dict:
        calls.append(path)
        if path == "/v4.1/magnet/status":
            return {
                "magnets": [
                    {
                        "id": 42,
                        "hash": "a" * 40,
                        "filename": "Part 7",
                        "statusCode": 4,
                        "size": 11000000,
                    }
                ]
            }
        if path == "/v4.1/magnet/files":
            return {
                "magnets": [
                    {
                        "id": 42,
                        "files": [
                            {
                                "n": "Part 7",
                                "e": [
                                    {
                                        "n": "Sub Dir",
                                        "e": [
                                            {"n": "clip one.mp4", "s": 5000000, "l": "https://alldebrid.com/f/1"},
                                            {"n": "clip two.mp4", "s": 6000000, "l": "https://alldebrid.com/f/2"},
                                        ],
                                    }
                                ],
                            }
                        ],
                    }
                ]
            }
        if path == "/v4/user/history":
            return {
                "links": [
                    {
                        "link": "https://alldebrid.com/f/1",
                        "link_dl": "https://cdn.debrid.it/dl?file=cached1",
                        "host": "magnet",
                    },
                    {
                        "link": "https://alldebrid.com/f/2",
                        "link_dl": "",
                        "host": "error",
                    },
                ]
            }
        raise AssertionError(f"unexpected API call: {path}")

    html_by_url = {
        "https://myfiles.debrid.it/tok123/magnets/": SAMPLE_ROOT_HTML,
        "https://myfiles.debrid.it/tok123/magnets/Part%207/": SAMPLE_NESTED_OUTER_HTML,
        "https://myfiles.debrid.it/tok123/magnets/Part%207/Part%207/": SAMPLE_NESTED_INNER_HTML,
        "https://myfiles.debrid.it/tok123/magnets/Part%207/Part%207/Sub%20Dir/": SAMPLE_NESTED_LEAF_HTML,
    }

    async def fake_list_dir(url: str):
        return parse_myfiles_index(html_by_url[url], url)

    monkeypatch.setattr(ad, "_call", fake_call)
    monkeypatch.setattr(ad, "_list_myfiles_dir", fake_list_dir)

    cfg = AppConfig(
        providers=[
            DebridProviderConfig(
                name="alldebrid",
                api_key="fake-api-key",
                enabled=True,
                priority=0,
                myfiles_url="https://myfiles.debrid.it/tok123/",
                delivery_strategy="myfiles",
            )
        ]
    )
    mgr = DebridManager(cfg)
    mgr._providers = [ad]

    result = asyncio.run(mgr.refresh_existing("a" * 40, lazy=True))
    assert result is not None
    assert result.provider == "alldebrid"
    assert "/v4/link/unlock" not in calls
    by_name = {f.name: f for f in result.files}
    # File 1 reused already-unlocked /v4/user/history link_dl
    assert by_name["Part 7/Sub Dir/clip one.mp4"].url == "https://cdn.debrid.it/dl?file=cached1"
    assert by_name["Part 7/Sub Dir/clip one.mp4"].locked_link == ""
    # File 2 resolved directly via myfiles.debrid.it nested folder
    assert (
        by_name["Part 7/Sub Dir/clip two.mp4"].url
        == "https://myfiles.debrid.it/tok123/magnets/Part%207/Part%207/Sub%20Dir/clip%20two.mp4"
    )
    assert by_name["Part 7/Sub Dir/clip two.mp4"].locked_link == ""


def test_alldebrid_myfiles_strict_forbids_link_unlock(monkeypatch):
    ad = AllDebrid(
        "fake-api-key",
        AnonymityConfig(enabled=False),
        myfiles_url="https://myfiles.debrid.it/tok123/",
        delivery_strategy="myfiles",
    )

    async def fake_history():
        return {}

    monkeypatch.setattr(ad, "_cached_history_map", fake_history)
    with pytest.raises(DebridError, match="forbids /v4/link/unlock"):
        asyncio.run(ad.unrestrict("https://alldebrid.com/f/missing"))


def test_alldebrid_legacy_provider_preserves_link_unlock(monkeypatch):
    cfg = AppConfig(
        providers=[
            DebridProviderConfig(
                name="alldebrid_legacy",
                api_key="legacy-key",
                enabled=True,
                priority=10,
            )
        ]
    )
    mgr = DebridManager(cfg)
    provider = mgr.provider("alldebrid_legacy")
    assert isinstance(provider, AllDebridLegacy)

    async def fake_call(path: str, *, data: dict | None = None) -> dict:
        assert path == "/v4/link/unlock"
        return {"link": "https://cdn.debrid.it/dl?file=legacy123"}

    monkeypatch.setattr(provider, "_call", fake_call)
    url = asyncio.run(provider.unrestrict("https://alldebrid.com/f/abc"))
    assert url == "https://cdn.debrid.it/dl?file=legacy123"


def test_alldebrid_call_backs_off_on_429(monkeypatch):
    ad = AllDebridLegacy(
        "fake-key",
        AnonymityConfig(enabled=False),
        rate_limiter=_AllDebridRateLimiter(max_per_second=100, max_per_minute=1000),
    )
    attempts = 0
    cooldowns: list[float] = []

    def fake_cooldown(seconds: float) -> None:
        cooldowns.append(seconds)

    async def fake_request(client, method, url, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "3"}, text="rate limited")
        return httpx.Response(200, json={"status": "success", "data": {"user": {"username": "ok"}}})

    monkeypatch.setattr(ad._rate_limiter, "set_cooldown", fake_cooldown)
    monkeypatch.setattr(ad, "_request_with_retries", fake_request)
    res = asyncio.run(ad.check_key())
    assert res == {"username": "ok"}
    assert attempts == 2
    assert cooldowns == [3.0]


def test_config_store_encrypts_and_redacts_myfiles_url(tmp_path: Path):
    store = ConfigStore(tmp_path)
    secret_url = "https://myfiles.debrid.it/unit_test_secret_token/"
    store.update(
        {
            "providers": [
                {
                    "name": "alldebrid",
                    "api_key": "ad-key-123",
                    "enabled": True,
                    "priority": 1,
                    "myfiles_url": secret_url,
                    "delivery_strategy": "myfiles",
                },
                {
                    "name": "alldebrid_legacy",
                    "api_key": "ad-key-123",
                    "enabled": False,
                    "priority": 10,
                },
            ]
        }
    )

    raw_toml = (tmp_path / "config.toml").read_text(encoding="utf-8")
    assert "unit_test_secret_token" not in raw_toml
    assert "ad-key-123" not in raw_toml

    redacted = store.redacted()
    ad_redacted = next(p for p in redacted["providers"] if p["name"] == "alldebrid")
    assert ad_redacted["myfiles_url"] == REDACTED
    assert ad_redacted["api_key"] == REDACTED
    assert ad_redacted["delivery_strategy"] == "myfiles"

    # Reload from disk decrypts back cleanly
    reloaded = ConfigStore(tmp_path)
    ad_cfg = next(p for p in reloaded.config.providers if p.name == "alldebrid")
    assert ad_cfg.myfiles_url == secret_url
    assert ad_cfg.api_key == "ad-key-123"

    # Updating with REDACTED preserves stored secret
    reloaded.update(
        {
            "providers": [
                {
                    "name": "alldebrid",
                    "api_key": REDACTED,
                    "enabled": True,
                    "priority": 1,
                    "myfiles_url": REDACTED,
                    "delivery_strategy": "myfiles",
                }
            ]
        }
    )
    ad_after = next(p for p in reloaded.config.providers if p.name == "alldebrid")
    assert ad_after.myfiles_url == secret_url
    assert ad_after.api_key == "ad-key-123"


def test_bep19_proxy_cools_down_on_myfiles_json_404(tmp_path: Path, monkeypatch):
    reg = WebseedProxyRegistry(tmp_path / "webseed-map.json")
    info_hash = "b" * 40
    reg.register(
        info_hash,
        [
            {
                "name": "Part 7/clip.mp4",
                "size": 1024,
                "url": "https://myfiles.debrid.it/tok123/magnets/Part%207/clip.mp4",
            }
        ],
        provider="alldebrid",
        torrent_name="Part 7",
    )

    upstream_hits = 0

    async def fake_send(self, request: httpx.Request, stream: bool = False) -> httpx.Response:
        nonlocal upstream_hits
        upstream_hits += 1
        return httpx.Response(
            404,
            headers={"content-type": "application/json; charset=utf-8"},
            content=b"",
            request=request,
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", fake_send)

    app = FastAPI()
    register_bep19_routes(app, reg, refresh_cooldown_seconds=60.0)
    client = TestClient(app)

    r1 = client.get(f"/bep19/{info_hash}/Part%207/clip.mp4", headers={"Range": "bytes=0-63"})
    assert r1.status_code == 503
    assert "retry-after" in {k.lower() for k in r1.headers}
    assert upstream_hits == 1

    # Second request during cooldown must NOT hit upstream again.
    r2 = client.get(f"/bep19/{info_hash}/Part%207/clip.mp4", headers={"Range": "bytes=0-63"})
    assert r2.status_code == 503
    assert upstream_hits == 1


def test_alldebrid_myfiles_strips_bracket_tracker_prefix(monkeypatch):
    ad = AllDebrid(
        "fake-api-key",
        AnonymityConfig(enabled=False),
        myfiles_url="https://myfiles.debrid.it/tok123/",
        delivery_strategy="myfiles",
    )
    root_html = """<html><body><pre><a href="../">../</a>
<a href="Scarlett%20Johansson%20Deepfake/">Scarlett Johansson Deepfake/</a>   30-DEC-2026 10:05   -
</pre></body></html>"""
    leaf_html = """<html><body><pre><a href="../">../</a>
<a href="138173_720p.mp4">138173_720p.mp4</a>   30-DEC-2026 10:05   44000000
</pre></body></html>"""
    html_by_url = {
        "https://myfiles.debrid.it/tok123/magnets/": root_html,
        "https://myfiles.debrid.it/tok123/magnets/Scarlett%20Johansson%20Deepfake/": leaf_html,
    }

    async def fake_list_dir(url: str):
        return parse_myfiles_index(html_by_url[url], url)

    monkeypatch.setattr(ad, "_list_myfiles_dir", fake_list_dir)
    from qbx.debrid.base import DebridFile

    files = [
        DebridFile(
            name="Scarlett Johansson Deepfake/138173_720p.mp4",
            size=44000000,
            link="https://alldebrid.com/f/s1",
        )
    ]
    resolved = asyncio.run(
        ad._resolve_magnet_myfiles("[bitsearch.to] Scarlett Johansson Deepfake", files)
    )
    assert resolved == {
        0: "https://myfiles.debrid.it/tok123/magnets/Scarlett%20Johansson%20Deepfake/138173_720p.mp4"
    }
