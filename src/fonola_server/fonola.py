"""Biblioteca para Fonola (el reproductor): índice con etiquetas, estado del usuario y escritura de estrellas.

El servidor es la fuente de verdad:

- **Índice** (`fonola.db`, SQLite en FONOLA_DATA): una fila por archivo de audio con sus etiquetas. El
  escaneo es incremental: solo se vuelven a leer los archivos cuyo tamaño o fecha cambió.
- **ID estable** por canción (`id`): no es la ruta, porque los archivos se renombran y se mueven. Si un archivo
  desaparece y aparece otro con el mismo audio (`ahash`, huella del audio sin etiquetas) es un
  movimiento y conserva su id. Si en la misma ruta cambia el audio (se reemplazó por una mejor
  versión), también lo conserva: las estrellas y reproducciones siguen con la canción.
- **Estado** (estrellas, reproducciones): llega como eventos de los dispositivos (`POST /events`, con
  id propio para no contarlos dos veces). Para las estrellas gana el cambio más reciente.
- **Estrellas en los archivos**: solo el servidor las escribe (POPM de Windows Media Player, la misma
  convención que AIMP: 1/64/128/196/255; RATING 0–100 en FLAC/Ogg). Si un archivo cambia de
  calificación por fuera (otro reproductor) y es más nuevo que lo guardado, se importa.
- **Revisiones**: cada cambio sube un contador global; los clientes piden `?since=<rev>` y reciben solo
  lo que cambió (y los ids borrados).
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import sqlite3
import threading
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from fonola_server.config import DATA

AUDIO = (".mp3", ".m4a", ".mp4", ".opus", ".ogg", ".flac", ".wav", ".aac", ".wma")
POPM_EMAIL = "Windows Media Player 9 Series"
POPM_VALUES = {1: 1, 2: 64, 3: 128, 4: 196, 5: 255}
SAMPLE = 65536          # bytes por muestra de la huella del audio
SCAN_EVERY = 15 * 60    # segundos entre escaneos automáticos
WRITE_DELAY = 90        # segundos de calma antes de escribir estrellas (por si se cambia varias veces)
DB_PATH = DATA / "fonola.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (
    id TEXT PRIMARY KEY, path TEXT UNIQUE NOT NULL, size INTEGER, mtime REAL, ahash TEXT,
    title TEXT, artist TEXT, album TEXT, albumartist TEXT, year TEXT, track INTEGER, disc INTEGER,
    genre TEXT, duration REAL, bitrate INTEGER, format TEXT,
    rg_track REAL, rg_album REAL, rg_track_peak REAL, rg_album_peak REAL,
    lyrics INTEGER DEFAULT 0, cover INTEGER DEFAULT 0, file_rating INTEGER DEFAULT 0, explicit INTEGER DEFAULT 0,
    cue_in REAL, cue_out REAL,
    added REAL, rev INTEGER, deleted INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS tracks_rev ON tracks(rev);
CREATE INDEX IF NOT EXISTS tracks_ahash ON tracks(ahash);
CREATE TABLE IF NOT EXISTS state (
    id TEXT PRIMARY KEY, rating INTEGER DEFAULT 0, rating_ts REAL DEFAULT 0, rating_dev TEXT,
    plays INTEGER DEFAULT 0, skips INTEGER DEFAULT 0, last_played REAL
);
CREATE TABLE IF NOT EXISTS events (
    eid TEXT PRIMARY KEY, track TEXT, kind TEXT, value REAL, ts REAL, device TEXT, received REAL
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS playlists (
    id TEXT PRIMARY KEY, name TEXT, tracks TEXT, updated REAL, deleted INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS translations (
    track TEXT, lang TEXT, lines TEXT, by TEXT, ts REAL, PRIMARY KEY (track, lang)
);
CREATE TABLE IF NOT EXISTS letras_ia (
    track TEXT PRIMARY KEY, estado TEXT, pct INTEGER DEFAULT 0, msg TEXT, ts REAL
);
CREATE TABLE IF NOT EXISTS papelera (
    file TEXT PRIMARY KEY, track TEXT, path TEXT, ts REAL
);
"""

# Prefijo del idioma en las peticiones pendientes: así pedir de nuevo no borra una traducción que ya existe
_PEDIDA = "?"
LETRA_IA_ATORADA = 180      # segundos sin noticias de la PC para volver a ofrecer una letra a medias

# Columnas que viajan al cliente (en este orden: la respuesta es compacta, una lista por pista)
FIELDS = ("id", "path", "title", "artist", "album", "albumartist", "year", "track", "disc", "genre",
          "duration", "bitrate", "format", "rg_track", "rg_album", "rg_track_peak", "rg_album_peak",
          "lyrics", "cover", "ahash", "size", "added", "rating", "plays", "last_played", "skips", "explicit",
          "cue_in", "cue_out")
# Los campos de antes de «explicit», para clientes viejos
FIELDS_V1 = FIELDS[:26]


# ---------------------------------------------------------------------------
# Lectura de archivos
# ---------------------------------------------------------------------------

def audio_region(path: Path) -> tuple[int, int]:
    """(inicio, fin) de los bytes de audio, sin etiquetas: ID3v2 al principio, ID3v1/APE al final (MP3)
    y bloques de metadatos (FLAC). En otros formatos, el archivo entero."""
    size = path.stat().st_size
    start, end = 0, size
    with open(path, "rb") as f:
        head = f.read(10)
        if head[:3] == b"ID3" and len(head) == 10:
            n = (head[6] << 21) | (head[7] << 14) | (head[8] << 7) | head[9]
            start = 10 + n + (10 if head[5] & 0x10 else 0)
        elif head[:4] == b"fLaC":
            pos = 4
            f.seek(pos)
            while True:
                h = f.read(4)
                if len(h) < 4:
                    break
                pos += 4 + int.from_bytes(h[1:4], "big")
                f.seek(pos)
                if h[0] & 0x80:      # último bloque de metadatos
                    break
            start = pos
        if path.suffix.lower() == ".mp3" and size - start > 256:
            f.seek(size - 128)
            if f.read(3) == b"TAG":
                end -= 128
            f.seek(end - 32)
            ape = f.read(32)
            if ape[:8] == b"APETAGEX":
                end -= int.from_bytes(ape[12:16], "little") + (32 if ape[23] & 0x80 else 0)
    return start, max(start, end)


