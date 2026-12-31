"""Lectura y escritura de etiquetas con mutagen (MP3/ID3v2.3, M4A, Opus/Ogg, FLAC)."""

from __future__ import annotations

import base64
import re
from pathlib import Path

from mutagen import File as MutagenFile
from mutagen.flac import FLAC, Picture
from mutagen.id3 import (
    APIC,
    ID3,
    TALB,
    TCON,
    TDRC,
    TIT2,
    TPE1,
    TPE2,
    TPOS,
    TPUB,
    TRCK,
    TSRC,
    TXXX,
    UFID,
    USLT,
    WOAS,
    ID3NoHeaderError,
)
from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm

from fonola_server.models import Metadata

SUPPORTED = {".mp3", ".m4a", ".mp4", ".opus", ".ogg", ".flac"}


def _num(n, total) -> str | None:
    if not n:
        return None
    return f"{n}/{total}" if total else str(n)


def _rg(md: Metadata) -> dict[str, str]:
    out = {}
    if md.rg_track_gain is not None:
        out["REPLAYGAIN_TRACK_GAIN"] = f"{md.rg_track_gain:+.2f} dB"
        out["REPLAYGAIN_TRACK_PEAK"] = f"{md.rg_track_peak:.6f}"
    if md.rg_album_gain is not None:
        out["REPLAYGAIN_ALBUM_GAIN"] = f"{md.rg_album_gain:+.2f} dB"
        out["REPLAYGAIN_ALBUM_PEAK"] = f"{md.rg_album_peak:.6f}"
    return out


def _freeform(md: Metadata) -> dict[str, str]:
    """Etiquetas extra con los nombres que usa MusicBrainz Picard (Jellyfin las reconoce)."""
    pairs = {
        "MusicBrainz Album Id": md.mb_release_id,
        "MusicBrainz Release Group Id": md.mb_release_group_id,
        "MusicBrainz Release Track Id": md.mb_release_track_id,
        "MusicBrainz Artist Id": "/".join(md.mb_artist_ids) or None,
        "MusicBrainz Album Artist Id": "/".join(md.mb_album_artist_ids) or None,
        "Acoustid Id": md.acoustid_id,
        "DISCOGS_RELEASE_ID": str(md.discogs_release_id) if md.discogs_release_id else None,
        "ARTISTS": "/".join(md.artists) if len(md.artists) > 1 else None,
        "ITUNESADVISORY": "1" if md.explicit else None,
    }
    return {k: v for k, v in pairs.items() if v}


def write(path: Path, md: Metadata) -> None:
    ext = path.suffix.lower()
    if ext == ".mp3":
        _write_id3(path, md)
    elif ext in (".m4a", ".mp4"):
        _write_mp4(path, md)
    elif ext in (".opus", ".ogg", ".flac"):
        _write_vorbis(path, md)
    else:
        raise ValueError(f"Formato no soportado: {ext}")


def _write_id3(path: Path, md: Metadata) -> None:
    try:
        tags = ID3(path)
    except ID3NoHeaderError:
        tags = ID3()

    def text(frame, value):
        tags.delall(frame.__name__)
        if value:
            tags.add(frame(encoding=3, text=[str(value)]))

    text(TIT2, md.title)
    text(TPE1, md.artist)
    text(TPE2, md.album_artist)
    text(TALB, md.album)
    text(TDRC, md.year)
    text(TRCK, _num(md.track, md.track_total))
    text(TPOS, _num(md.disc, md.disc_total))
    text(TCON, md.genre)
    text(TSRC, md.isrc)
    text(TPUB, md.label)

    for desc, value in {**_freeform(md), **_rg(md)}.items():
        tags.delall(f"TXXX:{desc}")
        tags.add(TXXX(encoding=3, desc=desc, text=[value]))
    if md.mb_recording_id:
        tags.delall("UFID:http://musicbrainz.org")
        tags.add(UFID(owner="http://musicbrainz.org", data=md.mb_recording_id.encode()))
    if md.source_url:
        tags.delall("WOAS")
        tags.add(WOAS(url=md.source_url))
    if md.lyrics:
        tags.delall("USLT")
        tags.add(USLT(encoding=3, lang="und", desc="", text=md.lyrics))
    if md.cover:
        tags.delall("APIC")
        tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=md.cover))

    # ID3v2.3: la versión más compatible (autoestéreos, reproductores viejos, Windows)
    tags.update_to_v23()
    tags.save(path, v2_version=3)


