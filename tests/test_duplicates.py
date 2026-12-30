"""Title-similarity dedup must not block parallel swarms by default."""

from __future__ import annotations

import time

from qbx.config import ConfigStore
from qbx.engine.interceptor import Interceptor, TAG_DUPLICATE
from qbx.events import EventBus

from tests.test_interceptor import FakeDebrid, FakeQbt, torrent


async def test_duplicates_tag_only_does_not_pause(tmp_path):
    now = int(time.time())
    store = ConfigStore(tmp_path)
    store.update({
        "duplicates": {"enabled": True, "action": "tag", "min_title_similarity": 0.9},
        "providers": [{"name": "alldebrid", "api_key": "key"}],
    })
    qbt = FakeQbt([
        torrent("keep", "Example Movie 1080p.mkv", progress=0.8, last_activity=now - 7200),
        torrent("dupe", "Example Movie 720p.mkv", progress=0.1, last_activity=now - 7200),
    ])
    interceptor = Interceptor(store, qbt, FakeDebrid(enabled=False))

    await interceptor._manage_duplicates(qbt._torrents)

    assert ("pause", ["dupe"]) not in qbt.calls
    assert ("add_tags", ["dupe"], TAG_DUPLICATE) in qbt.calls
    assert interceptor._duplicates_suppress_debrid() is False


async def test_tagged_duplicate_still_eligible_for_debrid(tmp_path):
    now = int(time.time())
    store = ConfigStore(tmp_path)
    store.update({
        "duplicates": {"enabled": True, "action": "tag"},
        "providers": [{"name": "alldebrid", "api_key": "key"}],
        "interceptor": {
            "stalled_min_minutes": 30,
            "stall_after_seconds": 3600,
            "min_stalled_seeds": 0,
            "reannounce_before_debrid": False,
        },
    })
    t = torrent("dupe", "Example Movie 720p.mkv", last_activity=now - 7200)
    t["tags"] = TAG_DUPLICATE
    ok, reason = Interceptor(
        store, FakeQbt([t]), FakeDebrid(), EventBus()
    )._candidate_reason(t, time.time(), duplicate_hashes=set())
    assert ok is True
    assert reason == "stalled long enough with weak availability"


async def test_disabled_duplicates_clears_stale_tag_and_resumes(tmp_path):
    store = ConfigStore(tmp_path)
    store.update({"duplicates": {"enabled": False}})
    qbt = FakeQbt([
        torrent("a", "Movie A", state="pausedDL", tags=TAG_DUPLICATE),
    ])
    events = EventBus()
    interceptor = Interceptor(store, qbt, FakeDebrid(enabled=False), events)
    interceptor._sync_torrents = {t["hash"]: dict(t) for t in qbt._torrents}

    await interceptor._manage_duplicates(qbt._torrents)

    assert ("remove_tags", ["a"], TAG_DUPLICATE) in qbt.calls
    assert ("resume", ["a"]) in qbt.calls
    assert any(e["kind"] == "duplicates.cleared" for e in events.history)


def test_default_quality_order_and_cross_link_config_defaults():
    from qbx.config import CrossLinkConfig, DEFAULT_QUALITY_ORDER

    assert DEFAULT_QUALITY_ORDER == [
        "1080p hevc",
        "1080p x264",
        "720p",
        "2160p",
        "vr",
        "other",
    ]
    cfg = CrossLinkConfig()
    assert cfg.sweep_interval_seconds == 300
    assert cfg.coordinate_active_overlaps is True
    assert cfg.owner_stall_seconds == 900
    assert cfg.link_budget_per_pass == 5


def test_quality_rank_smart_codec_and_resolution_ordering():
    from qbx.config import DEFAULT_QUALITY_ORDER
    from qbx.engine.interceptor import _quality_rank

    custom_order = ["1080p hevc", "1080p x264", "1080p", "720p", "2160p", "480p"]
    assert (
        _quality_rank({"name": "Film.2024.1080p.x265.mkv"}, custom_order)
        < _quality_rank({"name": "Film.2024.1080p.H264.mkv"}, custom_order)
        < _quality_rank({"name": "Film.2024.1080p.WEB-DL.mkv"}, custom_order)
        < _quality_rank({"name": "Film.2024.720p.BluRay.mkv"}, custom_order)
        < _quality_rank({"name": "Film.2024.4K.HDR.mkv"}, custom_order)
        < _quality_rank({"name": "Film.2024.480p.DVDRip.mkv"}, custom_order)
    )
    assert _quality_rank({"name": "Film.2024.2160p.mkv"}, custom_order) == _quality_rank(
        {"name": "Film.2024.4K.mkv"}, custom_order
    )

    # Default quality order promotes 1080p HEVC -> 1080p x264/generic -> 720p -> 2160p/4K -> VR -> 480p
    assert _quality_rank({"name": "Show.1080p.H.265.mkv"}, DEFAULT_QUALITY_ORDER) == 0
    assert _quality_rank({"name": "Show.1080p.x264.mkv"}, DEFAULT_QUALITY_ORDER) == 1
    assert _quality_rank({"name": "Show.1080p.WEB-DL.mkv"}, DEFAULT_QUALITY_ORDER) == 1
    assert _quality_rank({"name": "Show.720p.mkv"}, DEFAULT_QUALITY_ORDER) == 2
    assert _quality_rank({"name": "Show.4K.UHD.mkv"}, DEFAULT_QUALITY_ORDER) == 3
    assert _quality_rank({"name": "Show.VR180.mp4"}, DEFAULT_QUALITY_ORDER) == 4
    assert _quality_rank({"name": "Show.480p.mkv"}, DEFAULT_QUALITY_ORDER) == len(DEFAULT_QUALITY_ORDER)

    # Custom tokens preserve exact substring matching
    exact_order = ["remux", "bluray", "web-dl"]
    assert _quality_rank({"name": "Movie.BluRay.1080p.mkv"}, exact_order) == 1
    assert _quality_rank({"name": "Movie.Remux.2160p.mkv"}, exact_order) == 0
