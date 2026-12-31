# Troubleshooting

## Control Shell says “not built” (503)

Rebuild and reinstall:

```bash
cd qbx/web/matcher && npm ci && npm run build
./scripts/install-local.sh
qbx --stop && qbx --no-open
```

Installers should fail early if `dist/index.html` is missing. If you run from a git checkout, make sure the daemon is using the **venv** package, not a shadowed workspace import.

## Tray will not start

```bash
qbx-tray --check
# Fedora: sudo dnf install python3-pyqt6 python3-pyqt6-webengine
```

Needs a graphical session.

## Update check says source not configured

Set GitHub owner/repo under Settings → Application (comboboxes list upstream + forks), or in `updates.source_owner` / `updates.source_repo`.

## Debrid never runs

Defaults only touch plain `stalledDL` past a timer and respect the queue frontier. Try a manual nudge/intercept, confirm providers are enabled, and check the event log.

Since the per-file stall model landed, there is a second gate: a wanted file must sit `interceptor.stall_after_seconds` (default 86400, one day) without progress. A torrent that has been stalled for twenty minutes will not be offloaded. Lower the value, or set it to `0` to fall back to the shorter `stalled_min_minutes` check.

Order is first-stalled-first, so a torrent near the top of your queue can wait behind an older stalled one.

## qBittorrent bogs down when the interceptor is on

The interceptor reads its queue scans from qBittorrent's delta-sync snapshot, so scanning does not scale with library size. It only pages `torrents/info` one torrent at a time when sync has never delivered data — the degraded fallback. On a large library that fallback is what pins qBittorrent's CPU.

Check that qbx is syncing:

```bash
curl -s http://127.0.0.1:8484/api/interceptor/status | python3 -m json.tool | grep last_sync
```

`last_sync_at` should be a recent timestamp and `last_sync_rid` above 0. If both stay at 0, sync never delivered and qbx is on the fallback — fix the qBittorrent connection rather than tuning the interceptor. (`/api/health` carries a trimmed stats block without these fields.) Add `-H "X-API-Token: …"` when `server.api_token` is set.

You can also raise `interceptor.policy_min_interval_seconds` (default 30) to space out full policy passes. Skipped passes log `policy.pass.debounced` at debug level.

## Torrents keep getting stopped

`interceptor.download_only` is on by default and qbx stops anything it sees seeding — `uploading`, `stalledUP`, `queuedUP`, `forcedUP`. That sweep covers every torrent qbx can see, not only the ones it manages. The event log shows `download_only.stopped`.

If you seed on purpose, set `interceptor.download_only = false`. It applies without a restart.

## A torrent stayed stopped after a link

Cross-torrent linking stops the target torrent, hardlinks the file, then rechecks. It restarts the torrent only when the recheck confirms the file is complete. An unconfirmed recheck leaves it stopped on purpose, so bad pieces never download over a shared inode.

Look for `crosslink.unconfirmed` in the event log and `crosslink_recheck_unconfirmed` in `cross-link-audit.jsonl`. Force a recheck yourself in qBittorrent and start the torrent if it looks right. Raise `cross_link.recheck_timeout_seconds` (default 900) if the recheck is just slow on large files.

## Find file on disk skipped my file

The skip reason is in the toast and in `cross-link-audit.jsonl`:

| Reason | Meaning |
|--------|---------|
| `exdev` | The copy is on another filesystem. Hardlinks cannot cross one, and qbx will not copy instead. |
| `target_partial` | The torrent already holds data for that file. qbx only proceeds when the copy is byte-identical. |
| `source_size_mismatch` | The candidate is not exactly the file's size. |
| `target_complete` / `file_not_wanted` | Nothing to do for that file. |
| `rename_failed:…` | The internal rename collided. qbx restarted the torrent and changed nothing. |

## Notifications never appear

Need `notify-send` on PATH, notifications enabled in Settings, and an allowlisted event (for example `intercept.done`). `QBX_DISABLE_NOTIFICATIONS=1` forces silence.
