"""Normalización de títulos/artistas y comparación difusa."""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher

_FEAT_PAREN = re.compile(r"\s*[\(\[]\s*(?:feat\.?|ft\.?|featuring)\s+([^\)\]]*)[\)\]]", re.IGNORECASE)
_FEAT_TAIL = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\s+(.*)$", re.IGNORECASE)
_JUNK = re.compile(
    r"\s*[\(\[][^\)\]]*\b(?:official|oficial|video|v[ií]deo|audio|lyrics?|letra|"
    r"visuali[sz]er|hd|hq|4k|mv|m/v|clip)\b[^\)\]]*[\)\]]",
    re.IGNORECASE,
)
_ARTIST_SPLIT = re.compile(r"\s*(?:,|&|/|;|\bfeat\.?|\bft\.?|\bfeaturing\b)\s*", re.IGNORECASE)


# Varias regex de aquí y de libindex/lyrics/cover son cuadráticas con espacios repetidos (Sonar S8786):
# con 10,000 caracteres tardan ~9 s. Un título real cabe de sobra en 500 (YouTube permite 100), así que
# el texto se recorta antes de pasarlo por ellas: mismo resultado con datos reales, peor caso acotado.
MAX_TEXTO = 500


def corto(s: str | None) -> str:
    return (s or "")[:MAX_TEXTO]


def norm(text: str) -> str:
    """minúsculas, sin acentos ni signos, espacios simples."""
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def strip_feat(title: str) -> tuple[str, list[str]]:
    """'Canción (feat. X & Y)' -> ('Canción', ['X', 'Y'])."""
    title = corto(title)
    feats: list[str] = []
    for m in _FEAT_PAREN.finditer(title):
        feats += split_artists(m.group(1))
    title = _FEAT_PAREN.sub("", title)
    m = _FEAT_TAIL.search(title)
    if m:
        feats += split_artists(m.group(1))
        title = title[: m.start()]
    return title.strip(), feats


def clean_title(title: str) -> str:
    """Quita '(Official Video)', '(feat. …)', etc."""
    title = _JUNK.sub("", corto(title))
    title, _ = strip_feat(title)
    return title.strip(" -–—")


def split_artists(text: str) -> list[str]:
    return [a.strip() for a in _ARTIST_SPLIT.split(corto(text)) if a.strip()]


def key(s: str) -> str:
    s = unicodedata.normalize("NFKD", (s or "").casefold())
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[\W_]+", " ", s).strip()


def sim(a: str | None, b: str | None) -> float:
    if not a or not b:
        return 0.0
    ka, kb = key(a), key(b)
    if ka == kb:
        return 1.0
    return SequenceMatcher(None, ka, kb).ratio()


# Sufijos de versión: "(Radio Edit)", "[Extended Mix]", " - Radio Edit", …
_VERSION_WORDS = (
    r"radio|edit|mix|remix|version|versi[oó]n|rework|remaster(?:ed)?|bootleg|vip|extended|club|dub|"
    r"instrumental|acoustic|ac[uú]stic[oa]|live|en vivo|original|short|long|single|album|clean|"
    r"explicit|sped up|slowed|tv[- ]size|karaoke|cover"
)
_VERSION_PAREN = re.compile(rf"\s*[\(\[]([^\)\]]*\b(?:{_VERSION_WORDS})\b[^\)\]]*)[\)\]]", re.IGNORECASE)
_VERSION_DASH = re.compile(rf"\s+[-–—]\s+([^-–—]*\b(?:{_VERSION_WORDS})\b[^-–—]*)$", re.IGNORECASE)
# Versiones que en realidad son otra canción/otra grabación muy distinta
_MAJOR_VERSION = re.compile(
    r"\b(?:instrumental|remix|live|en vivo|acoustic|ac[uú]stic[oa]|vip|bootleg|rework|dub|"
    r"sped up|slowed|karaoke|cover)\b", re.IGNORECASE,
)


def split_version(title: str) -> tuple[str, str | None]:
    """'Ordinary Life (Radio Edit)' / 'Ordinary Life - Radio Edit' -> ('Ordinary Life', 'Radio Edit')."""
    title = title or ""
    versions = [m.group(1).strip() for m in _VERSION_PAREN.finditer(title)]
    base = _VERSION_PAREN.sub("", title)
    m = _VERSION_DASH.search(base)
    if m:
        versions.append(m.group(1).strip())
        base = base[: m.start()]
    return base.strip(), (" ".join(versions) or None)


def title_score(candidate: str | None, target: str | None) -> float:
    """Similitud de títulos que entiende las versiones: 'X (Radio Edit)' ≈ 'X', pero
    'X (Instrumental)' ≠ 'X' y 'X (Remix)' ≠ 'X (Radio Edit)'."""
    if not candidate or not target:
        return 0.0
    bc, vc = split_version(clean_title(candidate))
    bt, vt = split_version(clean_title(target))
    score = sim(bc or candidate, bt or target)
    if key(vc or "") == key(vt or ""):
        return score
    major_c = bool(vc and _MAJOR_VERSION.search(vc))
    major_t = bool(vt and _MAJOR_VERSION.search(vt))
    if vc and vt:
        return score - (0.3 if (major_c or major_t) and sim(vc, vt) < 0.8 else 0.05)
    # Solo uno trae versión: penaliza fuerte si es una versión "mayor" (instrumental, remix…)
    return score - (0.3 if (major_c or major_t) else 0.05)


_PUNCT = str.maketrans({
    "‐": "-", "‑": "-", "‒": "-", "−": "-",
    "‘": "'", "’": "'", "‛": "'", "′": "'",
    "“": '"', "”": '"', "″": '"',
    "…": "...", " ": " ",
})


def ascii_punct(s: str | None) -> str | None:
    """Puntuación tipográfica de MusicBrainz -> ASCII (como la opción de Picard), para que
    nombres de carpeta/archivo coincidan con los ya existentes en la biblioteca."""
    return s.translate(_PUNCT) if s else s


def lucene(s: str) -> str:
    """Escapa texto libre para una consulta Lucene (MusicBrainz)."""
    return re.sub(r'[+\-&|!(){}\[\]^"~*?:\\/]', " ", s or "").strip()


def discogs_name(name: str) -> str:
    """'Arianna (14)' / 'Stephanie*' -> 'Arianna' / 'Stephanie'."""
    name = corto(name).strip().rstrip("*")
    return re.sub(r"\s*\(\d+\)$", "", name).strip()


def normalize_joiner(join: str) -> str:
    j = (join or "").strip()
    if not j:
        return ""
    if j == ",":
        return ", "
    if re.fullmatch(r"(?i)feat\.?|ft\.?|featuring", j):
        return " feat. "
    return f" {j} "


def sanitize_filename(name: str, max_len: int = 150) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name or "")
    name = re.sub(r"\s+", " ", name).strip().rstrip(". ")
    return name[:max_len].rstrip(". ") or "sin_nombre"


def fmt_duration(sec: float | None) -> str:
    if not sec:
        return "?:??"
    sec = round(sec)
    return f"{sec // 60}:{sec % 60:02d}"
