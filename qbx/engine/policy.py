"""Pure queue, priority, duplicate, quality, and naming policy helpers.

All functions in this module are stateless and in-process, keeping policy
rules independently testable without instantiating ``Interceptor``.
"""

from __future__ import annotations

from difflib import SequenceMatcher
from pathlib import Path
import re

from ..security import safe_filename
from .metadata import torrent_needs_metadata

TAG_SKIP = "qbx-skip"

ACTIVE_DOWNLOAD_STATES = {"downloading", "forcedDL"}
_SKIP_DEBRID_ENSURE_STATES = frozenset({
    "stoppedDL",
    "stoppedUP",
    "pausedDL",
    "pausedUP",
    "error",
    "missingFiles",
    "queuedDL",
    "queuedUP",
    "checkingResumeData",
})
_DEBRID_URL_MARKERS = (
    "real-debrid.com",
    "alldebrid.com",
    "alldebrid.fr",
    "debrid.it",
    "premiumize.me",
    "/bep19/",
)
_FORCED_STATES = frozenset({"forcedDL", "forcedMetaDL", "forcedUP"})


def _is_complete(t: dict) -> bool:
    if float(t.get("progress") or 0) >= 1:
        return True
    state = t.get("state", "")
    return state.endswith("UP") or state in {"uploading", "queuedUP", "stalledUP", "pausedUP", "forcedUP"}


def _inactive_seconds(t: dict, now: float) -> float:
    stamps = [int(t.get(k) or 0) for k in ("last_activity", "added_on") if int(t.get(k) or 0) > 0]
    if not stamps:
        return 0
    latest = max(stamps)
    return max(0, now - latest)


def _is_force_start(t: dict) -> bool:
    return bool(t.get("force_start") is True or str(t.get("state") or "") in _FORCED_STATES)


def _priority_tier(t: dict) -> int:
    """0 = force_start, 1 = missing metadata, 2 = normal."""
    if _is_force_start(t):
        return 0
    if torrent_needs_metadata(t):
        return 1
    return 2


def _queue_position(t: dict) -> int | None:
    # Real qBittorrent reports the queue position as "priority" (-1 when the
    # torrent is not queued); the explicit names come first because other
    # callers (and the test fakes) supply them.
    for key in ("queue_position", "queuePosition", "queue", "priority"):
        value = t.get(key)
        if value is None:
            continue
        try:
            pos = int(value)
        except (TypeError, ValueError):
            continue
        if pos >= 0:
            return pos
    return None


def _priority_key(t: dict, queueing_enabled: bool | None) -> tuple:
    tier = _priority_tier(t)
    queue_position = _queue_position(t)
    if queueing_enabled is not False and queue_position is not None:
        return (tier, 0, queue_position, int(t.get("added_on") or 0), t.get("name", ""))
    if queueing_enabled is not False and queue_position is None:
        priority = int(t.get("priority") or 0)
        return (tier, 1, -priority if priority > 0 else 10**9, int(t.get("added_on") or 0), t.get("name", ""))
    if queueing_enabled is False:
        return (tier, 0, int(t.get("added_on") or 0), int(t.get("progress") or 0), t.get("name", ""))
    priority = int(t.get("priority") or 0)
    queue_bucket = 1 if priority <= 0 else 0
    return (tier, queue_bucket + 1, -priority if priority > 0 else 10**9, int(t.get("added_on") or 0), t.get("name", ""))


def _queue_frontier_rank(t: dict, queueing_enabled: bool | None) -> tuple:
    tier = _priority_tier(t)
    queue_position = _queue_position(t)
    if queueing_enabled is False:
        return (tier, 0, int(t.get("added_on") or 0), int(t.get("progress") or 0))
    if queue_position is not None:
        return (tier, 0, queue_position, int(t.get("added_on") or 0), int(t.get("progress") or 0))
    priority = int(t.get("priority") or 0)
    return (tier, 1, -priority if priority > 0 else 10**9, int(t.get("added_on") or 0), int(t.get("progress") or 0))


