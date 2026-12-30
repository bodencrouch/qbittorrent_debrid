"""Cross-torrent duplicate-file linking: write-safety invariants (S10 / D5)."""

from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from qbx.config import ConfigStore
from qbx.engine import cross_link as cross_link_mod
from qbx.engine.cross_link import CrossLinkService, TAG_LINKED
from qbx.events import EventBus

CONTENT = b"CROSS-LINK-CONTENT" * 64


class LinkQbt:
    """Fake qbt client for the link flow: stop/rename/link/recheck/start."""

    def __init__(self, torrents: dict[str, dict], files: dict[str, list[dict]]):
        self.torrents_map = torrents
        self.files_map = files
        self.calls: list[tuple] = []
        # Polls a recheck spends in checkingDL before finishing.
        self.recheck_polls = 1
        # (hash, index) -> file progress once the recheck finishes.
        self.recheck_result: dict[tuple[str, int], float] = {}
        self._checking: dict[str, int] = {}

    async def torrents(self, hashes=None, **kwargs):
        self.calls.append(("torrents", hashes))
        if hashes is None:
            return [{**t, "hash": h} for h, t in self.torrents_map.items()]
        t = self.torrents_map.get(hashes)
        if t is None:
            return []
        if hashes in self._checking:
            if self._checking[hashes] > 0:
                self._checking[hashes] -= 1
                return [{**t, "hash": hashes, "state": "checkingDL"}]
            del self._checking[hashes]
            for (th, idx), prog in self.recheck_result.items():
                if th != hashes:
                    continue
                for f in self.files_map.get(hashes, []):
                    if int(f.get("index", -1)) == idx:
                        f["progress"] = prog
        return [{**t, "hash": hashes}]

    async def files(self, torrent_hash):
        self.calls.append(("files", torrent_hash))
        return [dict(f) for f in self.files_map.get(torrent_hash, [])]

    async def set_file_priority(self, torrent_hash, file_ids, priority):
        ids = [int(file_ids)] if isinstance(file_ids, int) else [int(i) for i in file_ids]
        self.calls.append(("set_file_priority", torrent_hash, ids, int(priority)))
        for f in self.files_map.get(torrent_hash, []):
            if int(f.get("index", -1)) in ids:
                f["priority"] = int(priority)

    async def pause(self, hashes):
        self.calls.append(("pause", hashes))
        self.torrents_map[hashes]["state"] = "stoppedDL"

    async def resume(self, hashes):
        self.calls.append(("resume", hashes))
        self.torrents_map[hashes]["state"] = "downloading"

    async def recheck(self, hashes):
        self.calls.append(("recheck", hashes))
        self._checking[hashes] = self.recheck_polls

    async def rename_file(self, torrent_hash, old_path, new_path):
        self.calls.append(("rename_file", torrent_hash, old_path, new_path))
        for f in self.files_map.get(torrent_hash, []):
            if f.get("name") == old_path:
                f["name"] = new_path

    async def add_tags(self, hashes, tags):
        self.calls.append(("add_tags", hashes, tags))

    def named_calls(self, name):
        return [c for c in self.calls if c[0] == name]


def _store(tmp_path: Path) -> ConfigStore:
    store = ConfigStore(tmp_path / "cfg")
    store.update({"cross_link": {"min_size_bytes": 1, "recheck_timeout_seconds": 5}})
    return store


def _service(store, qbt, share_calls=None) -> CrossLinkService:
    async def guard(hashes):
        if share_calls is not None:
            share_calls.append(list(hashes))

    svc = CrossLinkService(store, lambda: qbt, EventBus(), share_guard=guard)
    svc.poll_seconds = 0
    svc.enter_grace_seconds = 0.05
    return svc


def _setup(tmp_path, *, target_name="Movie.mkv", target_progress=0.0, target_state="downloading"):
    """One complete source file on disk + one incomplete target torrent."""
    src_dir = tmp_path / "a"
    dst_dir = tmp_path / "b"
    src_dir.mkdir(parents=True, exist_ok=True)
    dst_dir.mkdir(parents=True, exist_ok=True)
    source = src_dir / "Movie.mkv"
    source.write_bytes(CONTENT)
    torrents = {
        "T2": {"state": target_state, "save_path": str(dst_dir), "name": "target"},
    }
    files = {
        "T2": [
            {"index": 0, "name": target_name, "size": len(CONTENT), "progress": target_progress, "priority": 1},
        ],
    }
    qbt = LinkQbt(torrents, files)
    qbt.recheck_result[("T2", 0)] = 1.0
    return source, dst_dir, qbt


