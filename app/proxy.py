from __future__ import annotations

import logging
import re
from urllib.parse import quote, urljoin, urlsplit

import httpx
from fastapi import HTTPException
from fastapi.responses import Response, StreamingResponse

from app.playlist import Channel

log = logging.getLogger("proxy")

DEFAULT_UA = "VLC/3.0.20 LibVLC/3.0.20"
HLS_TYPE = "application/vnd.apple.mpegurl"
CAST_HLS = "application/x-mpegURL"
CAST_TS = "video/mp2t"
URI_ATTR_RE = re.compile(r'URI="([^"]*)"')


def proxy_url(target: str, channel_id: str) -> str:
    return f"/p?u={quote(target, safe='')}&c={channel_id}"


def _join(base_url: str, ref: str) -> str | None:
    """urljoin that survives junk: a stray '[' in a playlist line raises 'Invalid IPv6 URL'."""
    try:
        return urljoin(base_url, ref)
    except ValueError:
        log.warning("Playlist line skipped, not a valid URL: %.120r", ref)
        return None


def rewrite_m3u8(text: str, base_url: str, channel_id: str) -> str:
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            out.append(line)
        elif s.startswith("#"):
            def repl(m):
                u = _join(base_url, m.group(1))
                return m.group(0) if u is None else f'URI="{proxy_url(u, channel_id)}"'
            out.append(URI_ATTR_RE.sub(repl, line))
        else:
            u = _join(base_url, s)
            if u is not None:       # an unusable line is dropped, the rest of the playlist still plays
                out.append(proxy_url(u, channel_id))
    return "\n".join(out) + "\n"


def upstream_headers(channel: Channel | None) -> dict:
    h = {"User-Agent": (channel.user_agent if channel and channel.user_agent else DEFAULT_UA)}
    if channel and channel.referrer:
        h["Referer"] = channel.referrer
    return h


def is_local_target(url: str, channel: Channel | None) -> bool:
    """Does the address point at this PC itself (loopback, 0.0.0.0, link-local)? Otherwise, via /p, every service on
    this machine would be reachable by anyone on the network. If the source is the channel itself on this PC (e.g. a
    local UDP converter), it stays allowed."""
    import ipaddress
    host = (urlsplit(url).hostname or "").lower()
    if host == "localhost":
        local = True
    else:
        try:
            ip = ipaddress.ip_address(host)
            local = ip.is_loopback or ip.is_unspecified or ip.is_link_local
        except ValueError:
            local = False
    if not local or channel is None:
        return local
    own = urlsplit(channel.url)
    return (own.hostname or "").lower() != host or own.port != urlsplit(url).port


def _looks_like_m3u8(url: str, content_type: str) -> bool:
    return urlsplit(url).path.lower().endswith(".m3u8") or "mpegurl" in content_type.lower()


async def _open(client: httpx.AsyncClient, url: str, channel: Channel | None) -> httpx.Response:
    try:
        r = await client.send(client.build_request("GET", url, headers=upstream_headers(channel)),
                              stream=True)
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Quelle antwortet nicht ({e.__class__.__name__})") from e
    if r.status_code >= 400:
        await r.aclose()
        raise HTTPException(502, f"Quelle antwortet mit Status {r.status_code}")
    return r


async def proxy_response(client: httpx.AsyncClient, url: str, channel: Channel | None) -> Response:
    r = await _open(client, url, channel)
    cid = channel.id if channel else ""
    ct = r.headers.get("content-type", "")
    it = r.aiter_bytes()
    try:
        first = await anext(it, b"")
        if _looks_like_m3u8(str(r.url), ct) or first.lstrip().startswith(b"#EXTM3U"):
            rest = b"".join([c async for c in it])
            await r.aclose()
            text = (first + rest).decode("utf-8", "replace")
            return Response(rewrite_m3u8(text, str(r.url), cid), media_type=HLS_TYPE,
                            headers={"Cache-Control": "no-store"})
    except httpx.HTTPError as e:
        await r.aclose()
        raise HTTPException(502, f"Quelle antwortet nicht ({e.__class__.__name__})") from e

    async def body():
        try:
            yield first
            async for chunk in it:
                yield chunk
        finally:
            await r.aclose()

    return StreamingResponse(body(), media_type=ct or "application/octet-stream",
                             headers={"Cache-Control": "no-store"})


async def probe_content_type(client: httpx.AsyncClient, url: str, channel: Channel | None) -> str:
    """Cast content type: HLS if the source delivers a playlist, otherwise MPEG-TS."""
    r = await _open(client, url, channel)
    try:
        ct = r.headers.get("content-type", "")
        first = await anext(r.aiter_bytes(), b"")
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Quelle antwortet nicht ({e.__class__.__name__})") from e
    finally:
        await r.aclose()
    if _looks_like_m3u8(str(r.url), ct) or first.lstrip().startswith(b"#EXTM3U"):
        return CAST_HLS
    return CAST_TS
