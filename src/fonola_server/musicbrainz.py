"""La huella del audio (fpcalc) y las grabaciones y álbumes de MusicBrainz."""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Callable

from fonola_server import net
from fonola_server.models import Metadata, Seed
from fonola_server.text import clean_title, lucene, sim, split_version, title_score

MB = "https://musicbrainz.org/ws/2"
ACOUSTID = "https://api.acoustid.org/v2/lookup"

Log = Callable[[str], None]

_WEAK_SECONDARY = {"Compilation", "DJ-mix", "Live", "Mixtape/Street"}


def fingerprint(path: str) -> tuple[int, str] | None:
    if not shutil.which("fpcalc"):
        return None
    try:
        out = subprocess.run(
            ["fpcalc", "-json", path], check=False, capture_output=True, text=True, encoding="utf-8", timeout=120
        )
        data = json.loads(out.stdout)
        return round(data["duration"]), data["fingerprint"]
    except Exception:  # noqa: BLE001 (fpcalc ausente, sin salida o JSON raro: sin huella)
        return None


def _credit(credits: list[dict]) -> tuple[str, list[str], list[str]]:
    text = "".join(c.get("name", "") + c.get("joinphrase", "") for c in credits)
    names = [c.get("name", "") for c in credits]
    ids = [c["artist"]["id"] for c in credits if c.get("artist")]
    return text.strip(), names, ids


def _canonical_bonus(rec: dict, main_artist: str) -> float:
    """Favorece la grabación 'canónica': muchas apariciones y releases oficiales propios
    (MusicBrainz tiene duplicados que solo existen en compilaciones o bootlegs)."""
    releases = rec.get("releases") or []
    bonus = min(len(releases), 30) / 300          # hasta +0.10
    for rl in releases:
        rg = rl.get("release-group") or {}
        own = any(sim(c.get("name"), main_artist) >= 0.8 for c in rl.get("artist-credit") or [])
        if rl.get("status") == "Official" and own and not rg.get("secondary-types"):
            bonus += 0.15
            break
    return bonus


def mb_search(seed: Seed, log: Log | None, max_diff: float = 10) -> list[dict]:
    """Grabaciones candidatas validadas, de la mejor a la peor."""
    base_title = split_version(clean_title(seed.title))[0] or clean_title(seed.title)
    base = f"recording:({lucene(base_title)})"
    if seed.main_artist:
        base += f" AND artist:({lucene(seed.main_artist)})"
    queries = [base]
    if seed.duration and max_diff <= 10:
        ms = int(seed.duration * 1000)
        queries.insert(0, f"{base} AND dur:[{ms - 10000} TO {ms + 10000}]")

    candidates: dict[str, dict] = {}
    for query in queries:
        data = net.get_json(f"{MB}/recording", params={"query": query, "fmt": "json", "limit": 25})
        for rec in data.get("recordings", []):
            candidates.setdefault(rec["id"], rec)

    scored = []
    for rec in candidates.values():
        t = title_score(rec.get("title", ""), seed.title)
        names = [c.get("name", "") for c in rec.get("artist-credit", [])]
        a = max((sim(n, seed.main_artist) for n in names), default=0.0) if seed.main_artist else 0.7
        diff = None
        if rec.get("length") and seed.duration:
            diff = abs(rec["length"] / 1000 - seed.duration)
        # Validación estricta: el score de MB por sí solo no es confiable
        if t < 0.85 or a < 0.7 or (diff is not None and diff > max_diff):
            continue
        score = t * 0.6 + a * 0.4 - (min(diff, 10) / 50 if diff is not None else 0.05)
        score += _canonical_bonus(rec, seed.main_artist)
        scored.append((score, rec))
    scored.sort(key=lambda x: x[0], reverse=True)
    if log:
        if scored:
            rec = scored[0][1]
            log(f"MusicBrainz: «{rec['title']}» de {_credit(rec.get('artist-credit', []))[0]}")
        else:
            log("MusicBrainz: sin coincidencia por texto que pase la validación")
    return [rec for _, rec in scored]


def _is_weak(release: dict, artist_id: str | None) -> bool:
    """Compilación/DJ-mix o release de otro artista (Various Artists, etc.)."""
    rg = release.get("release-group") or {}
    if set(rg.get("secondary-types") or []) & _WEAK_SECONDARY:
        return True
    rel_ids = {c["artist"]["id"] for c in release.get("artist-credit", []) if c.get("artist")}
    return bool(artist_id and rel_ids and artist_id not in rel_ids)