# -- (a) never link over partial target data ---------------------------------


async def test_never_links_when_target_has_partial_data(tmp_path):
    source, dst_dir, qbt = _setup(tmp_path, target_progress=0.4)
    partial = dst_dir / "Movie.mkv"
    partial.write_bytes(b"partial-bytes")
    svc = _service(_store(tmp_path), qbt)

    out = await svc.link_file(target_hash="T2", target_index=0, source_path=source)

    assert out == {"ok": False, "reason": "target_partial", "target_hash": "T2", "target_index": 0}
    assert partial.read_bytes() == b"partial-bytes"  # untouched
    assert not qbt.named_calls("pause")  # rejected before the torrent was stopped
    assert not svc.registry.is_linked("T2", 0)
    assert any(r["reason"] == "target_partial" for r in svc.audit.tail(10))


async def test_full_size_target_with_different_content_is_partial(tmp_path):
    # Same size as the source (e.g. preallocated) but progress > 0 and not
    # byte-identical: hash proof fails, so the conservative branch wins.
    source, dst_dir, qbt = _setup(tmp_path, target_progress=0.9)
    (dst_dir / "Movie.mkv").write_bytes(b"Z" * len(CONTENT))
    svc = _service(_store(tmp_path), qbt)

    out = await svc.link_file(target_hash="T2", target_index=0, source_path=source)

    assert out["reason"] == "target_partial"
    assert (dst_dir / "Movie.mkv").read_bytes() == b"Z" * len(CONTENT)


# -- (b) EXDEV skips, never copies -------------------------------------------


async def test_exdev_skips_and_restores_running_state(tmp_path, monkeypatch):
    source, dst_dir, qbt = _setup(tmp_path)
    svc = _service(_store(tmp_path), qbt)

    def raise_exdev(*args, **kwargs):
        raise OSError(errno.EXDEV, "cross-device link")

    monkeypatch.setattr(cross_link_mod.os, "link", raise_exdev)
    out = await svc.link_file(target_hash="T2", target_index=0, source_path=source)

    assert out["reason"] == "exdev"
    assert not (dst_dir / "Movie.mkv").exists()  # nothing copied
    assert qbt.named_calls("pause")  # stopped for the attempt...
    assert qbt.named_calls("resume")  # ...and restored on the skip
    assert not qbt.named_calls("recheck")
    assert not svc.registry.is_linked("T2", 0)


# -- (c) start is recheck-gated -----------------------------------------------


async def test_unconfirmed_recheck_leaves_torrent_stopped(tmp_path):
    source, dst_dir, qbt = _setup(tmp_path)
    qbt.recheck_result[("T2", 0)] = 0.4  # recheck finds the file incomplete
    svc = _service(_store(tmp_path), qbt)

    out = await svc.link_file(target_hash="T2", target_index=0, source_path=source)

    assert out["reason"] == "recheck_unconfirmed"
    assert qbt.named_calls("recheck")
    assert not qbt.named_calls("resume")  # never started on an unverified link
    assert qbt.torrents_map["T2"]["state"] == "stoppedDL"
    assert not svc.registry.is_linked("T2", 0)


async def test_confirmed_recheck_links_starts_tags_and_guards(tmp_path):
    source, dst_dir, qbt = _setup(tmp_path)
    share_calls: list[list[str]] = []
    svc = _service(_store(tmp_path), qbt, share_calls)

    out = await svc.link_file(target_hash="T2", target_index=0, source_path=source)

    assert out["ok"] is True and out["reason"] == "linked"
    target = dst_dir / "Movie.mkv"
    assert target.stat().st_ino == source.stat().st_ino  # hardlinked
    # Order: stop -> link -> recheck -> start.
    names = [c[0] for c in qbt.calls]
    assert names.index("pause") < names.index("recheck") < names.index("resume")
    assert ("add_tags", "T2", TAG_LINKED) in qbt.calls
    assert share_calls == [["T2"]]  # S8 download-only guard ran
    assert svc.registry.is_linked("T2", 0)
    assert svc.status()["links"][0]["outcome"] == "linked"


# -- (d) rename before link when names differ ---------------------------------


