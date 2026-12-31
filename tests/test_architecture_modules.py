"""Direct unit tests for the deepened qbx.engine modules."""

from __future__ import annotations

import asyncio
from pathlib import Path
import time

from qbx.engine.policy import (
    _duplicate_keep_score,
    _priority_key,
    _queue_frontier,
)
from qbx.engine.state_store import TorrentStateStore
from qbx.engine.sync_snapshot import QbtSyncSnapshot


def test_policy_priority_and_frontier_ordering():
    forced = {"hash": "f", "name": "f", "state": "forcedDL", "force_start": True, "total_size": 100, "priority": 99}
    nometa = {"hash": "m", "name": "m", "state": "metaDL", "total_size": -1, "priority": 50}
    normal = {"hash": "n", "name": "n", "state": "queuedDL", "total_size": 500, "priority": 1}

    ordered = sorted([normal, nometa, forced], key=lambda t: _priority_key(t, True))
    assert [t["hash"] for t in ordered] == ["f", "m", "n"]

    frontier = _queue_frontier([normal, forced], True)
    assert frontier["source"] == "reported"
    assert frontier["position"] == 1

    hevc = {"name": "Movie.2026.1080p.HEVC.mkv", "progress": 0.0, "num_seeds": 5, "priority": 1, "added_on": 1}
    x264 = {"name": "Movie.2026.1080p.x264.mkv", "progress": 0.0, "num_seeds": 5, "priority": 1, "added_on": 1}
    assert _duplicate_keep_score(hevc, True, ["1080p hevc", "1080p x264"], True) > _duplicate_keep_score(
        x264, True, ["1080p hevc", "1080p x264"], True
    )


def test_torrent_state_store_round_trip(tmp_path: Path):
    path = tmp_path / "interceptor-state.json"
    store = TorrentStateStore(path, min_interval_seconds=60.0)
    assert store.data == {}

    store.data["abc"] = {"debrid_phase": "ready", "attempts": 1}
    store.mark_dirty()
    asyncio.run(store.flush(force=True))

    assert not store.dirty
    reloaded = TorrentStateStore(path)
    assert reloaded.data == {"abc": {"debrid_phase": "ready", "attempts": 1}}


def test_qbt_sync_snapshot_staleness_and_filtering():
    now = time.time()
    sync_ts = [now]
    events: list[str] = []
    backing = {
        "a" * 40: {"hash": "a" * 40, "name": "Alpha", "category": "movies"},
        "b" * 40: {"hash": "b" * 40, "name": "Beta", "category": "tv"},
    }
    snap = QbtSyncSnapshot(
        backing,
        last_sync_at_getter=lambda: sync_ts[0],
        max_age_seconds_getter=lambda: 60.0,
        emit=lambda kind, *args, **kwargs: events.append(kind),
    )

    assert snap.ready(now=now) is True
    assert len(snap.torrents()) == 2
    assert [t["name"] for t in snap.torrents(category="movies")] == ["Alpha"]
    assert snap.torrent_name(("a" * 40).upper()) == "Alpha"

    # Stale snapshot transitions to False and emits once.
    assert snap.ready(now=now + 120.0) is False
    assert events == ["sync.snapshot.stale"]
    assert snap.ready(now=now + 130.0) is False
    assert events == ["sync.snapshot.stale"]

    # Fresh again emits recovery event.
    assert snap.ready(now=now + 10.0) is True
    assert events == ["sync.snapshot.stale", "sync.snapshot.fresh"]


def test_debrid_manager_quota_backoff_seam():
    import httpx
    from qbx.debrid.manager import DebridManager

    quota_404 = httpx.Response(404, headers={"content-type": "application/json; charset=utf-8"}, content=b"")
    html_404 = httpx.Response(404, headers={"content-type": "text/html"}, content=b"not found")
    assert DebridManager.is_quota_backoff_response(
        "https://myfiles.debrid.it/tok/magnets/file.mp4", quota_404
    ) is True
    assert DebridManager.is_quota_backoff_response(
        "https://myfiles.debrid.it/tok/magnets/file.mp4", html_404
    ) is False
    assert DebridManager.is_quota_backoff_response(
        "https://other.example.com/file.mp4", quota_404
    ) is False


def test_webseed_prober_cache_and_invalidation():
    from qbx.engine.webseed_probe import WebseedProber

    calls = 0

    class FakeQbt:
        async def webseeds(self, h: str):
            nonlocal calls
            calls += 1
            return [{"url": "https://cdn.example/a.mp4"}]

    prober = WebseedProber()
    qbt = FakeQbt()
    assert asyncio.run(prober.get_urls(qbt, "h1", ttl_seconds=60)) == {"https://cdn.example/a.mp4"}
    assert asyncio.run(prober.get_urls(qbt, "h1", ttl_seconds=60)) == {"https://cdn.example/a.mp4"}
    assert calls == 1

    prober.invalidate("h1")
    assert asyncio.run(prober.get_urls(qbt, "h1", ttl_seconds=60)) == {"https://cdn.example/a.mp4"}
    assert calls == 2


def test_webseed_delivery_coordinator_lazy_registration(tmp_path: Path):
    from types import SimpleNamespace
    from qbx.config import ConfigStore
    from qbx.engine.webseed_ops import WebseedDeliveryCoordinator
    from qbx.engine.webseed_proxy import WebseedProxyRegistry

    store = ConfigStore(tmp_path)
    reg = WebseedProxyRegistry(tmp_path / "webseed-map.json")
    ops = WebseedDeliveryCoordinator(
        store,
        reg,
        qbt_getter=lambda: None,
        debrid_getter=lambda: None,
        snapshot_getter=lambda: {},
        queueing_getter=lambda: True,
        add_webseeds=lambda h, u: asyncio.sleep(0),
        remove_webseeds=lambda h, u: asyncio.sleep(0),
        record_repaired_state=lambda h, u: None,
        repair_tags=frozenset({"qbx-webseed"}),
    )
    ops.set_base_url("http://172.16.0.2:8485/")
    res = SimpleNamespace(
        provider="alldebrid",
        files=[SimpleNamespace(name="Movie/a.mp4", size=123, url="", locked_link="https://alldebrid.com/f/1")],
    )
    urls = asyncio.run(ops.deliver_urls("ABCDEF" * 6 + "1234", res, torrent_name="Movie"))
    assert urls == [f"http://172.16.0.2:8485/bep19/{('ABCDEF' * 6 + '1234').lower()}/"]
    assert reg.get("ABCDEF" * 6 + "1234") is not None
