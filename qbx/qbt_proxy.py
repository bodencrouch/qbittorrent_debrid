"""Serve the vendored qBittorrent WebUI and reverse-proxy its WebAPI.

The official WebUI expects ``/api/v2`` on the same origin. qbx mounts the
static tree under ``/qbt/`` and proxies ``/qbt/api/v2/*`` (and ``/api/v2/*``)
to the configured qBittorrent instance.

Fixes applied for embedding under ``/qbt/``:

* Rewrite ``Referer`` / ``Origin`` to the upstream qBittorrent URL (CSRF).
* Strip ``QBT_TR(...)QBT_TR[CONTEXT=...]`` markers (normally done by qbt's
  C++ translator) so English source strings render.
* Rewrite ``Set-Cookie`` path so the SID works for the proxied origin.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit

import httpx
from fastapi import Request, Response
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse

log = logging.getLogger("qbx.qbt_proxy")

WEB_DIR = Path(__file__).parent / "web" / "qbittorrent"
PRIVATE = WEB_DIR / "private"
PUBLIC = WEB_DIR / "public"

_CACHE_ID = hashlib.sha1(str(time.time()).encode()).hexdigest()[:10]

# Processed HTML/JS/CSS keyed by (path, mtime, inject flag, bootstrap).
_STATIC_CACHE: dict[tuple, tuple[float, str, str]] = {}

# Same pattern qBittorrent's WebApplication uses.
_TR_RE = re.compile(
    r"QBT_TR\((([^\)]|\)(?!QBT_TR))+)\)QBT_TR\[CONTEXT=([a-zA-Z_][a-zA-Z0-9_]*)\]"
)


def _subst(text: str, *, lang: str = "en") -> str:
    text = text.replace("${LANG}", lang).replace("${CACHEID}", _CACHE_ID)
    # Drop translation wrappers; keep the English source text.
    return _TR_RE.sub(r"\1", text)


def resolve_webui_file(path: str) -> Path | None:
    """Map a /qbt/… path to a file under private/ or public/."""
    rel = path.lstrip("/")
    if not rel or rel.endswith("/"):
        rel = (rel + "index.html") if rel else "index.html"
    for root in (PRIVATE, PUBLIC):
        candidate = (root / rel).resolve()
        try:
            candidate.relative_to(root.resolve())
        except ValueError:
            continue
        if candidate.is_file():
            return candidate
    return None


def _rewrite_set_cookie(value: str, *, cookie_path: str = "/") -> str:
    """Normalize upstream Set-Cookie for the qbx origin."""
    parts = [p.strip() for p in value.split(";")]
    if not parts:
        return value
    out = [parts[0]]
    for part in parts[1:]:
        lower = part.lower()
        if lower.startswith("path="):
            out.append(f"Path={cookie_path}")
        elif lower.startswith("domain="):
            continue  # drop Domain so cookie binds to the qbx host
        else:
            out.append(part)
    if not any(p.lower().startswith("path=") for p in out[1:]):
        out.append(f"Path={cookie_path}")
    return "; ".join(out)


async def proxy_qbt_api(request: Request, upstream_base: str, subpath: str) -> Response:
    """Forward a request to qBittorrent ``/api/v2/{subpath}``.

    Responses are streamed. Buffering ``sync/maindata`` for a large library
    used to pin the WebUI until the whole JSON was in RAM twice, which made
    every toolbar click look dead (the in-flight sync dropped the refresh).
    """
    base = upstream_base.rstrip("/") + "/"
    url = urljoin(base, f"api/v2/{subpath.lstrip('/')}")
    if request.url.query:
        url = f"{url}?{request.url.query}"

    upstream = urlsplit(upstream_base)
    upstream_origin = f"{upstream.scheme}://{upstream.netloc}"

    headers = {
        k: v for k, v in request.headers.items()
        if k.lower() not in {
            "host",
            "content-length",
            "connection",
            "referer",
            "origin",
            "cookie",  # rebuild from request.cookies below
        }
    }
    # qBittorrent CSRF: Referer must match the WebUI origin (port 8084 here).
    headers["Referer"] = upstream_origin + "/"
    headers["Origin"] = upstream_origin
    if request.cookies:
        headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in request.cookies.items())

    body = await request.body()
    client: httpx.AsyncClient = request.app.state.qbx_proxy_client
    try:
        req = client.build_request(
            request.method,
            url,
            content=body if body else None,
            headers=headers,
        )
        upstream_resp = await client.send(req, stream=True)
    except httpx.RequestError as exc:
        log.warning("qBittorrent proxy error: %s", exc)
        return Response(content=f"qBittorrent unreachable: {exc}", status_code=502)

    excluded = {
        "content-encoding",
        "content-length",
        "transfer-encoding",
        "connection",
        "set-cookie",
    }
    out_headers = {
        k: v for k, v in upstream_resp.headers.items()
        if k.lower() not in excluded
    }

    async def _body():
        try:
            async for chunk in upstream_resp.aiter_bytes(64 * 1024):
                yield chunk
        finally:
            await upstream_resp.aclose()

    response = StreamingResponse(
        _body(),
        status_code=upstream_resp.status_code,
        headers=out_headers,
        media_type=upstream_resp.headers.get("content-type"),
    )
    for cookie in upstream_resp.headers.get_list("set-cookie"):
        response.headers.append("set-cookie", _rewrite_set_cookie(cookie, cookie_path="/"))
    return response


def _inject_tags(bootstrap: dict | None) -> str:
    """Stylesheet + bootstrap payload + script, in that order.

    The bootstrap tag lets the injected script know things it cannot discover
    from the DOM (notably whether an API token is required) without an extra
    round trip. It is inert JSON, not executable, and carries nothing secret.
    """
    version = str((bootstrap or {}).get("version") or "dev")
    # Cache-bust on version so a stale script never outlives an upgrade.
    cache = quote(version, safe="")
    tags = [f'<link rel="stylesheet" href="/qbx/inject.css?v={cache}">']
    if bootstrap is not None:
        payload = json.dumps(bootstrap).replace("<", "\\u003c")
        tags.append(f'<script id="qbx-bootstrap" type="application/json">{payload}</script>')
    tags.append(f'<script src="/qbx/inject.js?v={cache}" defer></script>')
    tags.append(f'<script src="/qbx/qbt-props.js?v={cache}" defer></script>')
    return "\n".join(tags)


def serve_webui_file(
    path: Path,
    *,
    inject_qbx: bool = False,
    bootstrap: dict | None = None,
) -> Response:
    if path.suffix.lower() in {".html", ".htm", ".js", ".css"}:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        cache_key = (
            str(path),
            mtime,
            _CACHE_ID,
            inject_qbx,
            path.name,
            json.dumps(bootstrap, sort_keys=True) if bootstrap else "",
        )
        cached = _STATIC_CACHE.get(cache_key)
        if cached is not None:
            processed, media = cached[1], cached[2]
            if path.suffix.lower() in {".html", ".htm"}:
                return HTMLResponse(processed)
            return Response(content=processed, media_type=media)

        raw = path.read_text(encoding="utf-8", errors="replace")
        processed = _subst(raw)
        if path.suffix.lower() in {".html", ".htm"} and inject_qbx and path.name == "index.html" and "</body>" in processed:
            # Only ever inject into the top-level document, never into
            # views/*.html or the popup fragments (addtorrent.html, rename.html,
            # ...). Those are loaded over XHR or as small standalone iframe
            # documents and inserted by MochaUI's OWN manual <script>
            # extraction, which evals every matched script's text content
            # regardless of `type` — appending our bootstrap
            # <script type="application/json"> there is not inert, it gets
            # eval()'d as JS ("Unexpected token ':'") and aborts whatever the
            # fragment's own inline script was doing.
            #
            # A body-tag check alone is not a safe substitute for this: a
            # fragment can contain the literal substring "</body>" inside a JS
            # template literal (views/rss.html builds an iframe srcdoc string
            # that way) with no real <body> anywhere in the file, and matching
            # on it corrupts that string instead.
            #
            # Confirmed via views/transferlist.html: unconditional injection
            # broke the torrent table itself — window.qBittorrent.TransferList
            # never got assigned, so its context menu never attached either.
            tags = _inject_tags(bootstrap)
            processed = processed.replace("</body>", f"{tags}\n</body>", 1)
        media = _media_type(path)
        if len(_STATIC_CACHE) > 256:
            _STATIC_CACHE.clear()
        _STATIC_CACHE[cache_key] = (mtime, processed, media)
        if path.suffix.lower() in {".html", ".htm"}:
            return HTMLResponse(processed)
        return Response(content=processed, media_type=media)
    return FileResponse(path)


def _media_type(path: Path) -> str:
    return {
        ".js": "application/javascript",
        ".css": "text/css",
        ".json": "application/json",
        ".svg": "image/svg+xml",
        ".png": "image/png",
        ".ico": "image/x-icon",
    }.get(path.suffix.lower(), "application/octet-stream")


def ensure_proxy_client(app) -> None:
    if getattr(app.state, "qbx_proxy_client", None) is None:
        app.state.qbx_proxy_client = httpx.AsyncClient(
            timeout=httpx.Timeout(120.0, connect=10.0),
            follow_redirects=False,
            verify=False,
        )


async def close_proxy_client(app) -> None:
    client = getattr(app.state, "qbx_proxy_client", None)
    if client is not None:
        await client.aclose()
        app.state.qbx_proxy_client = None