async def test_renames_target_internal_path_before_linking(tmp_path):
    source, dst_dir, qbt = _setup(tmp_path, target_name="Other.Release.mkv")
    svc = _service(_store(tmp_path), qbt)

    out = await svc.link_file(target_hash="T2", target_index=0, source_path=source)

    assert out["ok"] is True
    assert ("rename_file", "T2", "Other.Release.mkv", "Movie.mkv") in qbt.calls
    names = [c[0] for c in qbt.calls]
    assert names.index("pause") < names.index("rename_file") < names.index("recheck")
    assert (dst_dir / "Movie.mkv").stat().st_ino == source.stat().st_ino
    assert qbt.files_map["T2"][0]["name"] == "Movie.mkv"


async def test_rename_keeps_subfolder(tmp_path):
    source, dst_dir, qbt = _setup(tmp_path, target_name="Pack/Other.mkv")
    svc = _service(_store(tmp_path), qbt)

    out = await svc.link_file(target_hash="T2", target_index=0, source_path=source)

    assert out["ok"] is True
    assert ("rename_file", "T2", "Pack/Other.mkv", "Pack/Movie.mkv") in qbt.calls
    assert (dst_dir / "Pack" / "Movie.mkv").stat().st_ino == source.stat().st_ino


# -- (e) registry idempotence ---------------------------------------------------


async def test_second_run_is_idempotent(tmp_path):
    source, dst_dir, qbt = _setup(tmp_path)
    svc = _service(_store(tmp_path), qbt)

    first = await svc.link_file(target_hash="T2", target_index=0, source_path=source)
    second = await svc.link_file(target_hash="T2", target_index=0, source_path=source)

    assert first["reason"] == "linked"
    assert second == {"ok": False, "reason": "already_linked", "target_hash": "T2", "target_index": 0}
    assert len(qbt.named_calls("recheck")) == 1
    assert len(qbt.named_calls("pause")) == 1


async def test_registry_survives_restart(tmp_path):
    source, dst_dir, qbt = _setup(tmp_path)
    store = _store(tmp_path)
    svc = _service(store, qbt)
    assert (await svc.link_file(target_hash="T2", target_index=0, source_path=source))["ok"]

    fresh = _service(store, qbt)
    out = await fresh.link_file(target_hash="T2", target_index=0, source_path=source)
    assert out["reason"] == "already_linked"


async def test_existing_inode_match_records_and_skips(tmp_path):
    source, dst_dir, qbt = _setup(tmp_path)
    os.link(source, dst_dir / "Movie.mkv")  # already linked on disk, registry empty
    svc = _service(_store(tmp_path), qbt)

    out = await svc.link_file(target_hash="T2", target_index=0, source_path=source)

    assert out["reason"] == "already_linked"
    assert svc.registry.is_linked("T2", 0)
    assert not qbt.named_calls("pause")


# -- (f) the auto path runs on completion events only ---------------------------


async def test_on_completed_links_catalogued_same_size_file(tmp_path):
    source, dst_dir, qbt = _setup(tmp_path)
    qbt.torrents_map["T1"] = {"state": "stoppedUP", "save_path": str(source.parent), "name": "src"}
    qbt.files_map["T1"] = [
        {"index": 0, "name": "Movie.mkv", "size": len(CONTENT), "progress": 1.0, "priority": 1},
    ]
    svc = _service(_store(tmp_path), qbt)
    # Catalog knows the target wants a same-size file (fed by earlier sampling).
    svc.record_files("T2", qbt.files_map["T2"], save_path=str(dst_dir))

    outcomes = await svc.on_completed(["T1"])

    assert [o["reason"] for o in outcomes] == ["linked"]
    assert (dst_dir / "Movie.mkv").stat().st_ino == source.stat().st_ino
    # Second completion pass finds the registry row and does nothing.
    outcomes2 = await svc.on_completed(["T1"])
    assert [o["reason"] for o in outcomes2] == ["already_linked"]
    assert len(qbt.named_calls("recheck")) == 1


async def test_on_completed_respects_budget_and_disabled(tmp_path):
    source, dst_dir, qbt = _setup(tmp_path)
    qbt.torrents_map["T1"] = {"state": "stoppedUP", "save_path": str(source.parent), "name": "src"}
    qbt.files_map["T1"] = [
        {"index": 0, "name": "Movie.mkv", "size": len(CONTENT), "progress": 1.0, "priority": 1},
    ]
    store = _store(tmp_path)
    store.update({"cross_link": {"enabled": False}})
    svc = _service(store, qbt)
    svc.catalog.record("T2", qbt.files_map["T2"], save_path=str(dst_dir))

    assert await svc.on_completed(["T1"]) == []
    assert not (dst_dir / "Movie.mkv").exists()


