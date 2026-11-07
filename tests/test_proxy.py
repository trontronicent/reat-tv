import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.playlist import Channel
from app.proxy import (CAST_HLS, CAST_TS, DEFAULT_UA, probe_content_type, proxy_response,
                       proxy_url, rewrite_m3u8, upstream_headers)

CH = Channel(id="abc123abc123", name="T", url="http://up.example/live.m3u8",
             user_agent="UA/1", referrer="http://ref.example/")
BASE = "http://up.example/live/index.m3u8"


def test_proxy_url_quotes_everything():
    assert proxy_url("http://a/b?x=1&y=2", "cid") == "/p?u=http%3A%2F%2Fa%2Fb%3Fx%3D1%26y%3D2&c=cid"


def test_rewrite_relative_and_absolute_segments():
    text = "#EXTM3U\n#EXT-X-VERSION:3\n#EXTINF:4,\nseg1.ts\n#EXTINF:4,\nhttp://cdn.example/a.ts?t=1\n"
    out = rewrite_m3u8(text, BASE, "cid").splitlines()
    assert out[0] == "#EXTM3U"
    assert out[1] == "#EXT-X-VERSION:3"
    assert out[3] == proxy_url("http://up.example/live/seg1.ts", "cid")
    assert out[5] == proxy_url("http://cdn.example/a.ts?t=1", "cid")


def test_rewrite_uri_attributes():
    text = '#EXT-X-KEY:METHOD=AES-128,URI="key.bin"\n#EXT-X-MAP:URI="init.mp4"\nseg.m4s\n'
    out = rewrite_m3u8(text, BASE, "cid").splitlines()
    assert out[0] == f'#EXT-X-KEY:METHOD=AES-128,URI="{proxy_url("http://up.example/live/key.bin", "cid")}"'
    assert f'URI="{proxy_url("http://up.example/live/init.mp4", "cid")}"' in out[1]


def test_rewrite_master_playlist_and_trailing_newline():
    text = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nlow/index.m3u8\n"
    out = rewrite_m3u8(text, BASE, "cid")
    assert out.endswith("\n")
    assert proxy_url("http://up.example/live/low/index.m3u8", "cid") in out


def test_upstream_headers():
    assert upstream_headers(CH) == {"User-Agent": "UA/1", "Referer": "http://ref.example/"}
    assert upstream_headers(None) == {"User-Agent": DEFAULT_UA}


def make(handler, url=CH.url):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
    app = FastAPI()

    @app.get("/t")
    async def t():
        return await proxy_response(client, url, CH)

    @app.get("/probe")
    async def probe():
        return {"ct": await probe_content_type(client, url, CH)}

    return TestClient(app)


def hls_response(_req):
    return httpx.Response(200, headers={"content-type": "application/vnd.apple.mpegurl"},
                          content=b"#EXTM3U\n#EXTINF:4,\nseg1.ts\n")


def test_m3u8_rewritten_and_headers_sent():
    seen = {}

    def h(req):
        seen.update(req.headers)
        return hls_response(req)

    r = make(h).get("/t")
    assert r.status_code == 200
    assert "/p?u=http%3A%2F%2Fup.example%2Fseg1.ts&c=abc123abc123" in r.text
    assert seen["user-agent"] == "UA/1"
    assert seen["referer"] == "http://ref.example/"


def test_hidden_m3u8_with_wrong_content_type_is_rewritten():
    def h(_req):
        return httpx.Response(200, headers={"content-type": "application/octet-stream"},
                              content=b"#EXTM3U\n#EXTINF:4,\nseg1.ts\n")

    r = make(h, "http://up.example/play.php?id=1").get("/t")
    assert "/p?u=" in r.text


def test_raw_stream_is_passed_through():
    body = b"\x47" + b"x" * 5000

    def h(_req):
        return httpx.Response(200, headers={"content-type": "video/mp2t"}, content=body)

    r = make(h, "http://up.example/stream").get("/t")
    assert r.content == body
    assert r.headers["content-type"].startswith("video/mp2t")


def test_upstream_error_becomes_502():
    r = make(lambda _r: httpx.Response(404)).get("/t")
    assert r.status_code == 502


def test_unreachable_becomes_502():
    def h(_req):
        raise httpx.ConnectError("down")

    assert make(h).get("/t").status_code == 502


def test_probe_content_type():
    assert make(hls_response).get("/probe").json() == {"ct": CAST_HLS}
    raw = lambda _r: httpx.Response(200, headers={"content-type": "video/mp2t"}, content=b"\x47" * 100)
    assert make(raw, "http://up.example/stream").get("/probe").json() == {"ct": CAST_TS}


def test_rewrite_survives_a_line_with_a_stray_bracket():
    text = "#EXTM3U\n#EXTINF:4,\nhttp://[broken/a.ts\n#EXTINF:4,\nseg2.ts\n"
    out = rewrite_m3u8(text, BASE, "cid").splitlines()
    assert proxy_url("http://up.example/live/seg2.ts", "cid") in out
    assert not any("broken" in line for line in out)
