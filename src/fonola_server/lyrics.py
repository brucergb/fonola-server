"""Letras desde LRCLIB (https://lrclib.net), sincronizadas si existen."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import requests

from fonola_server import net
from fonola_server.models import Metadata
from fonola_server.text import clean_title, corto, sim, split_version, title_score

LRCLIB = "https://lrclib.net/api"
_INSTRUMENTAL = re.compile(r"\b(?:instrumental|karaoke|inst\.?)\b", re.IGNORECASE)
SYNCED_RE = re.compile(r"^\[\d{1,2}:\d{2}", re.MULTILINE)
_ARTIST_SEP = re.compile(r"\s*(?:,|&|\bfeat\.?|\bft\.?|\bx\b|\by\b|\band\b)\s*", re.IGNORECASE)


def lrc_path(audio: Path) -> Path:
    return audio.with_suffix(".lrc")


@dataclass
class Found:
    """Resultado de LRCLIB. `confident` = coincidencia segura (título, artista y duración)."""

    text: str | None
    synced: bool
    confident: bool
    track: str = ""
    artist: str = ""
    album: str = ""
    duration: float = 0.0
    instrumental: bool = False
    reason: str = ""          # por qué es dudosa


def is_synced(text: str | None) -> bool:
    return bool(text and SYNCED_RE.search(text))


def is_instrumental_title(title: str) -> bool:
    _, version = split_version(clean_title(title))
    return bool(version and _INSTRUMENTAL.search(version))


def _found(item: dict, confident: bool, reason: str = "") -> Found | None:
    base = {"track": item.get("trackName") or "", "artist": item.get("artistName") or "",
                "album": item.get("albumName") or "", "duration": float(item.get("duration") or 0)}
    if item.get("instrumental"):
        return Found(None, False, confident, instrumental=True, **base)
    if item.get("syncedLyrics"):
        return Found(item["syncedLyrics"], True, confident, reason=reason, **base)
    if item.get("plainLyrics"):
        return Found(item["plainLyrics"], False, confident, reason=reason, **base)
    return None


def _score(item: dict, title: str, artist: str, duration: float) -> tuple[float, float, float]:
    ts = title_score(item.get("trackName", ""), title)
    full = item.get("artistName") or ""
    ars = max([sim(n, artist) for n in _ARTIST_SEP.split(corto(full)) if n] + [sim(full, artist)]) if artist else 0.0
    dd = abs((item.get("duration") or 0) - duration) if duration else 0.0
    return ts, ars, dd


def search(title: str, artist: str, album: str | None, duration: float, loose: bool = False) -> Found | None:
    """Busca la letra. Con `loose=True` también prueba una búsqueda libre y marca como dudosas
    las coincidencias que no son claras (para revisarlas antes de escribirlas).
    Lanza requests.RequestException/ValueError si LRCLIB falla."""
    found = _candidates(title, artist, album, duration, loose, False)
    return found[0] if found else None


def candidates(title: str, artist: str, album: str | None, duration: float, everything: bool = False) -> list[Found]:
    """Las coincidencias de LRCLIB, la mejor primero, para elegir a mano cuando la primera no es la canción
    (títulos repetidos: «How We Roll» tiene una docena). Sin `everything` deja de preguntar en cuanto hay una
    segura; con él hace todas las consultas. Lanza lo mismo que `search`."""
    return _candidates(title, artist, album, duration, True, everything)


def _candidates(title: str, artist: str, album: str | None, duration: float, loose: bool, everything: bool) -> list[Found]:
    base, _ = split_version(clean_title(title))
    title = base or clean_title(title)
    ranked: list[tuple[float, Found]] = []
    # 1) Firma exacta: título + artista + álbum + duración (LRCLIB tolera ±2 s)
    params = {"track_name": title, "artist_name": artist}
    if album:
        params["album_name"] = album
    if duration:
        params["duration"] = round(duration)
    r = net.request("GET", f"{LRCLIB}/get", params=params)
    if r.status_code == 200:
        f = _found(r.json(), True)
        if f:
            if not everything:
                return [f]
            if not f.instrumental:
                ranked.append((float("inf"), f))

    # 2) Búsqueda por título + artista; 3) búsqueda libre (solo en modo "loose")
    queries = [{"track_name": title, "artist_name": artist}]
    if loose:
        queries.append({"q": f"{artist} {title}".strip()})
        if duration:
            # artista mal escrito o distinto: solo por título; la duración evita homónimos
            queries.append({"track_name": title})
    for q in queries:
        for item in net.get_json(f"{LRCLIB}/search", params=q) or []:
            ts, ars, dd = _score(item, title, artist, duration)
            if loose:
                title_only = list(q) == ["track_name"]
                if ts < 0.75 or (duration and dd > (2 if title_only else 5)):
                    continue
            elif ts < 0.85 or (duration and dd > 3):
                continue
            problems = []
            if ts < 0.9:
                problems.append("el título no coincide del todo")
            if artist and ars < 0.8:
                problems.append(f"otro artista ({item.get('artistName')})")
            if duration and dd > 2:
                problems.append(f"duración distinta ({dd:.0f} s)")
            if not duration:
                problems.append("sin duración para comparar")
            f = _found(item, not problems, ", ".join(problems))
            if not f or f.instrumental:
                continue
            ranked.append((ts + ars - dd / 10 + (0.3 if f.synced else 0) + (1 if f.confident else 0), f))
        if not everything and any(f.confident for _, f in ranked):
            break
    # la mejor primero (entre iguales, la que salió antes) y cada letra una sola vez
    ranked.sort(key=lambda rf: -rf[0])
    seen: set[str | None] = set()
    return [f for _, f in ranked if not (f.text in seen or seen.add(f.text))]


def find_lyrics(md: Metadata, duration: float, log: Callable[[str], None]) -> None:
    # LRCLIB indexa por título base: "Ordinary Life - Radio Edit" -> "Ordinary Life"
    if is_instrumental_title(md.title):
        log("Letras: se omiten (versión instrumental)")
        return
    artist = md.artists[0] if md.artists else md.artist
    try:
        found = search(md.title, artist, md.album, duration)
    except (requests.RequestException, ValueError) as e:
        log(f"Letras: error ({e})")
        return
    if found and found.instrumental:
        log("Letras: LRCLIB la marca como instrumental")
    elif found:
        md.lyrics, md.lyrics_synced = found.text, found.synced
        log(f"Letras: {'sincronizadas' if md.lyrics_synced else 'texto plano'} (LRCLIB)")
    else:
        log("Letras: no encontradas")