def _write_mp4(path: Path, md: Metadata) -> None:
    f = MP4(path)
    if f.tags is None:
        f.add_tags()
    t = f.tags

    def put(k, v):
        if v:
            t[k] = [v]
        elif k in t:
            del t[k]

    put("©nam", md.title)
    put("©ART", md.artist)
    put("aART", md.album_artist)
    put("©alb", md.album)
    put("©day", md.year)
    put("©gen", md.genre)
    put("©lyr", md.lyrics)
    if md.track:
        t["trkn"] = [(md.track, md.track_total or 0)]
    if md.disc:
        t["disk"] = [(md.disc, md.disc_total or 0)]
    if md.cover:
        t["covr"] = [MP4Cover(md.cover, imageformat=MP4Cover.FORMAT_JPEG)]
    extra = {**_freeform(md), **_rg(md)}
    if md.mb_recording_id:
        extra["MusicBrainz Track Id"] = md.mb_recording_id
    if md.isrc:
        extra["ISRC"] = md.isrc
    for k, v in extra.items():
        name = k.lower() if k.startswith("REPLAYGAIN") else k
        t[f"----:com.apple.iTunes:{name}"] = [MP4FreeForm(v.encode("utf-8"))]
    f.save()


def _write_vorbis(path: Path, md: Metadata) -> None:
    f = MutagenFile(path)
    if f.tags is None:
        f.add_tags()

    def put(k, v):
        if v:
            f[k] = [str(v)]
        elif k in f:
            del f[k]

    put("TITLE", md.title)
    put("ARTIST", md.artist)
    put("ALBUMARTIST", md.album_artist)
    put("ALBUM", md.album)
    put("DATE", md.year)
    put("TRACKNUMBER", md.track)
    put("TRACKTOTAL", md.track_total)
    put("DISCNUMBER", md.disc)
    put("DISCTOTAL", md.disc_total)
    put("GENRE", md.genre)
    put("ISRC", md.isrc)
    put("LABEL", md.label)
    put("LYRICS", md.lyrics)
    put("MUSICBRAINZ_TRACKID", md.mb_recording_id)
    put("MUSICBRAINZ_ALBUMID", md.mb_release_id)
    put("MUSICBRAINZ_RELEASEGROUPID", md.mb_release_group_id)
    put("MUSICBRAINZ_RELEASETRACKID", md.mb_release_track_id)
    put("ACOUSTID_ID", md.acoustid_id)
    put("DISCOGS_RELEASE_ID", md.discogs_release_id)
    put("WEBSITE", md.source_url)
    put("ITUNESADVISORY", "1" if md.explicit else None)
    if md.mb_artist_ids:
        f["MUSICBRAINZ_ARTISTID"] = md.mb_artist_ids
    if md.mb_album_artist_ids:
        f["MUSICBRAINZ_ALBUMARTISTID"] = md.mb_album_artist_ids
    if len(md.artists) > 1:
        f["ARTISTS"] = md.artists
    for k, v in _rg(md).items():
        f[k] = [v]
    if path.suffix.lower() == ".opus" and md.rg_track_gain is not None:
        # Opus define R128_* en Q7.8 relativo a -23 LUFS (5 dB por debajo de ReplayGain)
        f["R128_TRACK_GAIN"] = [str(round((md.rg_track_gain - 5) * 256))]
        if md.rg_album_gain is not None:
            f["R128_ALBUM_GAIN"] = [str(round((md.rg_album_gain - 5) * 256))]

    if md.cover:
        pic = Picture()
        pic.type = 3
        pic.mime = "image/jpeg"
        pic.desc = "Cover"
        pic.data = md.cover
        if isinstance(f, FLAC):
            f.clear_pictures()
            f.add_picture(pic)
        else:
            f["METADATA_BLOCK_PICTURE"] = [base64.b64encode(pic.write()).decode("ascii")]
    f.save()


