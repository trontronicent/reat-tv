"""Request bodies of the HTTP interface."""
from __future__ import annotations

from pydantic import BaseModel


class IdBody(BaseModel):
    id: str


class ExtendedTestBody(BaseModel):
    id: str
    duration: float = 60.0


class IdsBody(BaseModel):
    ids: list[str]


class FavBody(BaseModel):
    id: str
    on: bool


class RenameBody(BaseModel):
    id: str
    name: str


class ReplaceBody(BaseModel):
    old: str
    new: str


class UrlBody(BaseModel):
    url: str


class UrlsBody(BaseModel):
    urls: list[str]


class FallbacksBody(BaseModel):
    order: list[str] = []
    blocked: list[str] = []


class FilterBody(BaseModel):
    name: str
    q: str = ""
    country: str = ""
    group: str = ""
    health: str = ""


class PlaybackBody(BaseModel):
    id: str | None = None
    mode: str | None = None
    encoder: str | None = None
    as_default: bool = False


class ModeBody(BaseModel):
    mode: str


class PlexAddressBody(BaseModel):
    ip: str = ""          # empty = automatic


class NetworkBody(BaseModel):
    id: str
    allowed: bool


class AutostartBody(BaseModel):
    enabled: bool


class QualityBody(BaseModel):
    target: str
    tier: str
    height: int | str = 0


class ViewingBody(BaseModel):
    client: str
    id: str | None = None


class VolumeBody(BaseModel):
    level: float


class LoggingBody(BaseModel):
    level: str
    max_mb: int = 5
    files: int = 3


class BoxBody(BaseModel):
    host: str = ""
    name: str = ""


class EpgSourcesBody(BaseModel):
    order: list[str]
    enabled: list[str]


class CountriesBody(BaseModel):
    countries: list[str]


class RecordingBody(BaseModel):
    channel_id: str
    title: str
    start: int
    stop: int
    source: str = "manual"
    pad_start_min: int | None = None
    pad_end_min: int | None = None


class SeriesBody(BaseModel):
    channel_id: str
    title: str
    match: str = "exact"          # "exact" or "prefix" (title starts with)
    new_only: bool = False
    keep: int = 0                 # keep the newest N recordings, 0 = all


class SeriesPatchBody(BaseModel):
    paused: bool | None = None
    match: str | None = None
    new_only: bool | None = None
    keep: int | None = None


class DvrSettingsBody(BaseModel):
    dvr_dir: str | None = None
    pad_start_min: int | None = None
    pad_end_min: int | None = None
    detect_ads: bool | None = None
    detect_markers: bool | None = None
    auto_skip_ads: bool | None = None
    auto_skip_preroll: bool | None = None
    auto_skip_intro: bool | None = None
    auto_skip_credits: bool | None = None
    tmdb_api_key: str | None = None
    thetvdb_api_key: str | None = None
    retry_threshold: int | None = None
    retry_max: int | None = None
    compress_hevc: bool | None = None


class RecordingMetaPatchBody(BaseModel):
    title: str | None = None
    media_type: str | None = None       # "show" | "movie" | "unclassified"
    series_title: str | None = None
    season: int | None = None
    episode: int | None = None
    sub_title: str | None = None
    desc: str | None = None
    year: str | None = None
    genres: list[str] | None = None
    poster_url: str | None = None
    provider: str | None = None
    external_id: str | None = None


class ShowMetaPatchBody(BaseModel):
    key: str
    title: str | None = None
    overview: str | None = None
    year: str | None = None
    genres: list[str] | None = None
    poster_url: str | None = None
    provider: str | None = None
    external_id: str | None = None