async def test_interceptor_reconcile_triggers_cross_link_only_for_completions(tmp_path):
    from qbx.engine.interceptor import Interceptor, TAG_ACTIVE

    class ReconcileQbt(LinkQbt):
        async def add_tags(self, hashes, tags):
            self.calls.append(("add_tags", hashes, tags))

        async def remove_tags(self, hashes, tags=""):
            self.calls.append(("remove_tags", hashes, tags))

        async def set_share_limits(self, hashes, **kwargs):
            self.calls.append(("set_share_limits", hashes, kwargs))

    store = ConfigStore(tmp_path / "cfg")
    qbt = ReconcileQbt({}, {})
    interceptor = Interceptor(store, qbt, object(), EventBus())

    seen: list[list[str]] = []

    async def fake_on_completed(hashes):
        seen.append(list(hashes))
        return []

    interceptor.cross_link.on_completed = fake_on_completed

    incomplete = {"hash": "H1", "progress": 0.5, "state": "downloading", "tags": TAG_ACTIVE, "amount_left": 10}
    await interceptor._reconcile_completed_torrents([incomplete], completion_source="sync")
    assert seen == []  # not complete -> no cross-link pass

    complete = {"hash": "H2", "progress": 1.0, "state": "stoppedUP", "tags": TAG_ACTIVE, "amount_left": 0}
    await interceptor._reconcile_completed_torrents([complete], completion_source="sync")
    assert seen == [["H2"]]


# -- manual locate & apply -------------------------------------------------------


async def test_locate_candidates_finds_disk_and_catalog_copies(tmp_path):
    source, dst_dir, qbt = _setup(tmp_path, target_name="Renamed.mkv")
    # A loose same-size copy under a configured storage root.
    root = tmp_path / "library"
    root.mkdir()
    loose = root / "Some.Other.Name.mkv"
    loose.write_bytes(CONTENT)

    store = _store(tmp_path)
    store.update({"content_dupes": {"roots": [str(root)]}})
    svc = _service(store, qbt)
    # Catalog knows another torrent holds a complete same-size copy.
    qbt.torrents_map["T1"] = {"state": "stoppedUP", "save_path": str(source.parent), "name": "src"}
    svc.catalog.record(
        "T1",
        [{"index": 0, "name": "Movie.mkv", "size": len(CONTENT), "progress": 1.0, "priority": 1}],
        save_path=str(source.parent),
    )

    result = await svc.locate_candidates("T2")

    paths = {c["on_disk_path"] for c in result["candidates"]}
    assert str(loose) in paths
    assert str(source) in paths
    for cand in result["candidates"]:
        assert cand["digest_confirmed"] is True
        assert cand["size"] == len(CONTENT)
        assert cand["torrent_file"]["name"] == "Renamed.mkv"
        assert cand["file_index"] == 0


async def test_locate_candidates_unknown_torrent(tmp_path):
    _, _, qbt = _setup(tmp_path)
    svc = _service(_store(tmp_path), qbt)
    result = await svc.locate_candidates("NOPE")
    assert result["reason"] == "torrent_not_found"
    assert result["candidates"] == []


async def test_apply_rejects_source_size_mismatch(tmp_path):
    source, dst_dir, qbt = _setup(tmp_path)
    wrong = tmp_path / "wrong.mkv"
    wrong.write_bytes(b"too-small")
    svc = _service(_store(tmp_path), qbt)

    out = await svc.link_file(target_hash="T2", target_index=0, source_path=wrong)
    assert out["reason"] == "source_size_mismatch"
    assert not qbt.named_calls("pause")


async def test_catalog_feed_respects_min_size_and_disabled(tmp_path):
    _, dst_dir, qbt = _setup(tmp_path)
    store = ConfigStore(tmp_path / "cfg")
    store.update({"cross_link": {"min_size_bytes": 10_000_000}})
    svc = _service(store, qbt)
    svc.record_files("T2", qbt.files_map["T2"], save_path=str(dst_dir))
    assert svc.catalog.incomplete_wanted(len(CONTENT)) == []