def _has_queue_positions(torrents) -> bool:
    return any(_queue_position(t) is not None for t in torrents)


def _queue_frontier(torrents: list[dict], queueing_enabled: bool | None) -> dict[str, object]:
    if queueing_enabled is False:
        return {"position": None, "key": None, "source": "disabled"}
    blocker_states = ACTIVE_DOWNLOAD_STATES | {"queuedDL", "allocating", "checkingDL", "checkingResumeData", "moving"}
    blockers = [t for t in torrents if not _is_complete(t) and t.get("state", "") in blocker_states]
    if not blockers:
        return {"position": None, "key": None, "source": "none"}
    positions = [(_queue_position(t), t) for t in blockers if _queue_position(t) is not None]
    if positions:
        frontier_position, frontier_torrent = min(positions, key=lambda item: item[0])
        return {
            "position": frontier_position,
            "key": _queue_frontier_rank(frontier_torrent, queueing_enabled),
            "source": "reported",
        }
    if not _has_queue_positions(torrents):
        return {"position": None, "key": None, "source": "unreported"}
    frontier_torrent = min(blockers, key=lambda t: _priority_key(t, queueing_enabled))
    return {
        "position": None,
        "key": _queue_frontier_rank(frontier_torrent, queueing_enabled),
        "source": "inferred",
    }


def _candidate_brief(t: dict) -> dict[str, int | str | None]:
    return {
        "hash": t.get("hash", ""),
        "name": t.get("name", t.get("hash", "")),
        "queue_position": _queue_position(t),
        "priority": int(t.get("priority") or 0),
        "state": t.get("state", ""),
    }


_RES_2160_RE = re.compile(r"(?<![a-z0-9])(?:2160p|4k|uhd)(?![a-z0-9])")
_RES_1080_RE = re.compile(r"(?<![a-z0-9])1080p(?![a-z0-9])")
_RES_720_RE = re.compile(r"(?<![a-z0-9])720p(?![a-z0-9])")
_RES_480_RE = re.compile(r"(?<![a-z0-9])480p(?![a-z0-9])")
_RES_VR_RE = re.compile(r"(?<![a-z0-9])vr(?:180|360)?(?![a-z0-9])")
_HEVC_RE = re.compile(r"(?<![a-z0-9])(?:hevc|x265|h\.?265)(?![a-z0-9])")
_AVC_RE = re.compile(r"(?<![a-z0-9])(?:x264|h\.?264|avc)(?![a-z0-9])")
_AV1_RE = re.compile(r"(?<![a-z0-9])av1(?![a-z0-9])")

_RES_PATTERNS = {
    "2160p": _RES_2160_RE,
    "4k": _RES_2160_RE,
    "uhd": _RES_2160_RE,
    "1080p": _RES_1080_RE,
    "720p": _RES_720_RE,
    "480p": _RES_480_RE,
}
_HEVC_TOKENS = frozenset({"hevc", "x265", "h265", "h.265"})
_AVC_TOKENS = frozenset({"x264", "h264", "h.264", "avc"})


def _quality_token_matches(name: str, token: str, all_tokens: set[str]) -> bool:
    parts = token.split()
    if len(parts) == 2 and parts[0] in _RES_PATTERNS:
        res_re = _RES_PATTERNS[parts[0]]
        if not res_re.search(name):
            return False
        codec = parts[1]
        if codec in _HEVC_TOKENS:
            return bool(_HEVC_RE.search(name))
        if codec in _AVC_TOKENS:
            if _AVC_RE.search(name):
                return True
            if parts[0] not in all_tokens and not _HEVC_RE.search(name) and not _AV1_RE.search(name):
                return True
            return False
        if codec == "av1":
            return bool(_AV1_RE.search(name))
    if len(parts) == 1:
        if token in _RES_PATTERNS:
            return bool(_RES_PATTERNS[token].search(name))
        if token == "vr":
            return bool(_RES_VR_RE.search(name))
        if token in _HEVC_TOKENS:
            return bool(_HEVC_RE.search(name))
        if token in _AVC_TOKENS:
            return bool(_AVC_RE.search(name))
        if token == "av1":
            return bool(_AV1_RE.search(name))
    return token in name


