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


class UrlBody(BaseModel):
    url: str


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