def write_lyrics(path: Path, text: str) -> None:
    """Escribe SOLO la letra; el resto de las etiquetas (y la versión de ID3) quedan igual."""
    ext = path.suffix.lower()
    if ext == ".mp3":
        try:
            tags = ID3(path)
            v2 = tags.version[1]
        except ID3NoHeaderError:
            tags, v2 = ID3(), 3
        tags.delall("USLT")
        tags.add(USLT(encoding=3, lang="und", desc="", text=text))
        if v2 == 4:
            tags.save(path, v2_version=4)
        else:
            tags.update_to_v23()
            tags.save(path, v2_version=3)
    elif ext in (".m4a", ".mp4"):
        f = MP4(path)
        if f.tags is None:
            f.add_tags()
        f.tags["©lyr"] = [text]
        f.save()
    elif ext in (".opus", ".ogg", ".flac"):
        f = MutagenFile(path)
        if f is None:
            raise ValueError(f"No se pudo leer {path}")
        if f.tags is None:
            f.add_tags()
        f["LYRICS"] = [text]
        if "UNSYNCEDLYRICS" in f:
            del f["UNSYNCEDLYRICS"]   # evita que queden dos letras distintas
        f.save()
    else:
        raise ValueError(f"Formato no soportado: {ext}")


# ---------------------------------------------------------------------------
# Lectura (modo --path y --tags-from)
# ---------------------------------------------------------------------------

def _split_num(value) -> tuple[int | None, int | None]:
    m = re.match(r"\s*(\d+)(?:\s*/\s*(\d+))?", str(value or ""))
    if not m:
        return None, None
    return int(m.group(1)), (int(m.group(2)) if m.group(2) else None)


def read_lyrics(path: Path) -> str | None:
    f = MutagenFile(path)
    if f is None or f.tags is None:
        return None
    if isinstance(f.tags, ID3):
        uslt = f.tags.getall("USLT")
        return uslt[0].text if uslt else None
    if isinstance(f, MP4):
        v = f.tags.get("©lyr")
        return v[0] if v else None
    for k in ("LYRICS", "UNSYNCEDLYRICS"):
        if k in f.tags:
            return f.tags[k][0]
    return None


def read_metadata(path: Path) -> Metadata:
    """Todos los metadatos útiles de un archivo ya etiquetado (para copiarlos a otro)."""
    easy = MutagenFile(path, easy=True)
    if easy is None:
        raise ValueError(f"No se pudo leer {path}")
    tags = easy.tags or {}

    def first(k):
        v = tags.get(k)
        return v[0] if v else None

    track, track_total = _split_num(first("tracknumber"))
    disc, disc_total = _split_num(first("discnumber"))
    artist = first("artist") or ""
    basic = read_basic(path)
    return Metadata(
        title=first("title") or path.stem,
        artist=artist,
        artists=tags.get("artists") or ([artist] if artist else []),
        album=first("album"),
        album_artist=first("albumartist"),
        year=(str(first("date") or first("originaldate") or "")[:4] or None),
        track=track,
        track_total=track_total,
        disc=disc,
        disc_total=disc_total,
        genre=first("genre"),
        isrc=first("isrc"),
        mb_recording_id=first("musicbrainz_trackid"),
        mb_release_id=first("musicbrainz_albumid"),
        mb_release_group_id=first("musicbrainz_releasegroupid"),
        lyrics=read_lyrics(path),
        cover=basic["cover"],
        identified_by=f"copiado de {path.name}",
    )

def read_basic(path: Path) -> dict:
    """Título, artista, álbum, año, duración y portada incrustada (si hay)."""
    info: dict = {"title": None, "artist": None, "album": None, "albumartist": None,
                  "year": None, "duration": 0.0, "cover": None}
    easy = MutagenFile(path, easy=True)
    if easy is None:
        return info
    info["duration"] = float(getattr(easy.info, "length", 0) or 0)
    tags = easy.tags or {}
    for k in ("title", "artist", "album", "albumartist"):
        v = tags.get(k)
        if v:
            info[k] = v[0]
    date = tags.get("date") or tags.get("year")
    if date:
        info["year"] = str(date[0])[:4]

    full = MutagenFile(path)
    try:
        if isinstance(full.tags, ID3):
            apic = full.tags.getall("APIC")
            if apic:
                info["cover"] = apic[0].data
        elif isinstance(full, MP4) and full.tags and "covr" in full.tags:
            info["cover"] = bytes(full.tags["covr"][0])
        elif isinstance(full, FLAC) and full.pictures:
            info["cover"] = full.pictures[0].data
        elif full.tags and "METADATA_BLOCK_PICTURE" in full.tags:
            info["cover"] = Picture(base64.b64decode(full.tags["METADATA_BLOCK_PICTURE"][0])).data
    except Exception:  # noqa: BLE001, S110 (etiquetas dañadas: se devuelve lo que se pudo leer)
        pass
    return info
