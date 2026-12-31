"""Portadas de álbumes en iTunes y Deezer: arte oficial en alta resolución, sin llave."""

from __future__ import annotations

import re

from fonola_server import net
from fonola_server.text import clean_title, corto, key, sim, split_version

ITUNES_SIZE = 1000
ITUNES = "https://itunes.apple.com/search"
DEEZER = "https://api.deezer.com/search/album"
_SINGLE_SUFFIX = re.compile(r"\s*-\s*(?:single|ep)\b", re.IGNORECASE)


def album_base(name: str | None, artist: str | None) -> str:
    """'The Prophet - Ordinary Life - Single (Radio Edit)' -> 'Ordinary Life'."""
    name = _SINGLE_SUFFIX.sub("", corto(name))
    if artist and key(name).startswith(key(artist) + " ") and " - " in name:
        name = name.split(" - ", 1)[1]
    return split_version(clean_title(name))[0] or name


def _best_album(items: list[tuple[str, str, str]], album: str, artist: str) -> str | None:
    """items: (álbum, artista, url). Devuelve la URL del que mejor coincide, validado."""
    target = album_base(album, artist)
    best = None
    for name, item_artist, url in items:
        a = sim(item_artist, artist)
        s = sim(album_base(name, item_artist), target)
        if a < 0.8 or s < 0.9:
            continue
        if best is None or (s, a) > best[0]:
            best = ((s, a), url)
    return best[1] if best else None


def itunes_cover_url(album: str, artist: str) -> str | None:
    term = f"{artist} {album_base(album, artist)}"
    for country in ("US", "MX"):
        data = net.get_json(ITUNES, params={"term": term, "entity": "album", "limit": 10, "country": country})
        items = [
            (r.get("collectionName", ""), r.get("artistName", ""), r.get("artworkUrl100", ""))
            for r in data.get("results", []) if r.get("artworkUrl100")
        ]
        url = _best_album(items, album, artist)
        if url:
            # El servidor de Apple entrega cualquier tamaño: se pide directamente 1000x1000
            return re.sub(r"/\d+x\d+bb\.", f"/{ITUNES_SIZE}x{ITUNES_SIZE}bb.", url)
    return None


def deezer_cover_url(album: str, artist: str) -> str | None:
    data = net.get_json(DEEZER, params={"q": f"{artist} {album_base(album, artist)}", "limit": 10})
    items = [
        (r.get("title", ""), (r.get("artist") or {}).get("name", ""), r.get("cover_xl", ""))
        for r in data.get("data", [])
        # Sin portada, Deezer devuelve una URL genérica sin hash ("/cover//1000x1000…")
        if r.get("cover_xl") and "/cover//" not in r["cover_xl"]
    ]
    return _best_album(items, album, artist)
