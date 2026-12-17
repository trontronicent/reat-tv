"""Multi-list fallback pool, list priority, manual overrides, and stream failover."""
import httpx

from app.fallbacks import FAIL_COOLDOWN, FallbackPool, _list_cache_path
from app.playlist import Playlist
from app.store import Store

PRIMARY_M3U = (
    '#EXTM3U\n'
    '#EXTINF:-1 tvg-id="TELE5.de@SD",TELE 5 (576p)\n'
    'https://dead.example/tele5/index.m3u8\n'
)
BACKUP_A = (
    '#EXTM3U\n'
    '#EXTINF:-1 tvg-id="tele5.de@SD",tele5 D\n'
    'https://backup-a.example/tele5.m3u8\n'
    '#EXTINF:-1 tvg-id="tele5.de",tele5 HD scrambled\n'
    'https://drm.example/browser-dash-VMX/tele5.mpd\n'
)
BACKUP_B = (
    '#EXTM3U\n'
    '#EXTINF:-1,Tele 5 HD\n'
    'https://backup-b.example/tele5.m3u8\n'
)


def _setup_pool(tmp_path):
    t = [1000.0]
    store = Store(tmp_path / "store.json")
    f_main = tmp_path / "main.m3u"
    f_main.write_text(PRIMARY_M3U, encoding="utf-8")
    pl = Playlist(str(f_main), tmp_path / "cache.m3u")
    pl.refresh(force=True)
    store.set_setting("saved_lists", [
        {"url": str(f_main)},
        {"url": "https://lists.example/a.m3u"},
        {"url": "https://lists.example/b.m3u"},
    ])
    remote = {"https://lists.example/a.m3u": BACKUP_A, "https://lists.example/b.m3u": BACKUP_B}
    pool = FallbackPool(store, pl, tmp_path / "lists", fetcher=lambda u: remote[u], clock=lambda: t[0])
    pool.warm_saved_lists()
    return store, pl, pool, t


def test_matches_fallbacks_by_tvg_and_name_and_skips_drm(tmp_path):
    _, pl, pool, _ = _setup_pool(tmp_path)
    ch = pl.channels[0]
    cands = pool.candidates(ch)
    urls = [c["url"] for c in cands]
    assert urls == ["https://backup-a.example/tele5.m3u8", "https://backup-b.example/tele5.m3u8"]


def test_manual_order_and_block_override_auto_priority(tmp_path):
    store, pl, pool, _ = _setup_pool(tmp_path)
    ch = pl.channels[0]
    store.set_fallbacks(ch.id, order=["https://backup-b.example/tele5.m3u8"], blocked=["https://backup-a.example/tele5.m3u8"])
    cands = pool.candidates(ch)
    assert [c["url"] for c in cands] == ["https://backup-b.example/tele5.m3u8"]
    all_cands = pool.candidates(ch, include_blocked=True)
    assert len(all_cands) == 2 and all_cands[1]["blocked"] is True


def test_failover_keeps_channel_id_and_recovers_after_cooldown_or_reset(tmp_path):
    _, pl, pool, t = _setup_pool(tmp_path)
    ch = pl.channels[0]
    assert pool.resolve(ch).url == ch.url

    nxt = pool.report_failure(ch, ch.url)
    assert nxt is not None and nxt.id == ch.id and nxt.url == "https://backup-a.example/tele5.m3u8"
    assert pool.active_info(ch.id)["url"] == "https://backup-a.example/tele5.m3u8"

    nxt2 = pool.report_failure(ch, nxt.url)
    assert nxt2 is not None and nxt2.id == ch.id and nxt2.url == "https://backup-b.example/tele5.m3u8"

    t[0] += FAIL_COOLDOWN + 1
    assert pool.resolve(ch).url == ch.url
    assert pool.active_info(ch.id) is None

    pool.report_failure(ch, ch.url)
    assert pool.active_info(ch.id) is not None
    pool.reset(ch.id)
    assert pool.resolve(ch).url == ch.url and pool.active_info(ch.id) is None