def test_crosslink_endpoints_route_and_guard(tmp_path):
    from fastapi.testclient import TestClient

    from qbx.server import create_app

    store = ConfigStore(tmp_path / "cfg")
    store.update({
        "configured": True,
        "interceptor": {"enabled": False, "manage_without_debrid": False},
        "server": {"api_token": "sekret"},
    })
    app = create_app(store)
    with TestClient(app) as client:
        state = client.app.state.qbx

        async def fake_locate(torrent_hash):
            return {"hash": torrent_hash, "candidates": []}

        async def fake_link(**kwargs):
            return {
                "ok": True,
                "reason": "linked",
                "target_hash": kwargs["target_hash"],
                "target_index": kwargs["target_index"],
            }

        state.interceptor.cross_link.locate_candidates = fake_locate
        state.interceptor.cross_link.link_file = fake_link

        # Token-guarded like every /api route.
        assert client.post("/api/torrents/H1/locate-links").status_code == 401
        assert client.get("/api/crosslink/status").status_code == 401

        headers = {"X-API-Token": "sekret"}
        located = client.post("/api/torrents/H1/locate-links", headers=headers).json()
        assert located == {"hash": "H1", "candidates": []}

        status = client.get("/api/crosslink/status", headers=headers).json()
        assert status["enabled"] is True
        assert status["links"] == []

        out = client.post(
            "/api/torrents/H1/apply-link",
            headers=headers,
            json={"file_index": 0, "source_path": "/some/file.mkv"},
        ).json()
        assert out["ok"] is True and out["target_index"] == 0

        assert (
            client.post("/api/torrents/H1/apply-link", headers=headers, json={}).status_code
            == 400
        )


async def test_target_progress_zero_with_preallocated_file_links(tmp_path):
    # progress == 0: qBittorrent owns no verified data, preallocated bytes may
    # be replaced (D5 allows it; the recheck still gates the start).
    source, dst_dir, qbt = _setup(tmp_path, target_progress=0.0)
    (dst_dir / "Movie.mkv").write_bytes(b"\0" * len(CONTENT))
    svc = _service(_store(tmp_path), qbt)

    out = await svc.link_file(target_hash="T2", target_index=0, source_path=source)

    assert out["ok"] is True
    assert (dst_dir / "Movie.mkv").stat().st_ino == source.stat().st_ino


def test_file_locations_lists_other_torrent_paths(tmp_path):
    source, dst_dir, qbt = _setup(tmp_path)
    svc = _service(_store(tmp_path), qbt)
    svc.catalog.record(
        "T1",
        [{"index": 0, "name": "Movie.mkv", "size": len(CONTENT), "progress": 1.0, "priority": 1}],
        save_path=str(source.parent),
    )
    files = [{"index": 0, "name": "Movie.mkv", "size": len(CONTENT), "progress": 0.2, "priority": 1}]
    rows = svc.file_locations("T2", files, save_path=str(dst_dir), name_lookup=lambda h: "src" if h == "T1" else "")
    assert rows[0]["cross_progress"] == 1.0
    assert rows[0]["complete_elsewhere"] is True
    assert rows[0]["occurrences"][0]["torrent_name"] == "src"
    assert "Movie.mkv" in rows[0]["occurrences"][0]["path"]


async def test_on_files_observed_direction1_links_wanted_and_deferred(tmp_path):
    src_dir = tmp_path / "src"
    dst1_dir = tmp_path / "dst1"
    dst2_dir = tmp_path / "dst2"
    src_dir.mkdir()
    dst1_dir.mkdir()
    dst2_dir.mkdir()
    src_file = src_dir / "ep1.mkv"
    src_file.write_bytes(CONTENT)

    torrents = {
        "T1": {"state": "downloading", "save_path": str(src_dir), "name": "pack", "progress": 0.5},
        "T2": {"state": "downloading", "save_path": str(dst1_dir), "name": "t2", "progress": 0.0},
        "T3": {"state": "downloading", "save_path": str(dst2_dir), "name": "t3", "progress": 0.0},
    }
    files = {
        "T1": [
            {"index": 0, "name": "ep1.mkv", "size": len(CONTENT), "progress": 1.0, "priority": 1},
            {"index": 1, "name": "ep2.mkv", "size": len(CONTENT) + 10, "progress": 0.2, "priority": 1},
        ],
        "T2": [
            {"index": 0, "name": "ep1.mkv", "size": len(CONTENT), "progress": 0.0, "priority": 1},
        ],
        "T3": [
            {"index": 0, "name": "ep1.mkv", "size": len(CONTENT), "progress": 0.0, "priority": 0},
        ],
    }
    qbt = LinkQbt(torrents, files)
    qbt.recheck_result[("T2", 0)] = 1.0
    qbt.recheck_result[("T3", 0)] = 1.0
    svc = _service(_store(tmp_path), qbt)
    svc.record_files("T2", files["T2"], save_path=str(dst1_dir))
    svc.record_files("T3", files["T3"], save_path=str(dst2_dir))
    svc.deferred.record(
        target_hash="T3",
        target_index=0,
        owner_hash="T1",
        owner_index=0,
        size=len(CONTENT),
        basename="ep1.mkv",
    )

    outcomes = await svc.on_files_observed("T1", files["T1"], save_path=str(src_dir))

    assert [o["ok"] for o in outcomes] == [True, True]
    assert (dst1_dir / "ep1.mkv").stat().st_ino == src_file.stat().st_ino
    assert (dst2_dir / "ep1.mkv").stat().st_ino == src_file.stat().st_ino
    assert not svc.deferred.is_deferred("T3", 0)
    # Priority restored while paused before recheck.
    t3_calls = [c for c in qbt.calls if len(c) > 1 and c[1] == "T3"]
    names = [c[0] for c in t3_calls]
    assert names.index("pause") < names.index("set_file_priority") < names.index("recheck")


