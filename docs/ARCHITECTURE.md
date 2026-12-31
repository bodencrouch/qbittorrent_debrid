# Architecture

qbx is a local daemon plus a web UI. Nothing here talks to the public internet except debrid APIs, optional metadata caches, and optional GitHub update checks.

## Two integration paths

The same qBittorrent instance can be driven by two separate things. This repository is one of them.

| Path | What it is | When it runs |
|------|-----------|--------------|
| **qbx** (this repo) | A daemon on `127.0.0.1:8484` with its own Control Shell, sync loop, and state dir | Continuously, while the daemon is up |
| **qui automation toolkit** | One-shot scripts in `~/dotfiles/qui-automation`, driven by qui's External Programs and Workflow rules, qBittorrent autorun hooks, and systemd timers | Per event, or when a timer fires |

The boundary:

- The toolkit lives in another repository and is documented there. Its internals are out of scope here.
- Nothing is shared between the two. They are separate implementations of the same rules — debrid offload, per-file stall detection, webseed validation, download-only, deduplication.
- qbx keeps its state in `~/.config/qbx`. The toolkit keeps its own state in `~/.config/qui-automation`. Neither reads the other's files.
- Both reach qBittorrent over its WebAPI; the toolkit goes through qui's qBittorrent-compatible proxy.

If both are installed against one qBittorrent instance, both can act on the same torrent, and nothing coordinates the order. Tags do not tell them apart either: qbx writes `qbx-*` tags, and the toolkit's default tag prefix is also `qbx`. Read the qbx event log to confirm which actions were qbx's.

## Pieces

```
Desktop launcher (bin/qbx)
        │
        ▼
FastAPI daemon (qbx serve)  ←→  qBittorrent WebAPI
        │                            │
        ├── Control Shell (/)        └── webseeds / renameFile / …
        ├── Vendored qBT UI (/qbt/)
        ├── Interceptor (policy loop)
        ├── Cross-link service (hardlink dupes)
        ├── Matcher / automation
        └── Event bus → SSE + desktop notifications
```

| Piece | Job |
|-------|-----|
| **Launcher / tray** | Start or reuse the daemon; open a PyQt6 window with the Control Shell |
| **Server** | REST + SSE + static UI on loopback (default `127.0.0.1:8484`) |
| **Interceptor** | Decide which torrents get debrid help; inject webseeds |
| **File stall ledger** | Track per-file progress so qbx knows which files stopped moving |
| **Debrid manager** | Real-Debrid / AllDebrid / Premiumize.me with priority order |
| **Cross-link service** | Hardlink a finished copy into another torrent that still lacks it |
| **Matcher** | Manual size rematch; optional content-hash placement |
| **Storage service** | Single-flight content-duplicate scans; hardlink / quarantine reclaim |
| **Config store** | Encrypted secrets in `~/.config/qbx/config.toml` |
| **Integration contract** | Path/disk/qBittorrent checks; hard fails block mutating APIs (409) |
| **Attention feed** | Aggregates contract + storage signals for the Overview queue |

## Control Shell information architecture

- **Overview** is the default surface: needs-attention queue, integration health summary, interceptor monitor, matcher activity.
- **Torrents** and **Storage** are separate workspaces; storage scans are independent of the active torrent.
- **Settings** holds configuration; contract snoozes apply to soft warnings only.
- When `server.api_token` is set, `/api/health` stays public for liveness but exposes `attention_requires_token`; `/api/attention` requires the token.

## Interceptor read path

The interceptor keeps an in-memory snapshot of qBittorrent's delta sync (`sync/maindata`), refreshed every `interceptor.sync_poll_seconds`. Scans read that snapshot instead of listing torrents:

- The stalled-queue walk iterates the snapshot instead of paging `torrents/info?limit=1&offset=k` once per torrent.
- The queue frontier is computed from snapshot rows in blocking states.
- The health scan and the manual duplicates scan read the snapshot once it is populated and has completed at least one sync.
- The drain-queue connectivity probe is skipped while a qBittorrent call succeeded within three sync polls. When it is stale, qbx calls `app/version` rather than listing torrents.

