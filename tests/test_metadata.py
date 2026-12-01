"""Tests for app/metadata.py: classification, provider search, and local artwork caching."""
from __future__ import annotations

import httpx

from app.metadata import MetadataService, recording_kind
from app.store import Store


def test_recording_kind():
    assert recording_kind({"title": "News"}) == "unclassified"
    assert recording_kind({"title": "Stargate", "series_id": "abc"}) == "show"
    assert recording_kind({"title": "Stargate", "season": 4}) == "show"
    assert recording_kind({"title": "Inception", "media_type": "movie"}) == "movie"
    assert recording_kind({"title": "X", "series_id": "abc", "media_type": "movie"}) == "movie"


def test_metadata_search_providers_and_cache(tmp_path):
    store = Store(tmp_path / "store.json")
    store.set_setting("tmdb_api_key", "tmdb-test-key")
    store.set_setting("thetvdb_api_key", "tvdb-test-key")

    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 300

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "api.tvmaze.com/search/shows" in url:
            return httpx.Response(200, json=[{
                "show": {"id": 42, "name": "Stargate SG-1", "premiered": "1997-07-27",
                         "genres": ["Science-Fiction"], "summary": "<p>Sci-Fi series.</p>",
                         "image": {"medium": "https://img.example/sg1.png"}}
            }])
        if "api.themoviedb.org/3/search/movie" in url:
            return httpx.Response(200, json={"results": [{
                "id": 27205, "title": "Inception", "release_date": "2010-07-16",
                "overview": "Dream heist.", "poster_path": "/inc.jpg"
            }]})
        if "api4.thetvdb.com/v4/login" in url:
            return httpx.Response(200, json={"data": {"token": "tok123"}})
        if "api4.thetvdb.com/v4/search" in url:
            return httpx.Response(200, json={"data": [{
                "tvdb_id": "72449", "type": "series", "name": "Stargate SG-1",
                "year": "1997", "translations": {"deu": "Das Stargate"}, "image_url": "https://img.example/tvdb.png"
            }]})
        if "img.example/" in url:
            return httpx.Response(200, content=png_bytes, headers={"content-type": "image/png"})
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    svc = MetadataService(store, tmp_path / "posters", client=client)

    tvmaze_hits = svc.search("Stargate", media_type="show", provider="tvmaze")
    assert len(tvmaze_hits) == 1
    assert tvmaze_hits[0]["title"] == "Stargate SG-1"
    assert tvmaze_hits[0]["overview"] == "Sci-Fi series."

    tmdb_hits = svc.search("Inception", media_type="movie", provider="tmdb")
    assert len(tmdb_hits) == 1
    assert tmdb_hits[0]["media_type"] == "movie"
    assert tmdb_hits[0]["year"] == "2010"

    tvdb_hits = svc.search("Stargate", media_type="show", provider="thetvdb")
    assert len(tvdb_hits) == 1
    assert tvdb_hits[0]["overview"] == "Das Stargate"

    meta = svc.ensure_show_meta("Stargate SG-1", fetch_online=True)
    assert meta["poster_key"].endswith(".png")
    assert svc.artwork_path(meta["poster_key"]).read_bytes() == png_bytes
