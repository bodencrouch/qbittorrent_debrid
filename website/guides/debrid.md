# Debrid flow

## Happy path

1. A torrent stalls (or you nudge / intercept it).  
2. The interceptor checks stall timers, queue frontier, category filters, and private-torrent rules.  
3. qbx works out which files qBittorrent still wants and still lacks.  
4. Providers run in priority order (AllDebrid / Real-Debrid / Premiumize.me), and get asked for those files only.  
5. Public HTTP links are injected as **webseeds**; qBittorrent resumes.  

If qBittorrent has no metadata yet, **metadata handoff** can fetch a matching `.torrent` from configured caches first.

## When a torrent counts as stalled

A file has to sit a full day without progress before qbx offloads it. That is `interceptor.stall_after_seconds`, default `86400`.

- Multi-file torrents get per-file progress tracked in a ledger. qbx samples `torrents/files` for stalled torrents only, a few per pass, oldest first.
- Single-file torrents use the torrent's own inactivity age instead.
- Offload order is first-come-first-served by when each file first went stalled — not by queue position and not by add date.

Set `interceptor.stall_after_seconds = 0` to drop this gate and fall back to the shorter `stalled_min_minutes` check.

## Per-file requests

qbx asks for the files with priority above 0 and progress below 1, not the whole torrent.

- Real-Debrid gets an explicit file-id list. If RD's file listing cannot be read, or nothing matches, qbx falls back to selecting all files and logs why.
- AllDebrid and Premiumize.me cache whole torrents, so qbx narrows the links it injects instead.

## Webseeds are re-checked

When a torrent enters a download state or restarts, qbx HEAD-checks the webseeds it added. Dead URLs are removed, then re-resolved from the provider if it still holds the content. Look for `webseed.validate.dead` in the event log.

## qbx does not seed

`interceptor.download_only` is on by default. qbx sets share limits to ratio `0` with the **Stop** action on injection and on completion, and stops torrents it sees seeding. It never sets an upload limit — qBittorrent reads `0` there as *unlimited*.

The seeding sweep covers every torrent qbx can see, not just the ones it manages. Turn it off with `interceptor.download_only = false`.

## Delivery modes

| Mode | Behavior |
|------|----------|
| `webseed` (default) | Inject URLs; client downloads |
| `download` | In-process downloader (compatibility fallback) |

## Manual actions

From the UI or CLI: nudge a policy pass, force intercept, skip auto, retry after a failure. See the [CLI](/cli/) page.

The torrent context menu also has **Find file on disk…**, which looks for a finished copy of a wanted file elsewhere on disk and hardlinks it in. See [Control Shell](./control-shell).