def _quality_rank(t: dict, quality_order: list[str]) -> int:
    name = f"{t.get('name', '')} {t.get('save_path', '')}".lower()
    normalized = [tok.strip().lower() for tok in quality_order]
    all_tokens = {tok for tok in normalized if tok}
    for idx, token in enumerate(normalized):
        if token and _quality_token_matches(name, token, all_tokens):
            return idx
    return len(quality_order)


def _duplicate_keep_score(
    t: dict,
    queueing_enabled: bool | None,
    quality_order: list[str],
    prefer_debrid: bool,
) -> tuple:
    queue_position = _queue_position(t)
    if queueing_enabled is not False and queue_position is not None:
        queue_score = 10**9 - queue_position
    elif queueing_enabled is False:
        queue_score = -int(t.get("added_on") or 0)
    else:
        priority = int(t.get("priority") or 0)
        queue_score = priority if priority > 0 else -10**9
    quality_score = _quality_rank(t, quality_order) if prefer_debrid else len(quality_order)
    return (
        1 if _is_complete(t) else 0,
        1 if t.get("force_start") is True else 0,
        float(t.get("progress") or 0),
        int(t.get("num_seeds") or 0),
        -quality_score,
        queue_score,
        int(t.get("added_on") or 0),
    )


def _duplicate_key(t: dict) -> str:
    name = t.get("name", "")
    if not name:
        return ""
    name = name.lower()
    name = re.sub(r"\[[^\]]+\]|\([^)]*\)", " ", name)
    name = re.sub(r"\b(2160p|1080p|720p|480p|x264|x265|hevc|h264|h265|web[-_. ]?dl|bluray|remux)\b", " ", name)
    name = re.sub(r"\.[a-z0-9]{2,5}$", " ", name)
    name = re.sub(r"[^a-z0-9]+", " ", name).strip()
    return name


def _similarity(left: str, right: str) -> float:
    if not left or not right:
        return 0
    return SequenceMatcher(None, left, right).ratio()


def _duplicate_groups(torrents: list[dict], min_similarity: float = 0.9) -> list[list[dict]]:
    """Cluster incomplete torrents by normalized-title similarity."""
    keyed: list[tuple[str, dict]] = []
    for torrent in torrents:
        if _is_complete(torrent):
            continue
        key = _duplicate_key(torrent)
        if key:
            keyed.append((key, torrent))

    exact: dict[str, list[dict]] = {}
    for key, torrent in keyed:
        exact.setdefault(key, []).append(torrent)

    reps: list[tuple[str, list[dict]]] = [(key, items) for key, items in exact.items()]
    clusters: list[list[dict]] = []
    for key, items in reps:
        matched = False
        for cluster in clusters:
            if _similarity(key, cluster[0]["_qbx_dup_key"]) >= min_similarity:
                cluster.extend(items)
                matched = True
                break
        if not matched:
            head = dict(items[0])
            head["_qbx_dup_key"] = key
            clusters.append([head, *items[1:]])

    out: list[list[dict]] = []
    for cluster in clusters:
        cleaned = [{k: v for k, v in t.items() if k != "_qbx_dup_key"} for t in cluster]
        if len(cleaned) > 1:
            out.append(cleaned)
    return out


def _policy_mode(
    health_bootstrap_deferred: bool,
    queue_confirmation_waiting: int,
    frontier_blocked: int,
    pending_count: int,
) -> str:
    if health_bootstrap_deferred:
        return "boot deferred"
    if queue_confirmation_waiting:
        return "queue confirming"
    if frontier_blocked:
        return "queue frontier blocked"
    if pending_count:
        return "ready"
    return "idle"