Snapshot rows can be a sync poll old, so qbx does spend a few targeted per-torrent calls on the torrent it is about to act on: one `torrents/info?hashes=…` to confirm it is still stalled (skipped when you force the intercept yourself), and one `torrents/files` to read the wanted file set. Those are per-candidate costs, not per-library ones.

Each of those paths keeps an API fallback for **degraded mode** — when sync has never delivered data. In degraded mode the queue walk pages `torrents/info` one torrent at a time, the frontier issues two small filtered queries, and the health scan fetches the category in full. Degraded mode is correct but costs far more qBittorrent calls, which is what made large libraries crawl before the snapshot path existed.

Two more limits keep call volume down:

- Full policy passes driven by sync batches are debounced by `interceptor.policy_min_interval_seconds`. A batch that adds or removes torrents runs at once. Manual scans and the health scan do not go through this path and are never debounced. A skipped pass emits `policy.pass.debounced`.
- Per-torrent webseed URL lookups are cached for `interceptor.webseed_cache_seconds`. qbx drops a torrent's entry whenever it adds or removes webseeds for that torrent, and when the torrent disappears.

## Stall model

A file counts as stalled once its progress has not moved for `interceptor.stall_after_seconds` (default 86400, one day).

- Multi-file torrents get per-file progress recorded in `file-stall-ledger.json` in the qbx state dir. Samples come from one `torrents/files` call per torrent, only for torrents already in a stalled state, capped by `interceptor.file_stall_sample_budget_per_pass` and taken oldest-sampled-first, with a five-minute floor per torrent. qbx never sweeps the whole library for file progress.
- Single-file torrents, and torrents not sampled yet, fall back to the torrent's inactivity age from the snapshot measured against the same threshold.
- New ledger rows are backdated to the torrent's `last_activity`, so an already-stalled library does not wait an extra full day after the first sample.
- Offload order is first-come-first-served by the time each file first went stalled. Queue order breaks ties. Ledger rows are pruned when the torrent leaves qBittorrent.

## Delivery modes

- **webseed** (default) — inject unrestricted HTTP URLs into the torrent; qBittorrent downloads them.
- **download** — in-process downloader, kept as a compatibility fallback when a URL is a bad webseed.

## Per-file debrid requests

qbx asks a provider for the files qBittorrent still wants, not for the whole torrent. The wanted set is the files with priority above 0 and progress below 1, read with one `torrents/files` call for the torrent being handled.

- Real-Debrid receives an explicit file-id list in `selectFiles`. qbx falls back to `files=all` when there is no wanted set, when RD's file listing cannot be read, or when no RD file matched — and logs the reason each time.
- AllDebrid and Premiumize.me cache whole torrents. For those, qbx narrows the returned link set instead, so only wanted files are unrestricted and injected. If nothing matches, it returns the full set and logs that.
- Matching compares normalized paths and basenames, and requires equal size when both sides report one.

## Webseed validation on state change

When a torrent enters `downloading`, `stalledDL`, `queuedDL`, or `forcedDL`, or restarts out of `stoppedDL` / `pausedDL`, qbx re-checks its webseeds:

- Only torrents with qbx webseed involvement are checked — the `qbx-webseed` tag or remembered URLs.
- Up to eight URLs are HEAD-checked. Dead URLs are removed, then qbx re-resolves from the provider if it still has the content.
- `interceptor.webseed_validate_budget_per_pass` caps torrents per event batch. `interceptor.webseed_validate_cooldown_seconds` stops the same torrent being re-checked too often.
- A failed check emits `webseed.validate.dead`.

## Download-only enforcement

`interceptor.download_only` is on by default. qbx does not seed.

