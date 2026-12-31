"""Estructuras de datos compartidas."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Seed:
    """Datos de partida (sitio de origen o etiquetas/nombre del archivo existente)."""

    title: str
    artists: list[str]
    album: str | None = None
    year: str | None = None
    duration: float = 0.0
    source_url: str | None = None
    explicit: bool = False                 # letra explícita (el sitio de origen la marca): ITUNESADVISORY=1
    thumbnails: list[str] = field(default_factory=list)   # de mayor a menor calidad
    embedded_cover: bytes | None = None                    # modo --path
    reversible: str = ""                   # «A» de un título «A - B»: podría ser «Título - Artista»

    @property
    def main_artist(self) -> str:
        return self.artists[0] if self.artists else ""


@dataclass
class Metadata:
    title: str = ""
    artist: str = ""                       # crédito completo: "A feat. B"
    artists: list[str] = field(default_factory=list)
    album: str | None = None
    album_artist: str | None = None
    year: str | None = None
    track: int | None = None
    track_total: int | None = None
    disc: int | None = None
    disc_total: int | None = None
    genre: str | None = None
    isrc: str | None = None
    label: str | None = None
    source_url: str | None = None

    mb_recording_id: str | None = None
    mb_release_id: str | None = None
    mb_release_group_id: str | None = None
    mb_release_track_id: str | None = None
    mb_artist_ids: list[str] = field(default_factory=list)
    mb_album_artist_ids: list[str] = field(default_factory=list)
    acoustid_id: str | None = None
    discogs_release_id: int | None = None

    lyrics: str | None = None
    lyrics_synced: bool = False
    explicit: bool = False                 # ITUNESADVISORY=1 (del sitio de origen o marcada a mano)
    rg_track_gain: float | None = None
    rg_track_peak: float | None = None
    rg_album_gain: float | None = None
    rg_album_peak: float | None = None
    cover: bytes | None = None             # JPEG cuadrado

    # El release elegido es una compilación/DJ-mix o de otro artista: su álbum no es confiable
    album_weak: bool = False

    # Para el reporte final
    identified_by: str = "semilla"
    cover_source: str | None = None


@dataclass
class Choice:
    """Un candidato que el usuario puede elegir con --pick."""

    kind: str                      # "mb" | "discogs" | "seed" | "url"
    label: str
    recording_id: str | None = None
    release_id: str | None = None  # release de MusicBrainz
    discogs_id: int | None = None