async def test_on_files_observed_direction2_links_from_catalogued_complete(tmp_path):
    src_dir = tmp_path / "src"
    dst_dir = tmp_path / "dst"
    src_dir.mkdir()
    dst_dir.mkdir()
    src_file = src_dir / "Movie.mkv"
    src_file.write_bytes(CONTENT)

    torrents = {
        "T1": {"state": "stoppedUP", "save_path": str(src_dir), "name": "src", "progress": 1.0},
        "T2": {"state": "downloading", "save_path": str(dst_dir), "name": "dst", "progress": 0.0},
    }
    files = {
        "T1": [{"index": 0, "name": "Movie.mkv", "size": len(CONTENT), "progress": 1.0, "priority": 1}],
        "T2": [{"index": 0, "name": "Movie.mkv", "size": len(CONTENT), "progress": 0.0, "priority": 1}],
    }
    qbt = LinkQbt(torrents, files)
    qbt.recheck_result[("T2", 0)] = 1.0
    svc = _service(_store(tmp_path), qbt)
    svc.record_files("T1", files["T1"], save_path=str(src_dir))

    outcomes = await svc.on_files_observed("T2", files["T2"], save_path=str(dst_dir))

    assert len(outcomes) == 1 and outcomes[0]["ok"] is True
    assert (dst_dir / "Movie.mkv").stat().st_ino == src_file.stat().st_ino


async def test_sweep_prunes_indexes_and_skips_exdev_without_wasting_budget(tmp_path, monkeypatch):
    src_dir = tmp_path / "src"
    exdev_dir = tmp_path / "exdev_dst"
    same_dir = tmp_path / "same_dst"
    src_dir.mkdir()
    exdev_dir.mkdir()
    same_dir.mkdir()
    src_file = src_dir / "Movie.mkv"
    src_file.write_bytes(CONTENT)

    torrents = {
        "T_META": {"state": "metaDL", "save_path": str(same_dir), "name": "meta", "size": 0, "progress": 0.0},
        "T_SRC": {"state": "stoppedUP", "save_path": str(src_dir), "name": "src", "size": len(CONTENT), "progress": 1.0},
        "T_EXDEV": {"state": "stalledDL", "save_path": str(exdev_dir), "name": "exdev", "size": len(CONTENT), "progress": 0.0},
        "T_SAME": {"state": "stalledDL", "save_path": str(same_dir), "name": "same", "size": len(CONTENT), "progress": 0.0},
    }
    files = {
        "T_SRC": [{"index": 0, "name": "Movie.mkv", "size": len(CONTENT), "progress": 1.0, "priority": 1}],
        "T_EXDEV": [{"index": 0, "name": "Movie.mkv", "size": len(CONTENT), "progress": 0.0, "priority": 1}],
        "T_SAME": [{"index": 0, "name": "Movie.mkv", "size": len(CONTENT), "progress": 0.0, "priority": 1}],
    }
    qbt = LinkQbt(torrents, files)
    qbt.recheck_result[("T_SAME", 0)] = 1.0
    svc = _service(_store(tmp_path), qbt)
    svc.catalog.record("STALE", [{"index": 0, "name": "Old.mkv", "size": len(CONTENT), "progress": 1.0}], save_path=str(src_dir))

    orig_dir_dev = cross_link_mod._dir_dev

    def fake_dir_dev(path: Path):
        if Path(path) == exdev_dir:
            return 999999
        return orig_dir_dev(path)

    monkeypatch.setattr(cross_link_mod, "_dir_dev", fake_dir_dev)

    res = await svc.sweep([{**t, "hash": h} for h, t in torrents.items()], link_budget=1)

    assert res["pruned"] == 1
    assert not svc.catalog.has("STALE")
    assert not svc.catalog.has("T_META")
    assert res["indexed"] == 3
    assert res["skipped"] >= 1
    assert res["linked"] == 1  # budget=1 preserved past EXDEV precheck
    assert (same_dir / "Movie.mkv").stat().st_ino == src_file.stat().st_ino
    assert not (exdev_dir / "Movie.mkv").exists()