def test_api_list_order_fallback_settings_and_stream_failover(env, tmp_path):
    dead_primary = PRIMARY_M3U.replace("https://dead.example/tele5/index.m3u8", "https://dead.example/forbidden/tele5/index.m3u8")
    env.lists["text"] = dead_primary
    env.client.post("/api/playlist", json={"url": "http://l/main.m3u"})
    ch_row = env.client.get("/api/channels").json()[0]
    cid = ch_row["id"]

    env.store.set_setting("saved_lists", [
        {"url": "http://l/main.m3u"},
        {"url": "http://l/b.m3u"},
        {"url": "http://l/a.m3u"},
    ])
    lists_dir = env.settings.data_dir / "lists"
    lists_dir.mkdir(parents=True, exist_ok=True)
    _list_cache_path(lists_dir, "http://l/a.m3u").write_text(BACKUP_A.replace("tele5.m3u8", "index.m3u8"), encoding="utf-8")
    _list_cache_path(lists_dir, "http://l/b.m3u").write_text(BACKUP_B.replace("tele5.m3u8", "index.m3u8"), encoding="utf-8")

    # Reorder lists so a.m3u comes before b.m3u
    r = env.client.post("/api/lists/order", json={"urls": ["http://l/main.m3u", "http://l/a.m3u", "http://l/b.m3u"]})
    assert r.status_code == 200
    assert [x["url"] for x in r.json()["lists"][:3]] == ["http://l/main.m3u", "http://l/a.m3u", "http://l/b.m3u"]

    # Check fallback candidates API
    fb = env.client.get(f"/api/channels/{cid}/fallbacks").json()
    assert [c["url"] for c in fb["candidates"]] == ["https://backup-a.example/index.m3u8", "https://backup-b.example/index.m3u8"]

    # Primary returns 403 (/forbidden), backup-a returns valid HLS -> /stream/{cid}.m3u8 seamlessly serves backup-a
    resp = env.client.get(f"/stream/{cid}.m3u8")
    assert resp.status_code == 200 and "backup-a.example" in resp.text

    # /api/channels now reports fallback_active
    ch_after = env.client.get("/api/channels").json()[0]
    assert ch_after["fallback_active"]["url"] == "https://backup-a.example/index.m3u8"

    # Manual block of backup-a + reset switches to backup-b on next failure
    r = env.client.post(f"/api/channels/{cid}/fallbacks", json={"order": ["https://backup-b.example/index.m3u8"], "blocked": ["https://backup-a.example/index.m3u8"]})
    assert r.status_code == 200 and r.json()["active"] is None
    resp2 = env.client.get(f"/stream/{cid}.m3u8")
    assert resp2.status_code == 200 and "backup-b.example" in resp2.text


def test_check_stream_with_fallback_marks_channel_online(tmp_path):
    import asyncio
    from app.streamtest import check_stream_with_fallback

    _, pl, pool, _ = _setup_pool(tmp_path)
    ch = pl.channels[0]
    ts_bytes = (b"\x47" + b"\x00" * 187) * 4

    def handler(req: httpx.Request) -> httpx.Response:
        if "dead.example" in str(req.url):
            return httpx.Response(441, headers={"server": "Parking/1.0"})
        if str(req.url).endswith(".m3u8"):
            return httpx.Response(200, text="#EXTM3U\n#EXTINF:2.0,\nseg1.ts\n",
                                  headers={"content-type": "application/vnd.apple.mpegurl"})
        return httpx.Response(200, content=ts_bytes, headers={"content-type": "video/mp2t"})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await check_stream_with_fallback(c, ch, pool, primary=ch)

    res = asyncio.run(go())
    assert res["ok"] is True
    assert pool.active_info(ch.id)["url"] == "https://backup-a.example/tele5.m3u8"