def _rank_releases(releases: list[dict], seed: Seed, artist_id: str | None) -> list[dict]:
    def rank(r: dict):
        s = 0
        if r.get("status") == "Official":
            s += 10
        rg = r.get("release-group") or {}
        s += {"Album": 6, "EP": 5, "Single": 4}.get(rg.get("primary-type"), 0)
        if set(rg.get("secondary-types") or []) & _WEAK_SECONDARY:
            s -= 8
        # Releases de otro artista (Various Artists, soundtracks ajenos) van al final
        rel_ids = {c["artist"]["id"] for c in r.get("artist-credit", []) if c.get("artist")}
        if artist_id and rel_ids and artist_id not in rel_ids:
            s -= 12
        # Umbral alto: "Nidone / X" vs "X" ya da 0.85 y no es el mismo álbum
        if seed.album and sim(r.get("title"), seed.album) >= 0.95:
            s += 15
        return (-s, r.get("date") or "9999")

    return sorted(releases, key=rank)


def _top_genre(genres: list[dict] | None) -> str | None:
    if not genres:
        return None
    g = max(genres, key=lambda x: x.get("count", 0))["name"]
    return g.title() if g.islower() else g


def mb_recording(recording_id: str) -> dict:
    return net.get_json(
        f"{MB}/recording/{recording_id}",
        params={"inc": "releases+release-groups+artist-credits+genres+isrcs", "fmt": "json"},
    )


def mb_build(rec: dict, seed: Seed, release_id: str | None = None) -> Metadata:
    """Metadata a partir de una grabación; con release_id usa ese release, si no elige el mejor."""
    credit, names, ids = _credit(rec.get("artist-credit", []))
    md = Metadata(
        title=rec.get("title", ""),
        artist=credit,
        artists=names,
        mb_recording_id=rec["id"],
        mb_artist_ids=ids,
        isrc=(rec.get("isrcs") or [None])[0],
        identified_by="MusicBrainz",
    )
    genre = _top_genre(rec.get("genres"))
    if not genre:
        for c in rec.get("artist-credit", []):
            genre = _top_genre((c.get("artist") or {}).get("genres"))
            if genre:
                break
    if release_id is None:
        ranked = _rank_releases(rec.get("releases") or [], seed, ids[0] if ids else None)
        release_id = ranked[0]["id"] if ranked else None
    if release_id:
        genre = mb_apply_release(md, release_id, seed, genre)
    md.genre = genre
    return md


def mb_apply_release(md: Metadata, release_id: str, seed: Seed, genre: str | None = None) -> str | None:
    """Llena álbum/pista/disco/año desde un release. Si md no trae grabación (release
    forzado por el usuario), ubica la pista por título y duración. Devuelve el género."""
    rel = net.get_json(
        f"{MB}/release/{release_id}",
        params={"inc": "artist-credits+labels+release-groups+genres+recordings", "fmt": "json"},
    )
    best = None
    for medium in rel.get("media", []):
        for tr in medium.get("tracks", []):
            rec_id = (tr.get("recording") or {}).get("id")
            if md.mb_recording_id:
                if rec_id == md.mb_recording_id:
                    best = (99.0, medium, tr)
            else:
                s = title_score(tr.get("title", ""), seed.title)
                if tr.get("length") and seed.duration:
                    s -= min(abs(tr["length"] / 1000 - seed.duration), 30) / 100
                if s >= 0.75 and (best is None or s > best[0]):
                    best = (s, medium, tr)
        if best and best[0] >= 99.0:   # 99.0 = coincidencia exacta (centinela); las demás son ≤ 1
            break
    if best:
        _, medium, tr = best
        md.track = tr.get("position")
        md.track_total = medium.get("track-count")
        md.disc = medium.get("position")
        md.mb_release_track_id = tr.get("id")
        if not md.mb_recording_id:
            rec = tr.get("recording") or {}
            md.mb_recording_id = rec.get("id")
            md.title = tr.get("title") or md.title
            credit, names, ids = _credit(tr.get("artist-credit") or rec.get("artist-credit") or [])
            if credit:
                md.artist, md.artists, md.mb_artist_ids = credit, names, ids

    md.mb_release_id = rel["id"]
    md.album = rel.get("title")
    _, a_names, a_ids = _credit(rel.get("artist-credit", []))
    md.album_artist = a_names[0] if a_names else None
    md.mb_album_artist_ids = a_ids[:1]
    md.disc_total = len(rel.get("media", [])) or None
    rg = rel.get("release-group") or {}
    md.mb_release_group_id = rg.get("id")
    date = rg.get("first-release-date") or rel.get("date") or ""
    md.year = date[:4] or None
    labels = rel.get("label-info") or []
    if labels and labels[0].get("label"):
        md.label = labels[0]["label"].get("name")
    md.album_weak = _is_weak(rel, md.mb_artist_ids[0] if md.mb_artist_ids else None)
    if not genre:
        genre = _top_genre(rel.get("genres"))
    if not genre and rg.get("id"):
        rgd = net.get_json(f"{MB}/release-group/{rg['id']}", params={"inc": "genres", "fmt": "json"})
        genre = _top_genre(rgd.get("genres"))
    return genre


def _clear_mb_album(md: Metadata) -> None:
    md.mb_release_id = md.mb_release_group_id = md.mb_release_track_id = None
    md.mb_album_artist_ids = []
    md.album = md.album_artist = None
    md.track = md.track_total = md.disc = md.disc_total = None
    md.label = None