async def test_sweep_coordinate_active_overlaps_defers_and_links_on_completion(tmp_path):
    dir1 = tmp_path / "d1"
    dir2 = tmp_path / "d2"
    dir3 = tmp_path / "d3"
    dir1.mkdir()
    dir2.mkdir()
    dir3.mkdir()
    torrents = {
        "T1": {"state": "downloading", "save_path": str(dir1), "name": "t1", "size": len(CONTENT), "progress": 0.3, "queue_position": 2, "added_on": 100},
        "T2": {"state": "downloading", "save_path": str(dir2), "name": "t2", "size": len(CONTENT), "progress": 0.0, "queue_position": 1, "added_on": 50},
        "T3": {"state": "downloading", "save_path": str(dir3), "name": "t3", "size": len(CONTENT), "progress": 0.2, "queue_position": 3, "added_on": 200},
    }
    files = {
        "T1": [{"index": 0, "name": "Movie.mkv", "size": len(CONTENT), "progress": 0.3, "priority": 1}],
        "T2": [{"index": 0, "name": "Alt/Movie.mkv", "size": len(CONTENT), "progress": 0.0, "priority": 1}],
        "T3": [{"index": 0, "name": "Movie.mkv", "size": len(CONTENT), "progress": 0.2, "priority": 1}],
    }
    qbt = LinkQbt(torrents, files)
    qbt.recheck_result[("T2", 0)] = 1.0
    svc = _service(_store(tmp_path), qbt)

    res1 = await svc.sweep([{**t, "hash": h} for h, t in torrents.items()])
    assert res1["deferred"] == 1
    assert svc.deferred.is_deferred("T2", 0)
    assert files["T2"][0]["priority"] == 0
    # T3 already has progress > 0, so it must NEVER be deferred.
    assert not svc.deferred.is_deferred("T3", 0)
    assert files["T3"][0]["priority"] == 1

    # Owner T1 completes and writes file on disk.
    (dir1 / "Movie.mkv").write_bytes(CONTENT)
    torrents["T1"]["state"] = "stoppedUP"
    torrents["T1"]["progress"] = 1.0
    files["T1"][0]["progress"] = 1.0

    res2 = await svc.sweep([{**t, "hash": h} for h, t in torrents.items()])
    assert res2["linked"] == 1
    assert not svc.deferred.is_deferred("T2", 0)
    assert files["T2"][0]["priority"] == 1
    assert (dir2 / "Alt" / "Movie.mkv").stat().st_ino == (dir1 / "Movie.mkv").stat().st_ino


async def test_sweep_releases_deferred_on_owner_stall_and_removal(tmp_path):
    import time

    dir1 = tmp_path / "d1"
    dir2 = tmp_path / "d2"
    dir1.mkdir()
    dir2.mkdir()
    torrents = {
        "T1": {"state": "downloading", "save_path": str(dir1), "name": "t1", "size": len(CONTENT), "progress": 0.2},
        "T2": {"state": "downloading", "save_path": str(dir2), "name": "t2", "size": len(CONTENT), "progress": 0.0},
    }
    files = {
        "T1": [{"index": 0, "name": "Movie.mkv", "size": len(CONTENT), "progress": 0.2, "priority": 1}],
        "T2": [{"index": 0, "name": "Movie.mkv", "size": len(CONTENT), "progress": 0.0, "priority": 1}],
    }
    qbt = LinkQbt(torrents, files)
    store = _store(tmp_path)
    store.update({"cross_link": {"owner_stall_seconds": 60}})
    svc = _service(store, qbt)

    res1 = await svc.sweep([{**t, "hash": h} for h, t in torrents.items()])
    assert res1["deferred"] == 1
    # Age owner progress timestamp past owner_stall_seconds.
    svc.deferred._data["T2:0"]["last_owner_progress_at"] = time.time() - 120

    res2 = await svc.sweep([{**t, "hash": h} for h, t in torrents.items()])
    assert res2["released"] == 1
    assert res2["deferred"] == 0  # not immediately re-deferred in same sweep
    assert not svc.deferred.is_deferred("T2", 0)
    assert files["T2"][0]["priority"] == 1

    # Owner removed while T2 is deferred -> released too.
    svc.deferred.record(
        target_hash="T2",
        target_index=0,
        owner_hash="T1",
        owner_index=0,
        size=len(CONTENT),
        basename="Movie.mkv",
    )
    files["T2"][0]["priority"] = 0
    res3 = await svc.sweep([{**torrents["T2"], "hash": "T2"}])
    assert res3["released"] == 1
    assert files["T2"][0]["priority"] == 1
    assert not svc.deferred.is_deferred("T2", 0)