def _result_proxy_files(result) -> list[dict]:
    """Extract normalized ``{name, size, url, locked_link}`` rows from a debrid result."""
    out: list[dict] = []
    for f in getattr(result, "files", None) or []:
        url = str(getattr(f, "url", "") or "").strip()
        locked_link = str(getattr(f, "locked_link", "") or "").strip()
        if not url and not locked_link:
            continue
        out.append(
            {
                "name": str(getattr(f, "name", "") or ""),
                "size": int(getattr(f, "size", 0) or 0),
                "url": url,
                "locked_link": locked_link,
            }
        )
    return out


def _has_tag(t: dict, tag: str) -> bool:
    return tag in {s.strip() for s in (t.get("tags") or "").split(",") if s.strip()}


def _is_debrid_url(url: str) -> bool:
    lowered = (url or "").lower()
    return any(marker in lowered for marker in _DEBRID_URL_MARKERS)


def _needs_debrid_webseeds(t: dict) -> bool:
    """True when this torrent must carry a live debrid HTTP source."""
    if _has_tag(t, TAG_SKIP):
        return False
    return str(t.get("state") or "") not in _SKIP_DEBRID_ENSURE_STATES


class _Organizer:
    def __init__(self, cfg, quality_order: list[str]) -> None:
        self._cfg = cfg
        self._quality_order = quality_order

    def target_relpath(self, torrent: dict, file_name: str) -> Path:
        stem = Path(file_name).stem
        ext = Path(file_name).suffix
        parsed = self._parse_media(torrent.get("name", ""), stem, ext)
        if parsed["season"] is not None and parsed["episode"] is not None:
            template = self._cfg.episode_template
        else:
            template = self._cfg.rename_template
        formatted = template.format(
            title=parsed["title"],
            year=parsed["year"],
            season=parsed["season"] or 0,
            episode=parsed["episode"] or 0,
            quality=parsed["quality"],
            ext=parsed["ext"],
        )
        return _safe_template_path(formatted)

    def _parse_media(self, torrent_name: str, file_stem: str, ext: str) -> dict:
        source = " ".join(part for part in [torrent_name, file_stem] if part).lower()
        season = episode = None
        match = re.search(r"\bs(\d{1,2})e(\d{1,2})\b", source, re.I)
        if match:
            season = int(match.group(1))
            episode = int(match.group(2))
        year = ""
        year_match = re.search(r"\b(19\d{2}|20\d{2})\b", source)
        if year_match:
            year = year_match.group(1)
        quality = _quality_token(source, self._quality_order)
        title = _clean_title(torrent_name, season is not None, year, quality)
        return {
            "title": title,
            "year": year,
            "season": season,
            "episode": episode,
            "quality": quality,
            "ext": ext,
        }


def _quality_token(source: str, quality_order: list[str]) -> str:
    source = source.lower()
    for q in quality_order:
        token = q.strip().lower()
        if token and token in source:
            return q
    return "other"


def _clean_title(name: str, is_episode: bool, year: str, quality: str) -> str:
    text = name.lower()
    text = re.sub(r"\.[a-z0-9]{2,5}$", " ", text)
    text = re.sub(r"\b(19\d{2}|20\d{2})\b", " ", text)
    text = re.sub(r"\bs\d{1,2}e\d{1,2}\b", " ", text)
    text = re.sub(r"\b(2160p|1080p|720p|480p|x264|x265|hevc|h264|h265|web[-_. ]?dl|bluray|remux|hdr|dv)\b", " ", text)
    text = re.sub(r"[\[\](){}_.-]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        text = "unnamed"
    return " ".join(part.capitalize() for part in text.split())


def _safe_template_path(formatted: str) -> Path:
    parts = [safe_filename(part) for part in formatted.replace("\\", "/").split("/") if part not in ("", ".", "..")]
    return Path(*parts) if parts else Path("unnamed")


def _safe_download_relpath(name: str) -> Path:
    parts = [safe_filename(part) for part in name.replace("\\", "/").split("/") if part not in ("", ".", "..")]
    return Path(*parts) if parts else Path("download.bin")
