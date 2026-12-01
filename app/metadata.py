"""Show and movie metadata + poster artwork service (TVmaze, TMDB, TheTVDB) with local disk cache."""
from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
from pathlib import Path

import httpx

log = logging.getLogger("dvr.meta")
ENV_PATH = Path(__file__).resolve().parent.parent / ".env"


def _env_value(name: str) -> str:
    val = (os.environ.get(name) or "").strip()
    if val:
        return val
    if ENV_PATH.is_file():
        try:
            for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                if k.strip() == name:
                    return v.strip().strip('"').strip("'")
        except OSError:
            pass
    return ""

TVMAZE_BASE = "https://api.tvmaze.com"
TMDB_BASE = "https://api.themoviedb.org/3"
TMDB_IMG = "https://image.tmdb.org/t/p/w500"
TVDB_BASE = "https://api4.thetvdb.com/v4"
USER_AGENT = "ReatTV/1.0 (metadata)"
HTML_TAG_RE = re.compile(r"<[^>]+>")


def norm_key(title: str) -> str:
    return re.sub(r"\s+", " ", (title or "").strip().lower())


def strip_html(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", HTML_TAG_RE.sub("", text)).strip()


def recording_kind(rec: dict) -> str:
    """Determine effective classification: 'show', 'movie', or 'unclassified'."""
    explicit = rec.get("media_type")
    if explicit in ("show", "movie", "unclassified"):
        return explicit
    if rec.get("series_id") or rec.get("season") is not None or rec.get("episode") is not None:
        return "show"
    return "unclassified"


class MetadataService:
    def __init__(self, store, artwork_dir: Path, *, client: httpx.Client | None = None):
        self.store = store
        self.artwork_dir = Path(artwork_dir)
        self.artwork_dir.mkdir(parents=True, exist_ok=True)
        self._client = client
        self._lock = threading.RLock()
        self._tvdb_token: str | None = None
        self._tvdb_token_exp: float = 0.0

    def _http(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=10, follow_redirects=True)
        return self._client

    def artwork_path(self, key: str) -> Path | None:
        if not key or not re.fullmatch(r"[a-f0-9]{16,64}\.(jpg|jpeg|png|webp)", key):
            return None
        p = self.artwork_dir / key
        return p if p.is_file() else None

    def cache_image(self, url: str | None) -> str | None:
        """Download an image URL to local artwork_dir and return its filename key, or None."""
        if not url or not url.startswith(("http://", "https://")):
            return None
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
        for ext in ("jpg", "png", "webp"):
            existing = self.artwork_dir / f"{digest}.{ext}"
            if existing.is_file():
                return existing.name
        try:
            r = self._http().get(url)
            if r.status_code != 200 or len(r.content) < 256:
                return None
            ctype = (r.headers.get("content-type") or "").lower()
            ext = "png" if "png" in ctype else "webp" if "webp" in ctype else "jpg"
            target = self.artwork_dir / f"{digest}.{ext}"
            tmp = target.with_suffix(".tmp")
            tmp.write_bytes(r.content)
            tmp.replace(target)
            return target.name
        except httpx.HTTPError as e:
            log.info("artwork fetch failed (%s): %s", url, type(e).__name__)
            return None

    # ---------- Search providers ----------

    def _search_tvmaze(self, query: str) -> list[dict]:
        try:
            r = self._http().get(f"{TVMAZE_BASE}/search/shows", params={"q": query})
            if r.status_code != 200:
                return []
            out = []
            for item in r.json()[:8]:
                s = item.get("show") or {}
                img = s.get("image") or {}
                poster_url = img.get("medium") or img.get("original") or ""
                premiered = s.get("premiered") or ""
                out.append({
                    "provider": "tvmaze",
                    "external_id": str(s.get("id", "")),
                    "media_type": "show",
                    "title": s.get("name") or "",
                    "year": premiered[:4] if len(premiered) >= 4 else "",
                    "genres": s.get("genres") or [],
                    "overview": strip_html(s.get("summary")),
                    "poster_url": poster_url,
                })
            return out
        except (httpx.HTTPError, ValueError) as e:
            log.info("tvmaze search failed: %s", type(e).__name__)
            return []

    def _tmdb_auth(self) -> tuple[dict[str, str], dict[str, str]]:
        key = (self.store.get_setting("tmdb_api_key") or "").strip() or _env_value("TMDB_API_KEY")
        token = _env_value("TMDB_READ_TOKEN")
        if token and not (self.store.get_setting("tmdb_api_key") or "").strip():
            return {"Authorization": f"Bearer {token}"}, {}
        if key:
            return {}, {"api_key": key}
        return {}, {}

    def _search_tmdb(self, query: str, media_type: str = "multi", lang: str = "de-DE") -> list[dict]:
        hdrs, extra = self._tmdb_auth()
        if not hdrs and not extra:
            return []
        endpoint = "/search/tv" if media_type == "show" else "/search/movie" if media_type == "movie" else "/search/multi"
        try:
            r = self._http().get(f"{TMDB_BASE}{endpoint}", params={"query": query, "language": lang, **extra}, headers=hdrs)
            if r.status_code != 200:
                return []
            out = []
            for item in (r.json().get("results") or [])[:8]:
                mt = item.get("media_type")
                if mt == "person":
                    continue
                kind = "movie" if (media_type == "movie" or mt == "movie") else "show"
                title = item.get("name") or item.get("title") or ""
                date = item.get("first_air_date") or item.get("release_date") or ""
                poster = item.get("poster_path")
                out.append({
                    "provider": "tmdb",
                    "external_id": str(item.get("id", "")),
                    "media_type": kind,
                    "title": title,
                    "year": date[:4] if len(date) >= 4 else "",
                    "genres": [],
                    "overview": (item.get("overview") or "").strip(),
                    "poster_url": f"{TMDB_IMG}{poster}" if poster else "",
                })
            return out
        except (httpx.HTTPError, ValueError) as e:
            log.info("tmdb search failed: %s", type(e).__name__)
            return []

    def _tvdb_headers(self) -> dict[str, str] | None:
        key = (self.store.get_setting("thetvdb_api_key") or "").strip() or _env_value("THETVDB_API_KEY")
        if not key:
            return None
        with self._lock:
            if self._tvdb_token and time.time() < self._tvdb_token_exp:
                return {"Authorization": f"Bearer {self._tvdb_token}"}
            try:
                r = self._http().post(f"{TVDB_BASE}/login", json={"apikey": key})
                if r.status_code != 200:
                    return None
                token = ((r.json().get("data") or {}).get("token")) or ""
                if not token:
                    return None
                self._tvdb_token = token
                self._tvdb_token_exp = time.time() + 20 * 86400
                return {"Authorization": f"Bearer {token}"}
            except (httpx.HTTPError, ValueError):
                return None

    def _search_thetvdb(self, query: str, media_type: str = "multi") -> list[dict]:
        hdrs = self._tvdb_headers()
        if not hdrs:
            return []
        params: dict[str, str] = {"query": query}
        if media_type == "show":
            params["type"] = "series"
        elif media_type == "movie":
            params["type"] = "movie"
        try:
            r = self._http().get(f"{TVDB_BASE}/search", params=params, headers=hdrs)
            if r.status_code != 200:
                return []
            out = []
            for item in (r.json().get("data") or [])[:8]:
                t = item.get("type")
                if t not in ("series", "movie"):
                    continue
                kind = "movie" if t == "movie" else "show"
                trans = item.get("translations") or {}
                overview = trans.get("deu") or trans.get("eng") or item.get("overview") or ""
                out.append({
                    "provider": "thetvdb",
                    "external_id": str(item.get("tvdb_id") or item.get("id") or ""),
                    "media_type": kind,
                    "title": item.get("name") or "",
                    "year": str(item.get("year") or "")[:4],
                    "genres": item.get("genres") or [],
                    "overview": overview.strip(),
                    "poster_url": item.get("image_url") or item.get("thumbnail") or "",
                })
            return out
        except (httpx.HTTPError, ValueError) as e:
            log.info("thetvdb search failed: %s", type(e).__name__)
            return []

    def search(self, query: str, media_type: str = "multi", provider: str = "auto") -> list[dict]:
        q = (query or "").strip()
        if not q:
            return []
        results: list[dict] = []
        if provider in ("auto", "tmdb"):
            results.extend(self._search_tmdb(q, media_type))
        if provider in ("auto", "thetvdb"):
            results.extend(self._search_thetvdb(q, media_type))
        if provider in ("auto", "tvmaze") and media_type != "movie":
            results.extend(self._search_tvmaze(q))
        return results

    def ensure_show_meta(self, title: str, *, fetch_online: bool = True) -> dict:
        """Return stored show metadata; optionally auto-fetch from providers if missing."""
        key = norm_key(title)
        existing = self.store.get_show_meta(key)
        if existing:
            return existing
        base = {"key": key, "title": title, "overview": "", "year": "", "genres": [],
                "poster_key": "", "poster_url": "", "provider": "", "external_id": ""}
        if not fetch_online or not key:
            return base
        hits = self.search(title, media_type="show", provider="auto")
        if hits:
            hit = hits[0]
            poster_key = self.cache_image(hit.get("poster_url")) or ""
            base.update({
                "title": hit.get("title") or title,
                "overview": hit.get("overview") or "",
                "year": hit.get("year") or "",
                "genres": hit.get("genres") or [],
                "poster_url": hit.get("poster_url") or "",
                "poster_key": poster_key,
                "provider": hit.get("provider") or "",
                "external_id": hit.get("external_id") or "",
            })
            self.store.set_show_meta(key, base)
        return base

    def save_show_meta(self, title_or_key: str, fields: dict) -> dict:
        key = norm_key(title_or_key)
        cur = self.store.get_show_meta(key) or {"key": key, "title": title_or_key}
        merged = dict(cur)
        for k in ("title", "overview", "year", "genres", "poster_url", "provider", "external_id"):
            if k in fields and fields[k] is not None:
                merged[k] = fields[k]
        poster_url = fields.get("poster_url")
        if poster_url:
            cached = self.cache_image(poster_url)
            if cached:
                merged["poster_key"] = cached
        elif fields.get("poster_url") == "":
            merged["poster_key"] = ""
        self.store.set_show_meta(key, merged)
        return merged
