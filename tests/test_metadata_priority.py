"""Tests for force_start > missing-metadata > normal priority ordering."""

from __future__ import annotations

import asyncio
from pathlib import Path

from qbx.config import ConfigStore
from qbx.engine.interceptor import (
    Interceptor,
    _priority_key,
    _queue_frontier_rank,
)


class _FakeQbt:
    def __init__(self) -> None:
        self.top_priority_calls: list[list[str]] = []

    async def top_priority(self, hashes: list[str] | str) -> None:
        if isinstance(hashes, str):
            self.top_priority_calls.append([hashes])
        else:
            self.top_priority_calls.append(list(hashes))


class _FakeDebrid:
    enabled = False


def _make_interceptor(tmp_path: Path, *, enabled: bool = True, queueing: bool | None = True):
    store = ConfigStore(tmp_path)
    store.update({"interceptor": {"prioritize_missing_metadata": enabled}})
    qbt = _FakeQbt()
    ix = Interceptor(store, qbt, _FakeDebrid())
    ix._queueing_enabled = queueing
    return ix, qbt


def test_priority_key_orders_force_start_then_missing_metadata_then_normal():
    normal_q1 = {"hash": "1", "name": "normal-q1", "state": "queuedDL", "total_size": 1000, "priority": 1, "added_on": 10}
    nometa_q50 = {"hash": "2", "name": "nometa-q50", "state": "queuedDL", "total_size": -1, "priority": 50, "added_on": 20}
    nometa_meta_dl = {"hash": "3", "name": "nometa-metaDL", "state": "metaDL", "total_size": -1, "priority": 20, "added_on": 15}
    force_normal = {"hash": "4", "name": "force-normal", "state": "forcedDL", "force_start": True, "total_size": 5000, "priority": 999, "added_on": 99}
    force_meta = {"hash": "5", "name": "force-meta", "state": "forcedMetaDL", "force_start": True, "total_size": -1, "priority": 500, "added_on": 50}

    ordered = sorted(
        [normal_q1, nometa_q50, nometa_meta_dl, force_normal, force_meta],
        key=lambda t: _priority_key(t, True),
    )
    assert [t["hash"] for t in ordered] == ["5", "4", "3", "2", "1"]

    frontier_ordered = sorted(
        [normal_q1, nometa_q50, nometa_meta_dl, force_normal, force_meta],
        key=lambda t: _queue_frontier_rank(t, True),
    )
    assert [t["hash"] for t in frontier_ordered] == ["5", "4", "3", "2", "1"]


def test_priority_key_orders_tiers_even_when_queueing_disabled():
    normal = {"hash": "n", "name": "n", "state": "downloading", "total_size": 100, "added_on": 1}
    nometa = {"hash": "m", "name": "m", "state": "metaDL", "total_size": -1, "added_on": 100}
    forced = {"hash": "f", "name": "f", "state": "forcedDL", "force_start": True, "total_size": 100, "added_on": 200}

    ordered = sorted([normal, nometa, forced], key=lambda t: _priority_key(t, False))
    assert [t["hash"] for t in ordered] == ["f", "m", "n"]


def test_prioritize_missing_metadata_queue_promotes_only_behind_non_forced(tmp_path: Path):
    ix, qbt = _make_interceptor(tmp_path, enabled=True, queueing=True)
    torrents = [
        {"hash": "f1", "name": "forced", "state": "forcedDL", "force_start": True, "total_size": 500, "priority": 1, "progress": 0.1},
        {"hash": "m_top", "name": "meta-already-top", "state": "metaDL", "total_size": -1, "priority": 2, "progress": 0.0},
        {"hash": "w1", "name": "with-meta-q3", "state": "queuedDL", "total_size": 5000, "priority": 3, "progress": 0.0},
        {"hash": "m_b1", "name": "meta-behind-1", "state": "queuedDL", "total_size": -1, "priority": 4, "progress": 0.0},
        {"hash": "w2", "name": "with-meta-q5", "state": "queuedDL", "total_size": 9000, "priority": 5, "progress": 0.0},
        {"hash": "m_b2", "name": "meta-behind-2", "state": "queuedDL", "total_size": -1, "priority": 6, "progress": 0.0},
        {"hash": "m_stop", "name": "meta-stopped", "state": "stoppedDL", "total_size": -1, "priority": 7, "progress": 0.0},
    ]

    promoted = asyncio.run(ix._prioritize_missing_metadata_queue(torrents, now=1000.0, force=True))
    assert promoted == 2
    assert qbt.top_priority_calls == [["m_b1", "m_b2"]]


def test_prioritize_missing_metadata_queue_noop_when_already_ordered(tmp_path: Path):
    ix, qbt = _make_interceptor(tmp_path, enabled=True, queueing=True)
    torrents = [
        {"hash": "m1", "name": "meta-1", "state": "metaDL", "total_size": -1, "priority": 1, "progress": 0.0},
        {"hash": "m2", "name": "meta-2", "state": "queuedDL", "total_size": -1, "priority": 2, "progress": 0.0},
        {"hash": "w1", "name": "with-meta-1", "state": "queuedDL", "total_size": 5000, "priority": 3, "progress": 0.0},
    ]
    promoted = asyncio.run(ix._prioritize_missing_metadata_queue(torrents, now=1000.0, force=True))
    assert promoted == 0
    assert qbt.top_priority_calls == []


def test_prioritize_missing_metadata_queue_respects_flags(tmp_path: Path):
    torrents = [
        {"hash": "w1", "name": "with-meta", "state": "queuedDL", "total_size": 5000, "priority": 1, "progress": 0.0},
        {"hash": "m1", "name": "meta", "state": "queuedDL", "total_size": -1, "priority": 2, "progress": 0.0},
    ]
    ix_disabled, qbt1 = _make_interceptor(tmp_path / "a", enabled=False, queueing=True)
    assert asyncio.run(ix_disabled._prioritize_missing_metadata_queue(torrents, now=1000.0, force=True)) == 0
    assert qbt1.top_priority_calls == []

    ix_noqueue, qbt2 = _make_interceptor(tmp_path / "b", enabled=True, queueing=False)
    assert asyncio.run(ix_noqueue._prioritize_missing_metadata_queue(torrents, now=1000.0, force=True)) == 0
    assert qbt2.top_priority_calls == []