def audio_hash(path: Path) -> str:
    """Huella barata del audio: largo + 3 muestras (inicio, mitad, final) de la región sin etiquetas.
    Cambiar etiquetas o portada no la cambia; otro audio (otra codificación) sí."""
    start, end = audio_region(path)
    length = end - start
    h = hashlib.blake2b(length.to_bytes(8, "little"), digest_size=12)
    with open(path, "rb") as f:
        for off in sorted({start, start + max(0, length // 2 - SAMPLE // 2), max(start, end - SAMPLE)}):
            f.seek(off)
            h.update(f.read(min(SAMPLE, end - off)))
    return h.hexdigest()


def popm_to_stars(v: int) -> int:
    """Rangos de Windows/MusicBee (los mismos que usa listas-estrellas)."""
    if v <= 0:
        return 0
    if v < 32:
        return 1
    if v < 96:
        return 2
    if v < 160:
        return 3
    if v < 224:
        return 4
    return 5


def _num(v) -> int | None:
    try:
        return int(str(v).split("/")[0].strip() or 0) or None
    except (ValueError, TypeError):
        return None


def _gain(v) -> float | None:
    try:
        return float(str(v).replace("dB", "").strip())
    except (ValueError, TypeError):
        return None


@dataclass
class Meta:
    title: str = ""
    artist: str = ""
    album: str = ""
    albumartist: str = ""
    year: str = ""
    track: int | None = None
    disc: int | None = None
    genre: str = ""
    duration: float = 0.0
    bitrate: int = 0
    format: str = ""
    rg_track: float | None = None
    rg_album: float | None = None
    rg_track_peak: float | None = None
    rg_album_peak: float | None = None
    lyrics: int = 0        # 0 sin letra, 1 sin sincronizar, 2 sincronizada
    cover: bool = False
    rating: int = 0
    explicit: bool = False     # ITUNESADVISORY=1 (o rtng de MP4)


_TIMESTAMP = re.compile(r"\[\d{1,3}:\d{2}")


def synced_text(text: str) -> bool:
    """¿La letra trae marcas de tiempo tipo LRC ([mm:ss…])?"""
    return bool(_TIMESTAMP.search(text[:4000]))


def _lyrics_kind(text: str) -> int:
    return 0 if not text.strip() else (2 if synced_text(text) else 1)


def _lrc_kind(path: Path) -> int | None:
    """Tipo de letra del .lrc de al lado (manda sobre la incrustada), o None si no hay."""
    lrc = path.with_suffix(".lrc")
    if not lrc.is_file():
        return None
    try:
        return _lyrics_kind(lrc.read_text("utf-8", "replace")) or 1
    except OSError:
        return 1


def lyrics_kind(path: Path) -> int:
    """0 sin letra, 1 sin sincronizar, 2 sincronizada (sin leer el resto de las etiquetas)."""
    k = _lrc_kind(path)
    if k is not None:
        return k
    import mutagen
    from mutagen.id3 import ID3

    try:
        f = mutagen.File(path)
    except Exception:  # noqa: BLE001
        return 0
    tags = getattr(f, "tags", None) if f is not None else None
    if isinstance(tags, ID3):
        if tags.getall("SYLT"):
            return 2
        u = tags.getall("USLT")
        return _lyrics_kind(u[0].text) if u else 0
    if tags is not None and hasattr(tags, "keys"):
        for k in tags.keys():  # noqa: SIM118
            if k.lower() in ("lyrics", "unsyncedlyrics", "\xa9lyr"):
                v = tags[k]
                return _lyrics_kind(str(v[0] if isinstance(v, list) else v))
    return 0


def read_meta(path: Path) -> Meta:
    """Etiquetas que le importan al reproductor, en cualquier formato que lea mutagen."""
    import mutagen
    from mutagen.id3 import ID3

    m = Meta(format=path.suffix.lower().lstrip("."))
    try:
        f = mutagen.File(path)
    except Exception:  # noqa: BLE001 - archivo dañado: se indexa con el nombre
        f = None
    if f is not None and f.info is not None:
        m.duration = float(getattr(f.info, "length", 0) or 0)
        m.bitrate = int(getattr(f.info, "bitrate", 0) or 0) // 1000
    tags = getattr(f, "tags", None) if f is not None else None
    if isinstance(tags, ID3):
        def t(key: str) -> str:
            fr = tags.get(key)
            return str(fr.text[0]) if fr is not None and fr.text else ""

        m.title, m.artist, m.album, m.albumartist = t("TIT2"), t("TPE1"), t("TALB"), t("TPE2")
        m.year = (t("TDRC") or t("TYER"))[:4]
        m.track, m.disc, m.genre = _num(t("TRCK")), _num(t("TPOS")), t("TCON")
        for fr in tags.getall("TXXX"):
            d = (fr.desc or "").lower()
            if d == "replaygain_track_gain":
                m.rg_track = _gain(fr.text[0])
            elif d == "replaygain_album_gain":
                m.rg_album = _gain(fr.text[0])
            elif d == "replaygain_track_peak":
                m.rg_track_peak = _gain(fr.text[0])
            elif d == "replaygain_album_peak":
                m.rg_album_peak = _gain(fr.text[0])
        m.explicit = any(str(fr.text[0]).strip().lower() in ("1", "explicit")
                         for fr in tags.getall("TXXX") if (fr.desc or "").upper() == "ITUNESADVISORY" and fr.text)
        uslt = tags.getall("USLT")
        m.lyrics = 2 if tags.getall("SYLT") else (_lyrics_kind(uslt[0].text) if uslt else 0)
        m.cover = bool(tags.getall("APIC"))
        m.rating = max((popm_to_stars(p.rating) for p in tags.getall("POPM")), default=0)
    elif tags is not None and hasattr(tags, "keys"):
        keys = {k.lower(): k for k in tags.keys()}  # noqa: SIM118 - en Vorbis iterar da (clave, valor)

        def g(*names: str) -> str:
            for n in names:
                if n in keys:
                    v = tags[keys[n]]
                    v = v[0] if isinstance(v, list) and v else v
                    if isinstance(v, tuple):          # MP4 trkn/disk = (n, total)
                        v = v[0]
                    return str(v)
            return ""

        m.title = g("title", "\xa9nam")
        m.artist = g("artist", "\xa9art")
        m.album = g("album", "\xa9alb")
        m.albumartist = g("albumartist", "album artist", "aart")
        m.year = g("date", "year", "\xa9day")[:4]
        m.track, m.disc = _num(g("tracknumber", "trkn")), _num(g("discnumber", "disk"))
        m.genre = g("genre", "\xa9gen")
        m.rg_track, m.rg_album = _gain(g("replaygain_track_gain")), _gain(g("replaygain_album_gain"))
        m.rg_track_peak, m.rg_album_peak = _gain(g("replaygain_track_peak")), _gain(g("replaygain_album_peak"))
        m.lyrics = _lyrics_kind(g("lyrics", "unsyncedlyrics", "\xa9lyr"))
        adv = g("itunesadvisory", "explicit", "----:com.apple.itunes:itunesadvisory", "rtng").strip().lower()
        m.explicit = adv in ("1", "explicit", "b'1'")
        m.cover = bool(getattr(f, "pictures", None)) or "covr" in keys or "metadata_block_picture" in keys
        r = g("rating", "fmps_rating")
        if r:
            try:
                v = float(r)
                m.rating = round(v * 5) if "fmps_rating" in keys and "rating" not in keys else (
                    round(v / 20) if v > 5 else round(v))
            except ValueError:
                pass
    if not m.title:                       # sin etiquetas: "Artista - Título.mp3"
        stem = path.stem
        a, sep, ttl = stem.partition(" - ")
        m.title, m.artist = (ttl, m.artist or a) if sep else (stem, m.artist)
    lrc = _lrc_kind(path)
    if lrc is not None:
        m.lyrics = lrc
    m.cover = m.cover or any((path.parent / n).is_file() for n in ("cover.jpg", "folder.jpg", "cover.png"))
    return m


def write_rating(path: Path, stars: int) -> None:
    """Escribe la calificación en el archivo, como AIMP (POPM WMP) o RATING 0–100 en Vorbis."""
    import mutagen
    from mutagen.id3 import ID3, POPM, ID3NoHeaderError

    if path.suffix.lower() == ".mp3":
        try:
            tags = ID3(path)
        except ID3NoHeaderError:
            tags = ID3()
        old = {p.email: p for p in tags.getall("POPM")}
        tags.delall("POPM")
        for email, p in old.items():          # otros programas: se dejan, salvo el de WMP/AIMP
            if email != POPM_EMAIL:
                tags.add(p)
        if stars:
            count = getattr(old.get(POPM_EMAIL), "count", 0)
            tags.add(POPM(email=POPM_EMAIL, rating=POPM_VALUES[stars], count=count))
        tags.save(path, v2_version=tags.version[1] if tags.version[1] in (3, 4) else 3)
        return
    f = mutagen.File(path)
    if f is None:
        raise ValueError("formato no soportado")
    if f.tags is None:
        f.add_tags()
    if hasattr(f.tags, "keys") and path.suffix.lower() in (".flac", ".ogg", ".opus"):
        for k in [k for k in f.tags.keys() if k.lower() == "rating"]:  # noqa: SIM118 - en Vorbis iterar da (clave, valor)
            del f.tags[k]
        if stars:
            f.tags["RATING"] = str(stars * 20)
        f.save()
    else:
        raise ValueError("formato sin calificación en etiquetas")


_LYRICS_KEYS = ("lyrics", "unsyncedlyrics", "syncedlyrics", "\xa9lyr")


def drop_lyrics(path: Path) -> None:
    """Quita la letra: la incrustada en el archivo (USLT/SYLT, LYRICS, ©lyr) y el .lrc de al lado. Lo demás no se toca."""
    import mutagen
    from mutagen.id3 import ID3, ID3NoHeaderError

    # primero las etiquetas: si el archivo no se puede escribir, el .lrc sigue ahí
    if path.suffix.lower() == ".mp3":
        try:
            tags = ID3(path)
        except ID3NoHeaderError:
            tags = None
        if tags is not None and (tags.getall("USLT") or tags.getall("SYLT")):
            tags.delall("USLT")
            tags.delall("SYLT")
            tags.save(path, v2_version=tags.version[1] if tags.version[1] in (3, 4) else 3)
    else:
        f = mutagen.File(path)
        tags = getattr(f, "tags", None) if f is not None else None
        if tags is not None and hasattr(tags, "keys"):
            keys = {k for k in tags.keys()  # noqa: SIM118 - en Vorbis iterar da (clave, valor)
                    if k.lower() in _LYRICS_KEYS or k.startswith(("USLT", "SYLT"))}
            for k in keys:
                del tags[k]
            if keys:
                f.save()
    path.with_suffix(".lrc").unlink(missing_ok=True)


def write_explicit(path: Path, value: bool) -> None:
    """ITUNESADVISORY=1 (TXXX en MP3, comentario Vorbis en FLAC/Ogg, rtng en MP4), o lo quita."""
    import mutagen
    from mutagen.id3 import ID3, TXXX, ID3NoHeaderError

    suffix = path.suffix.lower()
    if suffix == ".mp3":
        try:
            tags = ID3(path)
        except ID3NoHeaderError:
            tags = ID3()
        for fr in [f for f in tags.getall("TXXX") if (f.desc or "").upper() == "ITUNESADVISORY"]:
            tags.delall(fr.HashKey)
        if value:
            tags.add(TXXX(encoding=3, desc="ITUNESADVISORY", text=["1"]))
        tags.save(path, v2_version=tags.version[1] if tags.version[1] in (3, 4) else 3)
        return
    f = mutagen.File(path)
    if f is None:
        raise ValueError("formato no soportado")
    if f.tags is None:
        f.add_tags()
    if suffix in (".m4a", ".mp4"):
        if value:
            f.tags["rtng"] = [1]
        elif "rtng" in f.tags:
            del f.tags["rtng"]
    elif suffix in (".flac", ".ogg", ".opus"):
        for k in [k for k in f.tags.keys() if k.lower() == "itunesadvisory"]:  # noqa: SIM118
            del f.tags[k]
        if value:
            f.tags["ITUNESADVISORY"] = "1"
    else:
        raise ValueError("este formato no guarda la marca de explícita")
    f.save()


# ---------------------------------------------------------------------------
# Edición de etiquetas (desde Fonola)
# ---------------------------------------------------------------------------

# Campos editables. year/track/disc van como texto tal cual ("2014-02-28", "2/12") para no perder nada.
TAG_FIELDS = ("title", "artists", "album", "albumartist", "year", "track", "disc", "genre")
_ID3_KEYS = {"title": "TIT2", "album": "TALB", "albumartist": "TPE2", "year": "TDRC", "track": "TRCK", "disc": "TPOS", "genre": "TCON"}
_VORBIS_KEYS = {"title": "TITLE", "album": "ALBUM", "albumartist": "ALBUMARTIST", "year": "DATE",
                "track": "TRACKNUMBER", "disc": "DISCNUMBER", "genre": "GENRE"}
_MP4_KEYS = {"title": "\xa9nam", "album": "\xa9alb", "albumartist": "aART", "year": "\xa9day", "genre": "\xa9gen"}


def split_artists(credit: str) -> list[str]:
    """«A, B & C» → [A, B, C] (la biblioteca guarda el crédito así en TPE1, sin etiqueta ARTISTS)."""
    parts = [p.strip() for chunk in (credit or "").split(", ") for p in chunk.split(" & ")]
    return [p for p in parts if p]


def read_tags(path: Path) -> dict:
    """Los campos editables tal como están en el archivo."""
    import mutagen
    from mutagen.id3 import ID3
    from mutagen.mp4 import MP4

    out = {k: "" for k in TAG_FIELDS}
    out["artists"] = []
    f = mutagen.File(path)
    tags = getattr(f, "tags", None) if f is not None else None
    credit, listed = "", []
    if isinstance(tags, ID3):
        for k, key in _ID3_KEYS.items():
            fr = tags.get(key)
            out[k] = str(fr.text[0]) if fr is not None and fr.text else ""
        if out["genre"]:     # «(17)» en ID3 viejo → «Rock»
            out["genre"] = "; ".join(tags["TCON"].genres) or out["genre"]
        fr = tags.get("TPE1")
        credit = " / ".join(str(x) for x in fr.text) if fr is not None and fr.text else ""
        for fr in tags.getall("TXXX"):
            if (fr.desc or "").upper() == "ARTISTS" and fr.text:
                listed = [a.strip() for x in fr.text for a in str(x).split("/") if a.strip()]
    elif isinstance(f, MP4) and tags is not None:
        for k, key in _MP4_KEYS.items():
            v = tags.get(key)
            out[k] = str(v[0]) if v else ""
        for k, key in (("track", "trkn"), ("disc", "disk")):
            v = tags.get(key)
            if v:
                n, total = v[0]
                out[k] = f"{n}/{total}" if total else str(n)
        v = tags.get("\xa9ART")
        credit = str(v[0]) if v else ""
        v = tags.get("----:com.apple.iTunes:ARTISTS")
        if v:
            listed = [a.strip() for a in bytes(v[0]).decode("utf-8", "replace").split("/") if a.strip()]
    elif tags is not None and hasattr(tags, "keys"):
        keys = {k.lower(): k for k in tags.keys()}  # noqa: SIM118

        def g(name: str) -> list[str]:
            k = keys.get(name.lower())
            return [str(x) for x in tags[k]] if k else []

        for k, key in _VORBIS_KEYS.items():
            v = g(key)
            out[k] = v[0] if v else ""
        credit = ", ".join(g("ARTIST"))
        listed = g("ARTISTS")
    out["artists"] = listed or split_artists(credit)
    return out


def write_tags(path: Path, changes: dict) -> None:
    """Escribe solo los campos de `changes` (los demás: estrellas, letra, portada, ReplayGain… quedan igual).
    El género solo cambia si viene en `changes`: Fonola lo manda únicamente cuando la persona lo escribió.
    artists → crédito «A, B» en ARTIST/TPE1 y la lista en ARTISTS (si son varios)."""
    import mutagen
    from mutagen.id3 import ID3, TXXX, Frames, ID3NoHeaderError
    from mutagen.mp4 import MP4, MP4FreeForm

    changes = {k: v for k, v in changes.items() if k in TAG_FIELDS}
    arts = [a.strip() for a in changes.pop("artists", None) or [] if a.strip()] if "artists" in changes else None
    suffix = path.suffix.lower()
    if suffix == ".mp3":
        try:
            tags = ID3(path)
        except ID3NoHeaderError:
            tags = ID3()
        for k, v in changes.items():
            key = _ID3_KEYS[k]
            tags.delall(key)
            if str(v).strip():
                tags.add(Frames[key](encoding=3, text=[str(v).strip()]))
        if arts is not None:
            tags.delall("TPE1")
            for fr in [f for f in tags.getall("TXXX") if (f.desc or "").upper() == "ARTISTS"]:
                tags.delall(fr.HashKey)
            if arts:
                tags.add(Frames["TPE1"](encoding=3, text=[", ".join(arts)]))
            if len(arts) > 1:
                tags.add(TXXX(encoding=3, desc="ARTISTS", text=["/".join(arts)]))
        tags.save(path, v2_version=tags.version[1] if tags.version[1] in (3, 4) else 3)
        return
    f = mutagen.File(path)
    if f is None:
        raise ValueError("formato no soportado")
    if f.tags is None:
        f.add_tags()
    t = f.tags
    if isinstance(f, MP4):
        for k, v in changes.items():
            v = str(v).strip()
            if k in ("track", "disc"):
                key = "trkn" if k == "track" else "disk"
                n, _, total = v.partition("/")
                if n.strip().isdigit():
                    t[key] = [(int(n), int(total) if total.strip().isdigit() else 0)]
                elif key in t:
                    del t[key]
                continue
            key = _MP4_KEYS[k]
            if v:
                t[key] = [v]
            elif key in t:
                del t[key]
        if arts is not None:
            for key in ("\xa9ART", "----:com.apple.iTunes:ARTISTS"):
                if key in t:
                    del t[key]
            if arts:
                t["\xa9ART"] = [", ".join(arts)]
            if len(arts) > 1:
                t["----:com.apple.iTunes:ARTISTS"] = [MP4FreeForm("/".join(arts).encode("utf-8"))]
    elif suffix in (".flac", ".ogg", ".opus"):
        def put(key: str, vals: list[str]) -> None:
            for k in [k for k in t.keys() if k.lower() == key.lower()]:  # noqa: SIM118
                del t[k]
            if vals:
                t[key] = vals

        for k, v in changes.items():
            v = str(v).strip()
            put(_VORBIS_KEYS[k], [v] if v else [])
        if arts is not None:
            put("ARTIST", [", ".join(arts)] if arts else [])
            put("ARTISTS", arts if len(arts) > 1 else [])
    else:
        raise ValueError("este formato no se puede editar")
    f.save()


def _safe_rel(root: Path, rel: str, ext: str) -> Path:
    """La ruta nueva dentro de la biblioteca, con la misma extensión y sin trucos («..», absolutas, «_papelera»)."""
    rel = (rel or "").replace("\\", "/").strip().strip("/")
    parts = [p.strip() for p in rel.split("/")]
    if not rel or any(p in ("", ".", "..") for p in parts) or ":" in rel or parts[0].startswith("_"):
        raise ValueError("ruta no válida")
    if any(c in p for p in parts for c in '<>"|?*') or any(p != p.rstrip(". ") for p in parts):
        raise ValueError("la ruta tiene caracteres no válidos")
    dest = (root / "/".join(parts)).resolve()
    if not dest.is_relative_to(root.resolve()):
        raise ValueError("la ruta sale de la biblioteca")
    if dest.suffix.lower() != ext.lower():
        raise ValueError(f"la extensión debe seguir siendo {ext}")
    return dest


def _move_originals(src: Path, dest: Path) -> None:
    """Los `.orig` de un recorte (audio y letra) acompañan a la canción cuando cambia de ruta."""
    for a, b in ((src, dest), (src.with_suffix(".lrc"), dest.with_suffix(".lrc"))):
        a, b = a.with_name(a.name + ".orig"), b.with_name(b.name + ".orig")
        if a.is_file() and not b.exists():
            os.replace(a, b)


def _leftover(name: str) -> bool:
    n = name.lower()
    return n in {"cover.jpg", "folder.jpg", "front.jpg", "cover.png", "folder.png", "thumbs.db", "desktop.ini"} or (
        n.startswith("albumart") and n.endswith(".jpg"))


def _prune_dirs(start: Path, root: Path, dest_dir: Path) -> None:
    """Al mover, la carpeta de origen puede quedar solo con imágenes de álbum o restos de Windows: las imágenes
    se mudan a `dest_dir` (si allá no hay una igual; así la portada de carpeta no se pierde), lo demás se borra,
    y las carpetas vacías se quitan hacia arriba sin salir de la raíz."""
    d, first = start, True
    while d != root and d.is_relative_to(root) and d != dest_dir:
        try:
            entries = list(d.iterdir())
        except OSError:
            return
        if any(e.is_dir() or not _leftover(e.name) for e in entries):
            return
        try:
            for e in entries:
                to = dest_dir / e.name
                if first and e.name.lower() not in ("thumbs.db", "desktop.ini") and not to.exists():
                    os.replace(e, to)
                else:
                    e.unlink()
            d.rmdir()
        except OSError:
            return
        d, first = d.parent, False


def cover_bytes(path: Path) -> bytes | None:
    """Portada incrustada (o cover.jpg/folder.jpg de la carpeta)."""
    import mutagen
    from mutagen.id3 import ID3

    try:
        f = mutagen.File(path)
    except Exception:  # noqa: BLE001
        f = None
    tags = getattr(f, "tags", None) if f is not None else None
    if isinstance(tags, ID3):
        pics = tags.getall("APIC")
        if pics:
            front = [p for p in pics if p.type == 3]
            return (front or pics)[0].data
    if f is not None and getattr(f, "pictures", None):
        return f.pictures[0].data
    if tags is not None and hasattr(tags, "keys") and "covr" in tags:
        return bytes(tags["covr"][0])
    if tags is not None and hasattr(tags, "keys"):
        import base64

        from mutagen.flac import Picture
        for k in tags.keys():  # noqa: SIM118 - en Vorbis iterar da (clave, valor)
            if k.lower() == "metadata_block_picture":
                with contextlib.suppress(Exception):
                    return Picture(base64.b64decode(tags[k][0])).data
    for n in ("cover.jpg", "folder.jpg", "cover.png"):
        if (path.parent / n).is_file():
            return (path.parent / n).read_bytes()
    return None


def _sylt_to_lrc(tags) -> str:
    """Letra sincronizada de un frame SYLT (tiempos en milisegundos) como texto LRC."""
    for fr in tags.getall("SYLT"):
        if fr.format != 2 or not fr.text:      # 1 = cuadros MPEG: casi no se usa
            continue
        lines = []
        for text, ms in fr.text:
            cs = int(ms) // 10
            lines.append(f"[{cs // 6000:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}]{text}")
        return "\n".join(lines) + "\n"
    return ""


def lyrics_of(path: Path) -> dict | None:
    """Letra: el .lrc de al lado (sincronizada) o la incrustada (USLT / LYRICS)."""
    import mutagen
    from mutagen.id3 import ID3

    lrc = path.with_suffix(".lrc")
    if lrc.is_file():
        text = lrc.read_text("utf-8", "replace")
        return {"synced": synced_text(text), "text": text}
    try:
        f = mutagen.File(path)
    except Exception:  # noqa: BLE001
        return None
    tags = getattr(f, "tags", None) if f is not None else None
    text = ""
    if isinstance(tags, ID3):
        lrc = _sylt_to_lrc(tags)
        if lrc:
            return {"synced": True, "text": lrc}
        u = tags.getall("USLT")
        text = u[0].text if u else ""
    elif tags is not None and hasattr(tags, "keys"):
        for k in tags.keys():  # noqa: SIM118 - en Vorbis iterar da (clave, valor)
            if k.lower() in ("lyrics", "unsyncedlyrics", "\xa9lyr"):
                v = tags[k]
                text = str(v[0] if isinstance(v, list) else v)
                break
    if not text:
        return None
    return {"synced": synced_text(text), "text": text}


# ---------------------------------------------------------------------------
# Biblioteca
# ---------------------------------------------------------------------------

# Carpeta (dentro de la biblioteca) a donde van las canciones que se quitan desde Fonola
TRASH = "_papelera"


def _new_id() -> str:
    return os.urandom(8).hex()


class Library:
    def __init__(self, root: str | Path, db_path: Path = DB_PATH, write_ratings: bool = True):
        self.root = Path(root)
        self.db_path = Path(db_path)
        self.write_ratings = write_ratings
        self._lock = threading.RLock()
        self._scan_lock = threading.Lock()
        self._cut_lock = threading.Lock()      # un recorte a la vez
        self.scanning = False
        self.progress = (0, 0)          # (hechos, total) del escaneo en curso
        self.last_scan = 0.0
        self.last_error = ""
        self.traductor = None           # traducir.Traductor, si hay Ollama
        self.textos = None              # familia.Familia: letras sueltas por traducir
        self._trash = None              # lo último que se listó de la papelera (None = hay que recorrerla)
        self._stop = threading.Event()
        self._pending_since = 0.0       # primer cambio de estrellas sin escribir
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.db_path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(_SCHEMA)
        # bases viejas: columnas agregadas después
        have = {r[1] for r in self.db.execute("PRAGMA table_info(tracks)")}
        if "explicit" not in have:
            self.db.execute("ALTER TABLE tracks ADD COLUMN explicit INTEGER DEFAULT 0")
            self.db.commit()
        if "cue_in" not in have:
            # marcas de inicio y final (saltar intros/outros de DJ): las pone Fonola, no van en el archivo
            self.db.execute("ALTER TABLE tracks ADD COLUMN cue_in REAL")
            self.db.execute("ALTER TABLE tracks ADD COLUMN cue_out REAL")
            self.db.commit()
        # Identidad de esta base: si se rehace, los clientes lo notan y bajan todo de nuevo
        if not self.db.execute("SELECT 1 FROM meta WHERE key='uid'").fetchone():
            self.db.execute("INSERT INTO meta VALUES ('uid', ?)", (_new_id(),))
            self.db.commit()
        self.uid = self.db.execute("SELECT value FROM meta WHERE key='uid'").fetchone()[0]

    # -- revisiones ---------------------------------------------------------
    def rev(self) -> int:
        r = self.db.execute("SELECT value FROM meta WHERE key='rev'").fetchone()
        return int(r[0]) if r else 0

    def _bump(self) -> int:
        n = self.rev() + 1
        self.db.execute("INSERT OR REPLACE INTO meta VALUES ('rev', ?)", (str(n),))
        return n

    # -- escaneo ------------------------------------------------------------
    def _walk(self) -> dict[str, os.stat_result]:
        found: dict[str, os.stat_result] = {}
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in dirnames if not d.startswith((".", "_"))]
            for n in filenames:
                if n.lower().endswith(AUDIO) and not n.startswith("."):
                    p = Path(dirpath) / n
                    try:
                        found[p.relative_to(self.root).as_posix()] = p.stat()
                    except OSError:
                        pass
        return found

    def scan(self, log=print) -> dict:
        """Escaneo incremental. Devuelve un resumen {nuevas, cambiadas, movidas, borradas, importadas}."""
        if not self._scan_lock.acquire(blocking=False):
            return {"busy": True}
        self.scanning = True
        t0 = time.time()
        stats = {"nuevas": 0, "cambiadas": 0, "movidas": 0, "borradas": 0, "estrellas_importadas": 0}
        try:
            found = self._walk()
            with self._lock:
                known = {r["path"]: r for r in self.db.execute(
                    "SELECT id, path, size, mtime, ahash, file_rating FROM tracks WHERE deleted=0")}
            todo = [(rel, st) for rel, st in found.items()
                    if rel not in known or known[rel]["size"] != st.st_size
                    or abs((known[rel]["mtime"] or 0) - st.st_mtime) > 1e-3]
            gone = [r for rel, r in known.items() if rel not in found]
            gone_by_hash = {r["ahash"]: r for r in gone}
            self.progress = (0, len(todo))
            last_log = time.time()
            for i, (rel, st) in enumerate(todo, 1):
                self._index_one(rel, st, known.get(rel), gone_by_hash, stats)
                self.progress = (i, len(todo))
                if time.time() - last_log > 5:
                    log(f"fonola: [{i * 100 // len(todo)}%] {i}/{len(todo)} archivos")
                    last_log = time.time()
            with self._lock:
                for r in gone:
                    if r["ahash"] in gone_by_hash:       # no se usó como movimiento: se borró
                        self.db.execute("UPDATE tracks SET deleted=1, rev=? WHERE id=?", (self._bump(), r["id"]))
                        stats["borradas"] += 1
                self.db.commit()
            self._migrate_lyrics_kind(log)
            self._resend_sylt(log)
            self._migrate_explicit(log)
            self.last_scan = time.time()
            self.last_error = ""
            self._trash = None
            if any(stats.values()):
                log(f"fonola: escaneo en {time.time() - t0:.1f} s: {stats}")
            return stats
        except Exception as e:  # noqa: BLE001
            self.last_error = str(e)
            log(f"fonola: error al escanear: {e}")
            return {"error": str(e)}
        finally:
            self.scanning = False
            self._scan_lock.release()

    def _migrate_lyrics_kind(self, log) -> None:
        """Una sola vez: antes `lyrics` era 0/1; ahora 2 = sincronizada. Solo se revisan las que tenían letra."""
        with self._lock:
            if self.db.execute("SELECT 1 FROM meta WHERE key='lyrics_kind'").fetchone():
                return
            rows = self.db.execute("SELECT id, path FROM tracks WHERE lyrics=1 AND deleted=0").fetchall()
        synced, last = 0, time.time()
        for i, r in enumerate(rows, 1):
            if lyrics_kind(self.root / r["path"]) == 2:
                with self._lock:
                    self.db.execute("UPDATE tracks SET lyrics=2, rev=? WHERE id=?", (self._bump(), r["id"]))
                synced += 1
            if time.time() - last > 5:
                log(f"fonola: tipo de letra [{i * 100 // len(rows)}%] {i}/{len(rows)}")
                last = time.time()
        with self._lock:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES ('lyrics_kind', '1')")
            self.db.commit()
        if rows:
            log(f"fonola: {synced} de {len(rows)} letras están sincronizadas")

    def _migrate_explicit(self, log) -> None:
        """Una sola vez: leer la marca de explícita de los archivos que ya estaban indexados."""
        with self._lock:
            if self.db.execute("SELECT 1 FROM meta WHERE key='explicit'").fetchone():
                return
            rows = self.db.execute("SELECT id, path FROM tracks WHERE deleted=0").fetchall()
        found, last = 0, time.time()
        for i, r in enumerate(rows, 1):
            try:
                exp = read_meta(self.root / r["path"]).explicit
            except Exception:  # noqa: BLE001
                exp = False
            if exp:
                with self._lock:
                    self.db.execute("UPDATE tracks SET explicit=1, rev=? WHERE id=?", (self._bump(), r["id"]))
                found += 1
            if time.time() - last > 5:
                log(f"fonola: marcas de explícita [{i * 100 // len(rows)}%] {i}/{len(rows)}")
                last = time.time()
        with self._lock:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES ('explicit', '1')")
            self.db.commit()
        if rows:
            log(f"fonola: {found} canciones ya venían marcadas como explícitas")

    def set_explicit(self, tid: str, value: bool) -> int:
        """Marca (o desmarca) la canción como explícita en el archivo y en el índice. Devuelve la rev."""
        p = self.path_of(tid)
        if p is None:
            raise KeyError(tid)
        write_explicit(p, value)
        st = p.stat()
        with self._lock:
            rev = self._bump()
            # la fecha nueva del archivo es la de este cambio: el escaneo no lo toma como cambio externo
            self.db.execute("UPDATE tracks SET explicit=?, size=?, mtime=?, ahash=?, rev=? WHERE id=?",
                            (int(value), st.st_size, st.st_mtime, audio_hash(p), rev, tid))
            self.db.commit()
        return rev

    def set_cues(self, tid: str, cue_in: float | None, cue_out: float | None) -> int:
        """Marcas de inicio y final de la canción (segundos; None = sin marca). Solo en el índice: el archivo
        no se toca. Devuelve la rev."""
        with self._lock:
            r = self.db.execute("SELECT duration FROM tracks WHERE id=? AND deleted=0", (tid,)).fetchone()
        if r is None:
            raise KeyError(tid)
        dur = float(r["duration"] or 0)
        if cue_in is not None and (cue_in < 0 or (dur and cue_in >= dur)):
            raise ValueError("El inicio está fuera de la canción")
        if cue_out is not None and (cue_out <= 0 or (dur and cue_out > dur + 0.5)):
            raise ValueError("El final está fuera de la canción")
        if cue_in is not None and cue_out is not None and cue_out - cue_in < 5:
            raise ValueError("Entre el inicio y el final debe haber al menos 5 segundos")
        cue_in = round(cue_in, 2) if cue_in else None
        cue_out = round(cue_out, 2) if cue_out is not None else None
        with self._lock:
            rev = self._bump()
            self.db.execute("UPDATE tracks SET cue_in=?, cue_out=?, rev=? WHERE id=?", (cue_in, cue_out, rev, tid))
            self.db.commit()
        return rev

    def _resend_sylt(self, log) -> None:
        """Una sola vez: las sincronizadas que solo traen SYLT se mandaban sin tiempos (se leía el USLT).
        Subir su rev hace que los clientes olviden la letra guardada y la pidan de nuevo."""
        with self._lock:
            if self.db.execute("SELECT 1 FROM meta WHERE key='sylt_lrc'").fetchone():
                return
            rows = self.db.execute("SELECT id, path FROM tracks WHERE lyrics=2 AND deleted=0").fetchall()
        n = 0
        for r in rows:
            if not (self.root / r["path"]).with_suffix(".lrc").is_file():
                with self._lock:
                    self.db.execute("UPDATE tracks SET rev=? WHERE id=?", (self._bump(), r["id"]))
                n += 1
        with self._lock:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES ('sylt_lrc', '1')")
            self.db.commit()
        if n:
            log(f"fonola: {n} letras incrustadas se vuelven a mandar con sus tiempos")

    def _index_one(self, rel: str, st: os.stat_result, old, gone_by_hash: dict, stats: dict) -> None:
        path = self.root / rel
        try:
            ahash = audio_hash(path)
            meta = read_meta(path)
        except OSError:
            return
        cols = {k: getattr(meta, k) for k in (
            "title", "artist", "album", "albumartist", "year", "track", "disc", "genre", "duration",
            "bitrate", "format", "rg_track", "rg_album", "rg_track_peak", "rg_album_peak")}
        cols.update(lyrics=int(meta.lyrics), cover=int(meta.cover), file_rating=meta.rating, explicit=int(meta.explicit),
                    size=st.st_size, mtime=st.st_mtime, ahash=ahash, path=rel)
        with self._lock:
            rev = self._bump()
            if old is not None:
                tid = old["id"]
                stats["cambiadas"] += 1
            elif ahash in gone_by_hash:
                tid = gone_by_hash.pop(ahash)["id"]        # movida/renombrada: conserva su id
                stats["movidas"] += 1
            else:
                prev = self.db.execute("SELECT id FROM tracks WHERE path=? AND deleted=1", (rel,)).fetchone()
                tid = prev["id"] if prev else _new_id()
                stats["nuevas"] += 1
                # Fecha de alta = la del archivo (cuándo llegó a la biblioteca; los sincronizadores la conservan),
                # no la del escaneo: si no, en el primer escaneo todas serían "recién agregadas"
                cols["added"] = min(st.st_mtime, time.time())
            exists = self.db.execute("SELECT 1 FROM tracks WHERE id=?", (tid,)).fetchone()
            cols.update(rev=rev, deleted=0)
            if exists:
                sets = ", ".join(f"{k}=?" for k in cols)
                self.db.execute(f"UPDATE tracks SET {sets} WHERE id=?", (*cols.values(), tid))
            else:
                cols["id"] = tid
                cols.setdefault("added", min(st.st_mtime, time.time()))
                self.db.execute(f"INSERT INTO tracks ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                                tuple(cols.values()))
            prev_file = old["file_rating"] if old is not None else None
            self._import_file_rating(tid, meta.rating, prev_file, st.st_mtime, stats)
            self.db.commit()

    def _import_file_rating(self, tid: str, file_rating: int, prev_file: int | None, mtime: float,
                            stats: dict) -> None:
        """Si la calificación DEL ARCHIVO cambió (AIMP en la PC) y es más nueva que la guardada, se adopta.
        Si el archivo cambió por otra cosa (re-etiquetado) y trae la estrella vieja, no se toca: la
        guardada se escribirá después."""
        if prev_file is not None and prev_file == file_rating:
            return
        s = self.db.execute("SELECT rating, rating_ts FROM state WHERE id=?", (tid,)).fetchone()
        if s is None:
            if file_rating:
                self.db.execute("INSERT INTO state (id, rating, rating_ts, rating_dev) VALUES (?,?,?,?)",
                                (tid, file_rating, mtime, "archivo"))
                stats["estrellas_importadas"] += 1
        elif s["rating"] != file_rating and mtime > (s["rating_ts"] or 0):
            self.db.execute("UPDATE state SET rating=?, rating_ts=?, rating_dev='archivo' WHERE id=?",
                            (file_rating, mtime, tid))
            stats["estrellas_importadas"] += 1

    # -- consultas ----------------------------------------------------------
    def tracks_since(self, since: int = 0, extended: bool = True) -> dict:
        with self._lock:
            rev = self.rev()
            rows = self.db.execute(
                "SELECT t.*, COALESCE(s.rating, 0) AS rating, COALESCE(s.plays, 0) AS plays, "
                "s.last_played AS last_played, COALESCE(s.skips, 0) AS skips "
                "FROM tracks t LEFT JOIN state s ON s.id = t.id WHERE t.rev > ? AND t.deleted=0", (since,)).fetchall()
            deleted = [r[0] for r in self.db.execute(
                "SELECT id FROM tracks WHERE rev > ? AND deleted=1", (since,))] if since else []
        fields = FIELDS if extended else FIELDS_V1
        return {"uid": self.uid, "rev": rev, "fields": fields, "tracks": [[r[k] for k in fields] for r in rows],
                "deleted": deleted}

    def buscar(self, q: str, carpetas: list[str], limit: int = 50, offset: int = 0) -> tuple[list[dict], int]:
        """Canciones de `carpetas` (primer nivel de la ruta, p. ej. «Pop») que contienen todas las palabras de
        `q` en título, artista o álbum (sin acentos ni mayúsculas). Sin `q`: las más recientes. Para la familia."""
        from fonola_server.text import norm

        allowed = {c.strip().casefold() for c in carpetas if c.strip()}
        if not allowed:
            return [], 0
        words = norm(q).split()
        with self._lock:
            rows = self.db.execute(
                "SELECT id, path, title, artist, album, duration, added FROM tracks WHERE deleted=0").fetchall()
        out = []
        for r in rows:
            cat = r["path"].replace("\\", "/").split("/", 1)[0]
            if cat.casefold() not in allowed:
                continue
            if words:
                hay = norm(f"{r['title']} {r['artist']} {r['album']} {Path(r['path']).stem}")
                if not all(w in hay for w in words):
                    continue
            out.append({"id": r["id"], "titulo": r["title"] or Path(r["path"]).stem, "artista": r["artist"] or "",
                        "album": r["album"] or "", "duracion": r["duration"] or 0, "categoria": cat,
                        "nombre": Path(r["path"]).name, "_added": r["added"] or 0})
        if words:
            out.sort(key=lambda x: (x["artista"].casefold(), x["album"].casefold(), x["titulo"].casefold()))
        else:
            out.sort(key=lambda x: -x["_added"])
        for x in out:
            x.pop("_added")
        return out[offset:offset + limit], len(out)

    def categorias(self) -> dict[str, int]:
        """Carpetas de primer nivel («Pop», «Electro»…) y cuántas canciones tiene cada una."""
        with self._lock:
            rows = self.db.execute("SELECT path FROM tracks WHERE deleted=0").fetchall()
        n = Counter(p[0] for p in (r["path"].replace("\\", "/").split("/", 1) for r in rows) if len(p) > 1)
        return dict(sorted(n.items()))

    def categoria_de(self, tid: str) -> str | None:
        r = self.row(tid)
        return r["path"].replace("\\", "/").split("/", 1)[0] if r and not r["deleted"] else None

    def path_of(self, tid: str) -> Path | None:
        with self._lock:
            r = self.db.execute("SELECT path FROM tracks WHERE id=? AND deleted=0", (tid,)).fetchone()
        if not r:
            return None
        p = (self.root / r["path"]).resolve()
        return p if p.is_relative_to(self.root.resolve()) and p.is_file() else None

    def row(self, tid: str):
        with self._lock:
            return self.db.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone()

    def save_lyrics(self, tid: str, text: str) -> int:
        """Guarda la letra como .lrc junto al audio (reemplazo atómico) y avisa a los clientes. Devuelve la rev.
        Una letra vacía la quita (con su traducción)."""
        p = self.path_of(tid)
        if p is None:
            raise KeyError(tid)
        if not text.strip():
            drop_lyrics(p)
            st = p.stat()
            with self._lock:
                rev = self._bump()
                self.db.execute("UPDATE tracks SET lyrics=0, size=?, mtime=?, ahash=?, rev=? WHERE id=?",
                                (st.st_size, st.st_mtime, audio_hash(p), rev, tid))
                self.db.execute("DELETE FROM translations WHERE track=?", (tid,))
                self.db.commit()
            return rev
        lrc = p.with_suffix(".lrc")
        tmp = lrc.with_name(lrc.name + ".tmp")
        tmp.write_text(text.replace("\r\n", "\n"), "utf-8")
        os.replace(tmp, lrc)
        with self._lock:
            rev = self._bump()
            self.db.execute("UPDATE tracks SET lyrics=?, rev=? WHERE id=?", (2 if synced_text(text) else 1, rev, tid))
            self.db.commit()
        return rev

    # -- traducciones de la letra. Las hace Fonola en la PC (modelo local); aquí solo se guardan y se reparten.
    # `lines` es un mapa «línea original → traducción»: sobrevive a que se corrijan los tiempos de la letra.
    # Una fila con lines NULL (idioma «?es») es una petición pendiente (la dejó el teléfono; la atiende la PC).

    def translation(self, tid: str, lang: str) -> dict | None:
        with self._lock:
            r = self.db.execute("SELECT lines, by FROM translations WHERE track=? AND lang=?", (tid, lang)).fetchone()
        return {"lang": lang, "by": r["by"] or "", "lines": json.loads(r["lines"])} if r and r["lines"] else None

    def save_translation(self, tid: str, lang: str, lines: dict[str, str], by: str) -> None:
        if self.path_of(tid) is None:
            raise KeyError(tid)
        with self._lock:
            self.db.execute("INSERT OR REPLACE INTO translations VALUES (?,?,?,?,?)",
                            (tid, lang, json.dumps(lines, ensure_ascii=False), by, time.time()))
            self.db.execute("DELETE FROM translations WHERE track=? AND lang=?", (tid, _PEDIDA + lang))
            self.db.commit()

    def request_translation(self, tid: str, lang: str) -> None:
        if self.path_of(tid) is None:
            raise KeyError(tid)
        with self._lock:
            self.db.execute("INSERT OR REPLACE INTO translations VALUES (?,?,NULL,'',?)", (tid, _PEDIDA + lang, time.time()))
            self.db.commit()

    def drop_translation_request(self, tid: str, lang: str) -> None:
        with self._lock:
            self.db.execute("DELETE FROM translations WHERE track=? AND lang=?", (tid, _PEDIDA + lang))
            self.db.commit()

    def pending_translations(self, with_ts: bool = False) -> list[dict]:
        """De la más reciente a la más vieja: lo último que pidió es lo que está escuchando."""
        with self._lock:
            rows = self.db.execute(
                "SELECT tr.track, tr.lang, tr.ts FROM translations tr JOIN tracks t ON t.id=tr.track AND t.deleted=0 "
                "WHERE tr.lines IS NULL ORDER BY tr.ts DESC LIMIT 50").fetchall()
        return [{"id": r["track"], "lang": r["lang"].removeprefix(_PEDIDA)} | ({"ts": r["ts"]} if with_ts else {}) for r in rows]

    # -- letra con IA (tools/letra_ia.py): la pide el teléfono y la hace Fonola en la PC, que tiene la GPU. Aquí solo
    # se apunta el pedido y su avance; la letra llega por save_lyrics, como cualquier otra.

    def pedir_letra_ia(self, tid: str) -> None:
        """ValueError si ya tiene letra sincronizada: esa no se toca."""
        r = self.row(tid)
        if r is None or self.path_of(tid) is None:
            raise KeyError(tid)
        if r["lyrics"] == 2:
            raise ValueError("Esta canción ya tiene letra sincronizada")
        with self._lock:
            # pedirla otra vez mientras se hace no la reinicia
            self.db.execute("INSERT INTO letras_ia VALUES (?,'pendiente',0,'',?) ON CONFLICT(track) DO UPDATE SET "
                            "estado='pendiente', pct=0, msg='', ts=excluded.ts WHERE estado!='haciendo' OR ts<?",
                            (tid, time.time(), time.time() - LETRA_IA_ATORADA))
            self.db.commit()

    def letra_ia(self, tid: str) -> dict | None:
        with self._lock:
            r = self.db.execute("SELECT estado, pct, msg FROM letras_ia WHERE track=?", (tid,)).fetchone()
        return dict(r) if r else None

    def avance_letra_ia(self, tid: str, estado: str, pct: int = 0, msg: str = "") -> bool:
        """False si ya no hace falta (la cancelaron)."""
        with self._lock:
            n = self.db.execute("UPDATE letras_ia SET estado=?, pct=?, msg=?, ts=? WHERE track=?",
                                (estado, pct, msg, time.time(), tid)).rowcount
            self.db.commit()
        return n > 0

    def olvidar_letra_ia(self, tid: str) -> None:
        with self._lock:
            self.db.execute("DELETE FROM letras_ia WHERE track=?", (tid,))
            self.db.commit()

    def letras_ia_por_hacer(self) -> list[str]:
        """De la más vieja a la más nueva. Una «haciendo» sin noticias (se cerró Fonola a la mitad) se vuelve a hacer."""
        with self._lock:
            self.db.execute("DELETE FROM letras_ia WHERE estado IN ('lista','fallo') AND ts<?", (time.time() - 7 * 86400,))
            rows = self.db.execute(
                "SELECT i.track FROM letras_ia i JOIN tracks t ON t.id=i.track AND t.deleted=0 "
                "WHERE i.estado='pendiente' OR (i.estado='haciendo' AND i.ts<?) ORDER BY i.ts LIMIT 50",
                (time.time() - LETRA_IA_ATORADA,)).fetchall()
            self.db.commit()
        return [r["track"] for r in rows]

    def tags_of(self, tid: str) -> dict:
        p = self.path_of(tid)
        if p is None:
            raise KeyError(tid)
        out = read_tags(p)
        if not out["title"] or not out["artists"]:     # sin etiquetas: lo que se deduce del nombre del archivo
            meta = read_meta(p)
            out["guessed"] = [k for k in ("title", "artists") if not out[k]]     # no están en el archivo: Fonola los escribe al guardar
            out["title"] = out["title"] or meta.title
            out["artists"] = out["artists"] or split_artists(meta.artist)
        out["path"] = p.relative_to(self.root.resolve()).as_posix()
        return out

    def edit_tags(self, tid: str, changes: dict, path: str | None = None) -> dict:
        """Cambia etiquetas y, si `path` es otra ruta, mueve el archivo (con su .lrc) conservando el id.
        Devuelve {rev, path}."""
        p = self.path_of(tid)
        if p is None:
            raise KeyError(tid)
        root = self.root.resolve()
        dest = _safe_rel(root, path, p.suffix) if path else p
        moving = dest != p
        # en Windows «a.mp3» → «A.mp3» es el mismo archivo: eso sí se permite
        if moving and dest.exists() and not dest.samefile(p):
            raise FileExistsError(dest.relative_to(root).as_posix())
        if changes:
            write_tags(p, changes)
        if moving:
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(p, dest)
            lrc = p.with_suffix(".lrc")
            if lrc.is_file() and not dest.with_suffix(".lrc").exists():
                os.replace(lrc, dest.with_suffix(".lrc"))
            _move_originals(p, dest)
            _prune_dirs(p.parent, root, dest.parent)
        meta = read_meta(dest)
        st = dest.stat()
        rel = dest.relative_to(root).as_posix()
        with self._lock:
            rev = self._bump()
            # mtime/size/ahash nuevos: el escaneo no lo toma como cambio externo ni como otra canción
            self.db.execute(
                "UPDATE tracks SET path=?, title=?, artist=?, album=?, albumartist=?, year=?, track=?, disc=?, "
                "size=?, mtime=?, ahash=?, rev=? WHERE id=?",
                (rel, meta.title, meta.artist, meta.album, meta.albumartist, meta.year, meta.track, meta.disc,
                 st.st_size, st.st_mtime, audio_hash(dest), rev, tid))
            self.db.commit()
        return {"rev": rev, "path": rel}

    def set_cover(self, tid: str, data: bytes | None) -> int:
        """Cambia (o quita, con None) la portada incrustada de la canción. Devuelve la rev."""
        p = self.path_of(tid)
        if p is None:
            raise KeyError(tid)
        write_cover(p, data)
        st = p.stat()
        with self._lock:
            rev = self._bump()
            # el tamaño cambia: así los clientes saben que la portada en su caché ya no sirve
            self.db.execute("UPDATE tracks SET cover=?, size=?, mtime=?, ahash=?, rev=? WHERE id=?",
                            (int(data is not None), st.st_size, st.st_mtime, audio_hash(p), rev, tid))
            self.db.commit()
        return rev

    # -- recortar ------------------------------------------------------------

    def cut_state(self, tid: str) -> dict:
        """{duration, cut}: cuánto dura ahora y si hay un original guardado al que volver."""
        from fonola_server import cut

        p = self.path_of(tid)
        if p is None:
            raise KeyError(tid)
        return {"duration": cut.duration_of(p), "cut": cut.backup_path(p).is_file()}

    def cut(self, tid: str, start: float | None, end: float | None, remove: list[tuple[float, float]],
            exact: bool = False) -> dict:
        """Corta el archivo de la canción en su lugar. La primera vez el original queda al lado como `.orig`
        (con su .lrc.orig), para deshacer. La letra, el ReplayGain y las marcas de inicio/final se ajustan."""
        from fonola_server import cut

        p = self.path_of(tid)
        if p is None:
            raise KeyError(tid)
        with self._cut_lock:
            dur = cut.duration_of(p)
            keep = cut.keep_segments(dur, start, end, remove)
            if len(keep) == 1 and keep[0][0] <= 0.001 and keep[0][1] >= dur - 0.001:
                raise ValueError("No hay nada que cortar")
            cut.cut(p, keep, backup=True, exact=exact)
            r = self.row(tid)
            # las marcas se recorren; la que caiga en lo quitado del principio o del final ya no hace falta
            cue_in = cut.map_time(r["cue_in"], keep) if r["cue_in"] else None
            cue_out = cut.map_time(r["cue_out"], keep) if r["cue_out"] else None
            return self._after_cut(tid, p, cue_in or None, cue_out or None)

    def uncut(self, tid: str) -> dict:
        """Regresa el audio de antes del primer corte (con las etiquetas de ahora)."""
        from fonola_server import cut

        p = self.path_of(tid)
        if p is None:
            raise KeyError(tid)
        with self._cut_lock:
            cut.restore_keep_tags(p)
            # las marcas eran del archivo cortado: ya no corresponden
            return self._after_cut(tid, p, None, None)

    def _after_cut(self, tid: str, p: Path, cue_in: float | None, cue_out: float | None) -> dict:
        from fonola_server import cut

        meta, st = read_meta(p), p.stat()
        with self._lock:
            rev = self._bump()
            self.db.execute(
                "UPDATE tracks SET duration=?, bitrate=?, rg_track=?, rg_track_peak=?, lyrics=?, cue_in=?, cue_out=?, "
                "size=?, mtime=?, ahash=?, rev=? WHERE id=?",
                (meta.duration, meta.bitrate, meta.rg_track, meta.rg_track_peak, int(meta.lyrics), cue_in, cue_out,
                 st.st_size, st.st_mtime, audio_hash(p), rev, tid))
            self.db.commit()
        return {"rev": rev, "duration": meta.duration, "cut": cut.backup_path(p).is_file()}

    def missing_replaygain(self) -> list[str]:
        """Canciones (no borradas) sin ReplayGain de pista, de la más nueva a la más vieja."""
        with self._lock:
            rows = self.db.execute(
                "SELECT id FROM tracks WHERE deleted=0 AND rg_track IS NULL ORDER BY added DESC").fetchall()
        return [r[0] for r in rows]

    def write_replaygain(self, tid: str) -> tuple[float, float] | None:
        """Mide (EBU R128 → ReplayGain 2.0, -18 LUFS) y escribe el ReplayGain de pista en el archivo;
        el resto de las etiquetas, la portada y el audio quedan igual. Devuelve (dB, pico) o None."""
        from fonola_server import cut, replaygain

        p = self.path_of(tid)
        if p is None:
            raise KeyError(tid)
        r = replaygain.measure([str(p)])
        if r is None:
            return None
        gain, peak = r
        cut.write_replaygain(p, gain, peak)
        st = p.stat()
        with self._lock:
            self.db.execute("UPDATE tracks SET rg_track=?, rg_track_peak=?, size=?, mtime=?, rev=? WHERE id=?",
                            (gain, peak, st.st_size, st.st_mtime, self._bump(), tid))
            self.db.commit()
        return gain, peak

    def trash(self, tid: str) -> str:
        """Quita la canción de la biblioteca sin perderla: la mueve (con su .lrc) a `_papelera/` con la
        misma ruta. El escaneo no entra a carpetas que empiezan con «_», y el `.ignore` hace que Jellyfin
        tampoco la vea. Devuelve la ruta relativa en la papelera."""
        p = self.path_of(tid)
        if p is None:
            raise KeyError(tid)
        root = self.root.resolve()
        trash = root / TRASH
        trash.mkdir(exist_ok=True)
        (trash / ".ignore").touch(exist_ok=True)
        dest = trash / p.relative_to(root)
        if dest.exists():
            dest = dest.with_name(f"{dest.stem} ({time.strftime('%Y%m%d-%H%M%S')}){dest.suffix}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(p, dest)
        lrc = p.with_suffix(".lrc")
        if lrc.is_file():
            os.replace(lrc, dest.with_suffix(".lrc"))
        _move_originals(p, dest)
        with self._lock:
            self.db.execute("UPDATE tracks SET deleted=1, rev=? WHERE id=?", (self._bump(), tid))
            # de dónde salió y cuándo, para poder regresarla con su mismo id
            self.db.execute("INSERT OR REPLACE INTO papelera VALUES (?,?,?,?)",
                            (dest.relative_to(trash).as_posix(), tid, p.relative_to(root).as_posix(), time.time()))
            self.db.commit()
            self._trash = None
        return dest.relative_to(root).as_posix()

    def trash_path(self, file: str) -> Path | None:
        """El audio `file` (ruta dentro de `_papelera/`), o None si no está ahí."""
        base = (self.root / TRASH).resolve()
        try:
            p = (base / (file or "")).resolve()
            ok = p != base and p.is_relative_to(base) and p.suffix.lower() in AUDIO and p.is_file()
        except (OSError, ValueError):
            return None
        return p if ok else None

    def _trash_info(self, file: str, p: Path) -> tuple[str | None, str, float]:
        """(id, ruta de donde salió, cuándo). Lo quitado antes de llevar registro se deduce de su ruta."""
        with self._lock:
            r = self.db.execute("SELECT track, path, ts FROM papelera WHERE file=?", (file,)).fetchone()
            if r:
                return r["track"], r["path"], r["ts"]
            t = self.db.execute("SELECT id FROM tracks WHERE path=? AND deleted=1", (file,)).fetchone()
        return (t["id"] if t else None), file, p.stat().st_ctime

    def trash_list(self) -> list[dict]:
        """Lo que hay en la papelera, lo último que se quitó primero. Se recuerda hasta que cambie (o hasta el
        siguiente escaneo, por si se movió algo a mano): preguntar no debe despertar el disco de la música."""
        with self._lock:
            if self._trash is None:
                self._trash = self._trash_read()
            return self._trash

    def _trash_read(self) -> list[dict]:
        base = self.root / TRASH
        out = []
        for d, _, names in os.walk(base):
            for n in names:
                p = Path(d) / n
                if p.suffix.lower() not in AUDIO:
                    continue
                file = p.relative_to(base).as_posix()
                try:
                    tid, path, ts = self._trash_info(file, p)
                    size = p.stat().st_size
                except OSError:
                    continue
                row = None
                if tid:
                    with self._lock:
                        row = self.db.execute(
                            "SELECT t.title, t.artist, t.album, t.duration, COALESCE(s.rating, 0) AS rating FROM tracks t "
                            "LEFT JOIN state s ON s.id=t.id WHERE t.id=? AND t.deleted=1", (tid,)).fetchone()
                if row is None:      # sin ficha, o su id lo usa ahora otro archivo: lo que diga el suyo
                    try:
                        m = read_meta(p)
                        row = {k: getattr(m, k) for k in ("title", "artist", "album", "duration", "rating")}
                    except Exception:  # noqa: BLE001 - archivo dañado: se lista por su nombre
                        row = {"title": p.stem, "artist": "", "album": "", "duration": 0, "rating": 0}
                out.append({"file": file, "path": path, "at": ts, "size": size, "title": row["title"] or p.stem,
                            "artist": row["artist"] or "", "album": row["album"] or "",
                            "duration": row["duration"] or 0, "rating": row["rating"] or 0})
        out.sort(key=lambda x: -x["at"])
        return out

    def trash_restore(self, file: str) -> str:
        """Regresa la canción (con su letra y sus originales) a donde estaba, con su mismo id: conserva estrellas,
        reproducciones y listas. Si ese lugar ya lo ocupa otro archivo, queda al lado como «Nombre (2)»."""
        src = self.trash_path(file)
        if src is None:
            raise KeyError(file)
        base, root = (self.root / TRASH).resolve(), self.root.resolve()
        file = src.relative_to(base).as_posix()
        tid, path, _ = self._trash_info(file, src)
        want = _safe_rel(self.root, path, src.suffix)
        with self._lock:
            dest, n = want, 2
            while True:
                rel = dest.relative_to(root).as_posix()
                used = self.db.execute("SELECT id FROM tracks WHERE path=?", (rel,)).fetchone()
                if not dest.exists() and not dest.with_suffix(".lrc").exists() and (not used or used["id"] == tid):
                    break
                dest = want.with_name(f"{want.stem} ({n}){want.suffix}")
                n += 1
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(src, dest)
            if src.with_suffix(".lrc").is_file():
                os.replace(src.with_suffix(".lrc"), dest.with_suffix(".lrc"))
            _move_originals(src, dest)
            mine = tid and self.db.execute("SELECT 1 FROM tracks WHERE id=? AND deleted=1", (tid,)).fetchone()
            if mine:
                self.db.execute("UPDATE tracks SET deleted=0, path=?, rev=? WHERE id=?", (rel, self._bump(), tid))
            else:       # nunca tuvo ficha, o su id ya es de otro archivo: entra como nueva
                self._index_one(rel, dest.stat(), None, {}, {"nuevas": 0, "estrellas_importadas": 0})
            self.db.execute("DELETE FROM papelera WHERE file=?", (file,))
            self.db.commit()
            self._trash = None
        self._prune_trash(src.parent)
        return rel

    def trash_purge(self, files: list[str]) -> int:
        """Borra para siempre estas canciones de la papelera (y su letra y originales). Devuelve cuántas."""
        base, n = (self.root / TRASH).resolve(), 0
        for f in files:
            p = self.trash_path(f)
            if p is None:
                continue
            p.unlink()
            n += 1
            lrc = p.with_suffix(".lrc")
            for extra in (lrc, p.with_name(p.name + ".orig"), lrc.with_name(lrc.name + ".orig")):
                extra.unlink(missing_ok=True)
            with self._lock:
                self.db.execute("DELETE FROM papelera WHERE file=?", (p.relative_to(base).as_posix(),))
                self.db.commit()
                self._trash = None
            self._prune_trash(p.parent)
        return n

    def _prune_trash(self, d: Path) -> None:
        """Quita las carpetas que quedaron vacías dentro de la papelera."""
        base = (self.root / TRASH).resolve()
        while d != base and d.is_relative_to(base):
            try:
                d.rmdir()       # solo si está vacía
            except OSError:
                return
            d = d.parent

    def count(self) -> int:
        with self._lock:
            return self.db.execute("SELECT COUNT(*) FROM tracks WHERE deleted=0").fetchone()[0]

    # -- eventos ------------------------------------------------------------
    def add_events(self, events: list[dict]) -> dict:
        """Eventos de un dispositivo: {eid, track, kind: rating|play|skip, value, ts, device}.
        Idempotente por eid (el cliente reintenta si se cae la conexión)."""
        accepted, now = 0, time.time()
        with self._lock:
            for ev in events:
                eid, tid, kind = str(ev.get("eid", "")), str(ev.get("track", "")), ev.get("kind")
                if not eid or kind not in ("rating", "play", "skip"):
                    continue
                if not self.db.execute("SELECT 1 FROM tracks WHERE id=?", (tid,)).fetchone():
                    continue
                try:
                    self.db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?)",
                                    (eid, tid, kind, float(ev.get("value") or 0), float(ev.get("ts") or now),
                                     str(ev.get("device", ""))[:40], now))
                except sqlite3.IntegrityError:
                    accepted += 1                    # ya lo teníamos: reintento
                    continue
                self.db.execute("INSERT OR IGNORE INTO state (id) VALUES (?)", (tid,))
                ts = min(float(ev.get("ts") or now), now)   # un reloj adelantado no gana para siempre
                if kind == "rating":
                    stars = max(0, min(5, int(ev.get("value") or 0)))
                    cur = self.db.execute("SELECT rating_ts FROM state WHERE id=?", (tid,)).fetchone()
                    if ts >= (cur["rating_ts"] or 0):
                        self.db.execute("UPDATE state SET rating=?, rating_ts=?, rating_dev=? WHERE id=?",
                                        (stars, ts, str(ev.get("device", ""))[:40], tid))
                        self._pending_since = self._pending_since or now
                elif kind == "play":
                    self.db.execute("UPDATE state SET plays=plays+1, last_played=MAX(COALESCE(last_played,0), ?) "
                                    "WHERE id=?", (ts, tid))
                else:
                    self.db.execute("UPDATE state SET skips=skips+1 WHERE id=?", (tid,))
                self.db.execute("UPDATE tracks SET rev=? WHERE id=?", (self._bump(), tid))
                accepted += 1
            self.db.commit()
        return {"accepted": accepted, "rev": self.rev()}

    def history(self, since: float) -> dict:
        """Reproducciones y saltos que llegaron después de `since` (el `next` de la vez anterior): {heard, next}.
        Se avanza por cuándo llegaron y no por cuándo sonaron: un teléfono sin conexión los manda días después.
        Con título y artista, porque la canción puede haberse quitado."""
        with self._lock:
            rows = self.db.execute(
                "SELECT e.ts, e.track, e.kind, e.value secs, COALESCE(t.title,'') title, COALESCE(t.artist,'') artist, "
                "COALESCE(t.duration,0) dur, e.received FROM events e LEFT JOIN tracks t ON t.id=e.track "
                "WHERE e.received > ? AND e.kind IN ('play','skip') ORDER BY e.received, e.ts", (since,)).fetchall()
        heard = [{k: r[k] for k in ("ts", "track", "kind", "secs", "title", "artist", "dur")} for r in rows]
        return {"heard": heard, "next": rows[-1]["received"] if rows else since}

    # -- listas de reproducción (de Fonola) ------------------------------------
    def sync_playlists(self, items: list[dict]) -> list[dict]:
        """Mezcla las listas de un dispositivo con las guardadas: por lista gana la de `updated` mayor.
        Las borradas quedan como lápida (deleted) para que el borrado llegue a los demás equipos.
        Devuelve todas."""
        now = time.time()
        with self._lock:
            for it in items:
                pid = str(it.get("id", ""))[:64]
                if not pid:
                    continue
                upd = min(float(it.get("updated") or 0), now + 60)   # un reloj adelantado no gana para siempre
                tracks = [str(t)[:64] for t in (it.get("tracks") or [])][:20000]
                deleted = bool(it.get("deleted"))
                cur = self.db.execute("SELECT updated FROM playlists WHERE id=?", (pid,)).fetchone()
                if cur and (cur["updated"] or 0) >= upd:
                    continue
                self.db.execute("INSERT OR REPLACE INTO playlists VALUES (?,?,?,?,?)",
                                (pid, str(it.get("name", ""))[:200], json.dumps([] if deleted else tracks), upd,
                                 int(deleted)))
            self.db.commit()
            return [{"id": r["id"], "name": r["name"], "tracks": json.loads(r["tracks"] or "[]"),
                     "updated": r["updated"], "deleted": bool(r["deleted"])}
                    for r in self.db.execute("SELECT * FROM playlists")]

    # -- estrellas a los archivos ---------------------------------------------
    def pending_writes(self) -> list:
        with self._lock:
            return self.db.execute(
                "SELECT t.id, t.path, s.rating FROM tracks t JOIN state s ON s.id=t.id "
                "WHERE t.deleted=0 AND s.rating != t.file_rating").fetchall()

    def write_pending(self, log=print) -> int:
        """Escribe en los archivos las estrellas que cambiaron. Solo lo hace el servidor."""
        if not self.write_ratings:
            return 0
        done = 0
        for r in self.pending_writes():
            path = self.root / r["path"]
            try:
                write_rating(path, r["rating"])
                st = path.stat()
                with self._lock:
                    # La fecha nueva del archivo es la de la calificación: así el siguiente escaneo no la
                    # confunde con un cambio hecho por fuera
                    self.db.execute("UPDATE tracks SET file_rating=?, size=?, mtime=?, ahash=? WHERE id=?",
                                    (r["rating"], st.st_size, st.st_mtime, audio_hash(path), r["id"]))
                    self.db.execute("UPDATE state SET rating_ts=MAX(rating_ts, ?) WHERE id=?", (st.st_mtime, r["id"]))
                    self.db.commit()
                done += 1
            except Exception as e:  # noqa: BLE001
                log(f"fonola: no pude escribir la calificación en {r['path']}: {e}")
                with self._lock:      # no reintentar en cada vuelta un archivo que no se deja
                    self.db.execute("UPDATE tracks SET file_rating=? WHERE id=?", (r["rating"], r["id"]))
                    self.db.commit()
        if done:
            log(f"fonola: {done} calificaciones escritas en los archivos")
        return done

    # -- hilo de fondo --------------------------------------------------------
    def start(self, log=print) -> None:
        def loop() -> None:
            self.scan(log)
            next_scan = time.time() + SCAN_EVERY
            while not self._stop.wait(15):
                if self._pending_since and time.time() - self._pending_since > WRITE_DELAY:
                    self._pending_since = 0.0
                    self.write_pending(log)
                if time.time() >= next_scan:
                    self.scan(log)
                    if self.pending_writes():      # p. ej. eventos que llegaron antes del primer escaneo
                        self._pending_since = self._pending_since or time.time()
                    next_scan = time.time() + SCAN_EVERY

        threading.Thread(target=loop, name="fonola", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()


def write_cover(path: Path, data: bytes | None) -> None:
    """Pone (o quita, con None) la portada incrustada: JPEG de 1200 px como máximo. Lo demás queda igual."""
    import base64

    import mutagen
    from mutagen.flac import FLAC, Picture
    from mutagen.id3 import APIC, ID3, ID3NoHeaderError
    from mutagen.mp4 import MP4, MP4Cover

    jpeg = None
    if data is not None:
        from PIL import Image

        try:
            im = Image.open(io.BytesIO(data))
            im = im.convert("RGB")
        except Exception as e:
            raise ValueError("no es una imagen válida") from e
        im.thumbnail((1200, 1200))
        out = io.BytesIO()
        im.save(out, "JPEG", quality=90)
        jpeg = out.getvalue()
    if path.suffix.lower() == ".mp3":
        try:
            tags = ID3(path)
        except ID3NoHeaderError:
            tags = ID3()
        tags.delall("APIC")
        if jpeg:
            tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=jpeg))
        tags.save(path, v2_version=tags.version[1] if tags.version[1] in (3, 4) else 3)
        return
    f = mutagen.File(path)
    if f is None:
        raise ValueError("formato no soportado")
    if f.tags is None:
        f.add_tags()
    if isinstance(f, MP4):
        if jpeg:
            f.tags["covr"] = [MP4Cover(jpeg, imageformat=MP4Cover.FORMAT_JPEG)]
        elif "covr" in f.tags:
            del f.tags["covr"]
    elif isinstance(f, FLAC):
        f.clear_pictures()
        if jpeg:
            pic = Picture()
            pic.type, pic.mime, pic.data = 3, "image/jpeg", jpeg
            f.add_picture(pic)
    else:  # Ogg Vorbis / Opus
        for k in [k for k in f.tags.keys() if k.lower() == "metadata_block_picture"]:  # noqa: SIM118
            del f.tags[k]
        if jpeg:
            pic = Picture()
            pic.type, pic.mime, pic.data = 3, "image/jpeg", jpeg
            f.tags["metadata_block_picture"] = [base64.b64encode(pic.write()).decode("ascii")]
    f.save()


def thumbnail(data: bytes, size: int) -> bytes:
    from PIL import Image

    im = Image.open(io.BytesIO(data))
    im = im.convert("RGB")
    im.thumbnail((size, size))
    out = io.BytesIO()
    im.save(out, "JPEG", quality=85)
    return out.getvalue()
