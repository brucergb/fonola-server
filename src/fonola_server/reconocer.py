"""Qué canción es un archivo según cómo suena (AcoustID → MusicBrainz). Solo propone: no escribe nada."""

from __future__ import annotations

import re
from pathlib import Path

from mutagen import File as MutagenFile
from mutagen.flac import FLAC
from mutagen.id3 import ID3
from mutagen.mp4 import MP4

from fonola_server import net
from fonola_server.config import Config
from fonola_server.models import Seed
from fonola_server.musicbrainz import ACOUSTID, fingerprint, mb_build, mb_recording
from fonola_server.text import sim, title_score

FIELDS = ("title", "artist", "album", "albumartist", "year")
# «artistas» de MusicBrainz que no dicen quién canta: se dejan vacíos
SIN_ARTISTA = {"[unknown]", "[anonymous]", "[no artist]", "various artists", "[traditional]"}


def leer(path: Path) -> dict:
    """Etiquetas actuales: title, artist, album, albumartist, year, cover (bool), duration."""
    info = {k: "" for k in FIELDS} | {"cover": False, "duration": 0.0}
    easy = MutagenFile(path, easy=True)
    if easy is None:
        raise ValueError("formato no reconocido")
    info["duration"] = float(getattr(easy.info, "length", 0) or 0)
    tags = easy.tags or {}
    for k in ("title", "artist", "album", "albumartist"):
        v = tags.get(k)
        if v and str(v[0]).strip():
            info[k] = str(v[0]).strip()
    date = tags.get("date") or tags.get("originaldate")
    if date and str(date[0]).strip():
        info["year"] = str(date[0]).strip()[:4]
    full = MutagenFile(path)
    if isinstance(full, FLAC):
        info["cover"] = bool(full.pictures)
    elif isinstance(full, MP4):
        info["cover"] = bool((full.tags or {}).get("covr"))
    elif full is not None and isinstance(full.tags, ID3):
        info["cover"] = bool(full.tags.getall("APIC"))
    return info


def _norm(s: str) -> str:
    return re.sub(r"[^\w]+", " ", (s or "").lower()).strip()


def adivinar(stem: str) -> tuple[str, str]:
    """(artista, título) del nombre del archivo «Artista - Título» (solo como semilla de búsqueda)."""
    stem = re.sub(r"^\d{1,3}[\s.\-_]+", "", stem.replace("_", " ")).strip()
    for sep in (" - ", " – ", " — ", "- "):
        if sep in stem:
            a, t = stem.split(sep, 1)
            return a.strip(), t.strip()
    return "", stem


def contradice(t_huella: str, a_huella: list[str], titulo: str, artista: str) -> bool:
    """¿La canción de la huella es otra que la que dice el archivo (etiquetas o nombre)?"""
    if titulo and title_score(t_huella, titulo) < 0.5 and _norm(t_huella) not in _norm(titulo):
        return True
    if artista:
        names = [a for a in a_huella if a]
        close = max((sim(a, artista) for a in names), default=0) >= 0.5
        inside = any(_norm(a) in _norm(artista) or _norm(artista) in _norm(a) for a in names)
        return not (close or inside)
    return False


def acoustid_best(cfg: Config, path: Path, seed: Seed) -> tuple[float, str, str] | None:
    """(score, recording_id, acoustid_id) de la mejor coincidencia, o None."""
    fp = fingerprint(str(path))
    if not fp:
        raise RuntimeError("no se pudo calcular la huella (fpcalc)")
    duration, fprint = fp
    r = net.request("POST", ACOUSTID, data={
        "client": cfg.acoustid_key, "duration": duration, "fingerprint": fprint,
        "meta": "recordings releasegroups", "format": "json",
    })
    data = r.json()
    if data.get("status") != "ok":
        raise RuntimeError(f"AcoustID: {data.get('error', {}).get('message', r.status_code)}")
    best = None
    for res in data.get("results", []):
        score = float(res.get("score", 0))
        for rec in res.get("recordings", []) or []:
            if not rec.get("title"):
                continue   # grabación sin datos (solo el id)
            names = [a.get("name", "") for a in rec.get("artists", [])]
            # la huella manda; si el archivo trae título o artista, desempatan
            bonus = 0.0
            if seed.title:
                bonus += 0.3 * title_score(rec["title"], seed.title)
            if seed.main_artist:
                bonus += 0.3 * max((sim(n, seed.main_artist) for n in names), default=0.0)
            own = any(rg.get("type") in ("Album", "Single", "EP") and not rg.get("secondarytypes")
                      for rg in rec.get("releasegroups", []) or [])
            key = score * 2 + bonus + (0.2 if own else 0)
            if best is None or key > best[0]:
                best = (key, score, rec["id"], res["id"])
    return (best[1], best[2], best[3]) if best else None


def sugerir(cfg: Config, path: Path) -> dict:
    """Los datos completos de la canción según su huella, para que la persona los compare y elija (Fonola,
    «Buscar datos correctos»). `found` False: AcoustID no la conoce. `doubt`: la huella dice otra canción que
    la que dicen las etiquetas o el nombre; se enseña con aviso. Sin género: ese nunca se propone."""
    info = leer(path)
    g_artist, g_title = adivinar(path.stem)
    title, artist = info["title"] or g_title, info["artist"] or g_artist
    seed = Seed(title=title, artists=[artist] if artist else [], album=info["album"] or None, duration=info["duration"])
    hit = acoustid_best(cfg, path, seed)
    if not hit or hit[0] < 0.5:
        return {"found": False}
    md = mb_build(mb_recording(hit[1]), seed)
    limpio = [a for a in (md.artists or [md.artist]) if a and a.strip().lower() not in SIN_ARTISTA]
    # solo está en compilaciones: su álbum, año y pista no son de la canción
    weak = md.album_weak
    par = lambda n, total: f"{n}/{total}" if n and total else str(n or "")
    return {
        "found": True, "score": round(hit[0], 3),
        "doubt": contradice(md.title, md.artists or [md.artist], title, artist),
        "title": md.title, "artists": limpio,
        "album": "" if weak else md.album or "",
        "albumartist": "" if weak or (md.album_artist or "").strip().lower() in SIN_ARTISTA else md.album_artist or "",
        "year": "" if weak else md.year or "",
        "track": "" if weak else par(md.track, md.track_total),
        "disc": "" if weak else par(md.disc, md.disc_total),
    }