- On webseed injection and on completion, qbx sets that torrent's share limits to ratio 0, seeding time 0, and inactive seeding time 0, with the `Stop` action. The `shareLimitAction` field is only sent to WebAPI 2.11 and newer; the other fields always go out.
- Every policy pass stops torrents seen in `uploading`, `stalledUP`, `queuedUP`, or `forcedUP`. It emits `download_only.stopped`. The budget is `interceptor.download_only_stop_budget_per_pass`, with a five-minute floor before the same torrent is stopped again. `stoppedUP`, `pausedUP`, and `checkingUP` are left alone.
- That sweep covers every torrent in the snapshot, not only qbx-managed ones. Set `interceptor.download_only = false` if you seed on purpose.
- qbx never enables super seeding and never sets an upload limit. qBittorrent reads an upload limit of 0 as *unlimited*, so it is not a way to stop uploading.

## Cross-torrent file linking

When the same content sits in two torrents, `qbx/engine/cross_link.py` hardlinks the finished copy into the torrent that still lacks it, so both share one inode.

Two triggers:

- **Automatic** — the completion reconcile passes newly finished hashes to the service. It looks for same-size wanted-incomplete files in its catalog and links up to `cross_link.link_budget_per_pass` per pass.
- **Manual** — "Find file on disk…" in the Control Shell torrent menu, backed by `POST /api/torrents/{hash}/locate-links` and `POST /api/torrents/{hash}/apply-link`.

The catalog (`cross-link-catalog.json`) is fed only from `torrents/files` responses the interceptor already fetched. The manual search also walks the `content_dupes` roots (falling back to `matcher.folders`), using size as the prefilter and a cached blake2b digest to confirm.

Write-safety rules, all enforced in `link_file`:

- The source must be complete and readable, exactly the target file's size, and it must hash successfully. Incomplete files are never a source.
- The target file must hold no verified data — progress 0, or the file on disk is absent or zero bytes. A full-size copy that hashes identical may be replaced by a link, which is plain dedupe. Anything else stops with `target_partial` and nothing is written.
- Cross-filesystem links are skipped with `exdev`. qbx never copies the file instead.
- The target torrent is stopped before the link. If the target's internal filename differs, qbx renames it through `torrents/renameFile` first, keeping the subfolder.
- After linking, qbx rechecks the target and waits up to `cross_link.recheck_timeout_seconds`. The torrent restarts **only** when the recheck reports that file complete. An unconfirmed recheck leaves the torrent stopped and unregistered.
- On success qbx tags the torrent `qbx-linked` and applies the download-only share limits. Links are recorded in `cross-link-registry.json`; every link and skip is appended to `cross-link-audit.jsonl`.
- If anything fails after the stop, qbx restores the torrent's previous running state.

Per-key defaults live in [CONFIGURATION.md](CONFIGURATION.md).

## Metadata handoff

If qBittorrent is stuck without a file tree (`metaDL` / missing metadata), qbx can download a matching `.torrent` from configured URL templates (`{hash}` / `{HASH}`) before injecting webseeds. Hosts that resolve to loopback or link-local are refused; private LAN caches (RFC1918) stay allowed on purpose.

## Safety defaults

- Bind to loopback
- Only plain `stalledDL` past a timer by default
- A file must sit a full day without progress before qbx offloads it
- Respect queue frontier so active torrents are not jumped
- Skip private torrents when configured
- Update checks never apply packages automatically
- Duplicate reclaim keeps at least one copy per group, refuses protected roots, and quarantines deletions instead of unlinking them
- Cross-torrent links only ever use a complete, hashed source, and the target torrent stays stopped until a recheck confirms the file

## Related code

- `qbx/contract.py` — integration contract checks
- `qbx/attention.py` — attention item aggregation
- `qbx/server.py` — HTTP surface
- `qbx/engine/interceptor.py` — policy loop, snapshot reads, download-only enforcement
- `qbx/engine/file_stall.py` — per-file stall ledger
- `qbx/engine/cross_link.py` — cross-torrent duplicate-file linking
- `qbx/debrid/manager.py` — provider rotation and per-file link narrowing
- `qbx/engine/metadata.py` — torrent cache fetch + SSRF checks
- `qbx/engine/content_dedupe.py` — content grouping, keeper rules, safe reclaim, quarantine
- `qbx/storage.py` — cancellable scan job + reclaim orchestration
- `qbx/web/matcher/` — Control Shell source
