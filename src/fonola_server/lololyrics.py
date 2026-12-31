"""Lololyrics (www.lololyrics.com): letras de música electrónica (hardstyle, hardcore, trance…).

Su API (api.lololyrics.com) ya no existe y el buscador del sitio es de Google (solo en el navegador),
pero las páginas de artista (/artist/Nombre) listan todas sus letras. robots.txt las permite.
Las letras son SOLO texto plano (sin tiempos): sirven para sincronizarlas después con
una alineación con IA, no se escriben directo en el audio.

    lololyrics --list no-encontradas.txt --out letras-texto
"""

from __future__ import annotations

import csv
import hashlib
import html
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote_plus

from fonola_server import net
from fonola_server.text import corto, key, split_artists, title_score

BASE = "https://www.lololyrics.com"
_LINK = re.compile(r'href="(/lyrics/\d+\.html)" class="bbcode_url artist">([^<]+)')
_BODY = re.compile(r'id="lyrics_txt"[^>]*>(.*?)</div>', re.DOTALL)

_DAY = 86400.0
_cache: dict[str, tuple[float, list[tuple[str, str]]]] = {}   # artista → (cuándo, canciones); dura un día
_locks: dict[str, threading.Lock] = {}
_guard = threading.Lock()


@dataclass
class Hit:
    url: str
    title: str
    artist: str
    score: float

    @property
    def confident(self) -> bool:
        return self.score >= 0.9


def artist_tracks(artist: str) -> list[tuple[str, str]]:
    """[(url, título)] de la página del artista (una sola petición por artista, compartida entre hilos)."""
    k = artist.casefold().strip()
    with _guard:
        lock = _locks.setdefault(k, threading.Lock())
    with lock:
        at, found = _cache.get(k, (0.0, []))
        if not at or time.time() - at > _DAY:
            r = net.request("GET", f"{BASE}/artist/{quote_plus(artist.strip())}")
            if not r.ok and r.status_code != 404:
                return found                 # falló el sitio: no se recuerda como «no tiene»
            found = [(u, html.unescape(t).strip()) for u, t in _LINK.findall(r.text)] if r.ok else []
            _cache[k] = (time.time(), found)
        return found


def find(title: str, artist: str) -> Hit | None:
    """Busca la canción en la página de cada artista (el completo y, si hay varios, cada uno)."""
    names = list(dict.fromkeys([artist, *split_artists(artist)]))
    best: Hit | None = None
    for name in names:
        if not name.strip():
            continue
        base = re.split(r"\s+[-–—]\s+|\s*[\(\[]", corto(title))[0]
        for url, cand in artist_tracks(name):
            s = title_score(cand, title)
            if s < 0.8 and key(base) and key(base) == key(re.split(r"\s+[-–—]\s+|\s*[\(\[]", corto(cand))[0]):
                s = 0.85   # mismo título sin el sufijo ("- Official Anthem", "- Reamp 2012"…): para revisar
            if s >= 0.8 and (best is None or s > best.score):
                best = Hit(BASE + url, cand, name, s)
        if best and best.confident:
            break
    return best


def search(title: str, artist: str) -> dict | None:
    """La letra de esa canción, si el título coincide bien: {text, track, artist}."""
    hit = find(title, artist)
    if not hit or not hit.confident:
        return None
    text = fetch(hit.url)
    return {"text": text, "track": hit.title, "artist": hit.artist} if text else None


def fetch(url: str) -> str | None:
    r = net.request("GET", url)
    m = _BODY.search(r.text) if r.ok else None
    if not m:
        return None
    text = re.sub(r"<br\s*/?>", "\n", m.group(1))
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    lines = [ln.strip() for ln in text.splitlines()]
    out = "\n".join(lines).strip()
    return re.sub(r"\n{3,}", "\n\n", out) or None


def text_path(out: Path, audio: Path) -> Path:
    """Nombre estable del .txt en la carpeta de salida (no se guarda junto al audio)."""
    h = hashlib.sha1(str(audio).casefold().encode("utf-8")).hexdigest()[:12]
    return out / f"{audio.stem[:80]} [{h}].txt"


INDEX_FIELDS = ["archivo", "artista", "título", "resultado", "lolo_artista", "lolo_título", "similitud", "url",
                "texto"]


def load_index(out: Path) -> dict[str, dict]:
    p = out / "indice.csv"
    if not p.is_file():
        return {}
    with open(p, encoding="utf-8-sig", newline="") as fh:
        return {r["archivo"]: r for r in csv.DictReader(fh)}


def save_index(out: Path, rows: dict[str, dict]) -> None:
    with open(out / "indice.csv", "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, INDEX_FIELDS)
        w.writeheader()
        for k in sorted(rows, key=str.casefold):
            w.writerow({f: rows[k].get(f, "") for f in INDEX_FIELDS})