async def test_deferred_unconfirmed_recheck_clears_deferral_when_owner_finished(tmp_path):
    source, dst_dir, qbt = _setup(tmp_path, target_progress=0.0)
    qbt.files_map["T2"][0]["priority"] = 0
    qbt.recheck_result[("T2", 0)] = 0.2  # unconfirmed
    svc = _service(_store(tmp_path), qbt)
    svc.deferred.record(
        target_hash="T2",
        target_index=0,
        owner_hash="T_MISSING",
        owner_index=0,
        size=len(CONTENT),
        basename="Movie.mkv",
    )

    out = await svc.link_file(target_hash="T2", target_index=0, source_path=source)

    assert out["reason"] == "recheck_unconfirmed"
    assert qbt.files_map["T2"][0]["priority"] == 1
    assert not svc.deferred.is_deferred("T2", 0)


def test_crosslink_sweep_endpoint_route_and_guard(tmp_path):
    from fastapi.testclient import TestClient

    from qbx.server import create_app

    store = ConfigStore(tmp_path / "cfg")
    store.update({
        "configured": True,
        "interceptor": {"enabled": False, "manage_without_debrid": False},
        "server": {"api_token": "sekret"},
    })
    app = create_app(store)
    with TestClient(app) as client:
        state = client.app.state.qbx
        seen_full: list[bool] = []

        async def fake_torrents(**kwargs):
            return [{"hash": "H1", "size": 100, "save_path": "/tmp", "state": "downloading"}]

        async def fake_sweep(torrents, *, full=False, link_budget=None):
            seen_full.append(full)
            return {
                "pruned": 0,
                "indexed": len(torrents),
                "linked": 0,
                "skipped": 0,
                "deferred": 0,
                "released": 0,
            }

        state.qbt.torrents = fake_torrents
        state.interceptor.cross_link.sweep = fake_sweep

        assert client.post("/api/crosslink/sweep").status_code == 401
        res = client.post("/api/crosslink/sweep", headers={"X-API-Token": "sekret"})
        assert res.status_code == 200
        assert res.json()["indexed"] == 1
        assert seen_full == [True]


async def test_reconcile_completed_torrents_notifies_crosslink_for_untagged_once(tmp_path):
    from qbx.engine.interceptor import Interceptor

    class ReconcileQbt(LinkQbt):
        async def add_tags(self, hashes, tags):
            self.calls.append(("add_tags", hashes, tags))

        async def remove_tags(self, hashes, tags=""):
            self.calls.append(("remove_tags", hashes, tags))

        async def set_share_limits(self, hashes, **kwargs):
            self.calls.append(("set_share_limits", hashes, kwargs))

    store = ConfigStore(tmp_path / "cfg")
    qbt = ReconcileQbt({}, {})
    interceptor = Interceptor(store, qbt, object(), EventBus())

    seen: list[list[str]] = []

    async def fake_on_completed(hashes):
        seen.append(list(hashes))
        return []

    interceptor.cross_link.on_completed = fake_on_completed

    unmanaged = {"hash": "U1", "progress": 1.0, "state": "uploading", "tags": "", "amount_left": 0}
    await interceptor._reconcile_completed_torrents([unmanaged], completion_source="sync")
    await interceptor._reconcile_completed_torrents([unmanaged], completion_source="sync")

    assert seen == [["U1"]]
    assert not any(c[0] == "add_tags" for c in qbt.calls)
