"""Cortar audio sin recodificar (ffmpeg -c copy): recortar inicio/fin y quitar tramos de en medio.

El corte cae en un borde de frame (26 ms en MP3, 20 ms en Opus; en AAC 23 ms o hasta 85 ms según el
stream: lo que diga `frame_info`): sin pérdida extra. Con `exact=True` se re-codifica para cortar a la
muestra (MP3 320, AAC 256, Opus 192: una segunda compresión, casi inaudible a esos bitrates). FLAC
siempre se re-codifica a FLAC (sin pérdida, corte exacto), porque cada frame lleva su nº de muestra
original y copiarlo deja tiempos incorrectos. Después de cortar:
  - las etiquetas y la portada se copian tal cual del archivo original (mutagen);
  - la letra sincronizada (incrustada, SYNCEDLYRICS y el .lrc) se recorre para que no quede desfasada;
  - se recalcula el ReplayGain de pista (el de álbum se deja: depende de las demás pistas).
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from mutagen import File as MutagenFile
from mutagen.flac import FLAC
from mutagen.id3 import ID3, TXXX, ID3NoHeaderError
from mutagen.mp4 import MP4, MP4FreeForm

from fonola_server import replaygain, tagger
from fonola_server.lyrics import is_synced, lrc_path

Segment = tuple[float, float]

# Marcas de tiempo de LRC: [mm:ss.xx] por línea y <mm:ss.xx> por palabra (LRC mejorado)
_TS = re.compile(r"([\[<])(\d{1,3}):(\d{2}(?:[.:]\d{1,3})?)([\]>])")


# ---------------------------------------------------------------------------
# Tiempos y tramos
# ---------------------------------------------------------------------------

def parse_time(text: str) -> float:
    """'83', '1:23', '1:23.5', '1:02:03' o '83.25s' → segundos."""
    s = text.strip().lower().removesuffix("s")
    if not s:
        raise ValueError("tiempo vacío")
    try:
        parts = [float(p) for p in s.split(":")]
    except ValueError:
        raise ValueError(f"tiempo inválido: {text!r} (usa 83, 1:23 o 1:23.5)") from None
    if len(parts) > 3 or any(p < 0 for p in parts):
        raise ValueError(f"tiempo inválido: {text!r}")
    total = 0.0
    for p in parts:
        total = total * 60 + p
    return total


def parse_range(text: str) -> Segment:
    """'1:30-1:52' → (90.0, 112.0)."""
    a, sep, b = text.partition("-")
    if not sep:
        raise ValueError(f"tramo inválido: {text!r} (usa INICIO-FIN, p. ej. 1:30-1:52)")
    start, end = parse_time(a), parse_time(b)
    if end <= start:
        raise ValueError(f"tramo inválido: {text!r} (el fin debe ser mayor que el inicio)")
    return start, end


def fmt_time(sec: float) -> str:
    m, s = divmod(round(max(sec, 0.0), 3), 60)
    whole, frac = f"{int(m)}:{s:06.3f}".split(".")
    frac = frac.rstrip("0")
    return f"{whole}.{frac}" if frac else whole


def keep_segments(duration: float, start: float | None = None, end: float | None = None,
                  remove: list[Segment] | None = None) -> list[Segment]:
    """Tramos que se conservan (en el tiempo del archivo original)."""
    a = max(start or 0.0, 0.0)
    b = min(end if end is not None else duration, duration)
    if b - a < 0.5:
        raise ValueError("el resultado quedaría vacío (revisa inicio/fin)")
    keep: list[Segment] = [(a, b)]
    for ra, rb in remove or []:
        if ra < 0 or rb <= ra:
            raise ValueError(f"tramo inválido: {fmt_time(ra)}-{fmt_time(rb)} (el fin debe ser mayor que el inicio)")
    for ra, rb in sorted(remove or []):
        nxt: list[Segment] = []
        for ka, kb in keep:
            if rb <= ka or ra >= kb:
                nxt.append((ka, kb))
                continue
            if ra > ka:
                nxt.append((ka, ra))
            if rb < kb:
                nxt.append((rb, kb))
        keep = nxt
    keep = [(ka, kb) for ka, kb in keep if kb - ka >= 0.05]
    if not keep or sum(kb - ka for ka, kb in keep) < 0.5:
        raise ValueError("el resultado quedaría vacío (los tramos quitan todo)")
    return keep


def map_time(t: float, keep: list[Segment]) -> float | None:
    """Tiempo original → tiempo en el archivo cortado. Lo que cae en un tramo quitado se mueve al inicio
    del siguiente tramo conservado; lo que queda después del final devuelve None (se descarta)."""
    offset = 0.0
    for a, b in keep:
        if t < a:
            return offset
        if t < b:
            return offset + (t - a)
        offset += b - a
    return None


def shift_lrc(text: str, keep: list[Segment]) -> str:
    """Recorre las marcas de tiempo de una letra sincronizada.

    Las líneas que caen después del final se quitan. Las que caen en un tramo quitado (o antes del
    inicio) se juntan al inicio del siguiente tramo; de ese grupo solo queda la última, que es la que
    se estaría mostrando en ese momento."""
    rows: list[tuple[str, float | None, bool]] = []   # (línea, tiempo nuevo de la línea, ¿se movió?)
    for line in text.splitlines():
        if not _TS.search(line):
            rows.append((line, None, False))        # [ar:…], [ti:…], líneas sin tiempo
            continue
        dropped, first, snapped = False, None, False

        def repl(m: re.Match) -> str:
            nonlocal dropped, first, snapped
            sec = int(m.group(2)) * 60 + float(m.group(3).replace(":", "."))
            new = map_time(sec, keep)
            if new is None:
                dropped = True
                return m.group(0)
            if first is None and m.group(1) == "[":
                first, snapped = new, not any(a <= sec < b for a, b in keep)
            mm, ss = divmod(new, 60)
            return f"{m.group(1)}{int(mm):02d}:{ss:05.2f}{m.group(4)}"

        new_line = _TS.sub(repl, line)
        if not dropped:
            rows.append((new_line, first, snapped))
    out = []
    for i, (line, t, snapped) in enumerate(rows):
        if snapped and t is not None:
            nxt = next((r[1] for r in rows[i + 1:] if r[1] is not None), None)
            if nxt is not None and nxt <= t:
                continue
        out.append(line)
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


# ---------------------------------------------------------------------------
# ffmpeg
# ---------------------------------------------------------------------------

def duration_of(path: Path) -> float:
    f = MutagenFile(path)
    return float(getattr(f.info, "length", 0) or 0) if f is not None else 0.0


# Corte exacto: códec con el que se re-codifica cada formato
_EXACT_CODEC = {
    ".flac": ["-c:a", "flac", "-compression_level", "8"],
    ".mp3": ["-c:a", "libmp3lame", "-b:a", "320k"],
    ".m4a": ["-c:a", "aac", "-b:a", "256k"],
    ".mp4": ["-c:a", "aac", "-b:a", "256k"],
    ".opus": ["-c:a", "libopus", "-b:a", "192k"],
    ".ogg": ["-c:a", "libopus", "-b:a", "192k"],
}


def frame_info(path: Path) -> tuple[float, float] | None:
    """(tiempo del 1er frame, duración de un frame) en segundos: la rejilla en la que cae un corte sin
    recodificar. None si no se pudo leer."""
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-read_intervals", "%+#40",
         "-show_entries", "packet=pts_time,duration_time", "-of", "csv=p=0", str(path)],
        check=False, capture_output=True, text=True, encoding="utf-8", errors="replace")
    rows = []
    for line in proc.stdout.splitlines():
        try:
            pts, dur = (float(x) for x in line.strip().strip(",").split(",")[:2])
            rows.append((pts, dur))
        except ValueError:
            continue
    if len(rows) < 3:
        return None
    durs = sorted(d for _, d in rows)
    return rows[0][0], durs[len(durs) // 2]


def _ffmpeg_cut(src: Path, dst: Path, keep: list[Segment], exact: bool = False) -> None:
    """Copia solo el audio de los tramos `keep` a `dst`, sin etiquetas (sin recodificar, salvo `exact`/FLAC)."""
    base = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
    tags_off = ["-map_metadata", "-1", "-map_chapters", "-1", "-fflags", "+bitexact"]
    if exact or src.suffix.lower() == ".flac":
        # FLAC guarda el nº de muestra en cada frame: copiado conserva los tiempos del original (empieza
        # tarde y con huecos). Se re-codifica a FLAC, que no tiene pérdida: mismos bits, corte exacto.
        # Con `exact` los demás formatos también se re-codifican (a bitrate alto) para cortar a la muestra.
        parts = "".join(f"[0:a:0]atrim=start={a:.4f}:end={b:.4f},asetpts=PTS-STARTPTS[s{i}];"
                        for i, (a, b) in enumerate(keep))
        graph = parts + "".join(f"[s{i}]" for i in range(len(keep))) + f"concat=n={len(keep)}:v=0:a=1[out]"
        _run(base + ["-i", str(src), "-filter_complex", graph, "-map", "[out]",
                     *_EXACT_CODEC[src.suffix.lower()], *tags_off, str(dst)])
        return
    out_opts = ["-map", "0:a:0", "-c", "copy", *tags_off, "-avoid_negative_ts", "make_zero"]
    if len(keep) == 1:
        a, b = keep[0]
        cmd = base + ["-ss", f"{a:.3f}", "-to", f"{b:.3f}", "-i", str(src)] + out_opts + [str(dst)]
        _run(cmd)
        return
    # Varios tramos: el concat demuxer con inpoint/outpoint los une en una sola pasada
    with tempfile.TemporaryDirectory(prefix="fonola-cut-") as tmp:
        lst = Path(tmp) / "tramos.txt"
        name = str(src.resolve()).replace("\\", "/").replace("'", "'\\''")
        lst.write_text("ffconcat version 1.0\n" + "".join(
            f"file '{name}'\ninpoint {a:.3f}\noutpoint {b:.3f}\n" for a, b in keep), encoding="utf-8")
        cmd = base + ["-f", "concat", "-safe", "0", "-i", str(lst)] + out_opts + [str(dst)]
        _run(cmd)


def _run(cmd: list[str]) -> None:
    proc = subprocess.run(cmd, check=False, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg falló: {proc.stderr.strip()[-500:]}")


def command_preview(path: Path, keep: list[Segment], exact: bool = False) -> str:
    """El comando de ffmpeg equivalente (para --dry-run)."""
    if exact or path.suffix.lower() == ".flac":
        codec = " ".join(_EXACT_CODEC.get(path.suffix.lower(), []))
        return f'ffmpeg -i "{path.name}" -filter_complex atrim×{len(keep)},concat {codec} …'
    if len(keep) == 1:
        a, b = keep[0]
        return f'ffmpeg -ss {a:.3f} -to {b:.3f} -i "{path.name}" -map 0:a:0 -c copy …'
    return f"ffmpeg -f concat (inpoint/outpoint × {len(keep)} tramos de \"{path.name}\") -c copy …"


# ---------------------------------------------------------------------------
# Etiquetas
# ---------------------------------------------------------------------------

def _copy_tags(src: Path, dst: Path) -> None:
    """Copia todas las etiquetas (y portada) de `src` a `dst` tal cual."""
    ext = src.suffix.lower()
    if ext == ".mp3":
        try:
            tags = ID3(src)
        except ID3NoHeaderError:
            return
        tags.save(dst, v2_version=tags.version[1] if tags.version[1] in (3, 4) else 3)
    elif ext in (".m4a", ".mp4"):
        s, d = MP4(src), MP4(dst)
        if s.tags is None:
            return
        if d.tags is None:
            d.add_tags()
        d.tags.clear()
        d.tags.update(s.tags)
        d.save()
    else:
        s, d = MutagenFile(src), MutagenFile(dst)
        if s is None or d is None or s.tags is None:
            return
        if d.tags is None:
            d.add_tags()
        d.tags.clear()
        for k, v in s.tags.items():
            d.tags[k] = v
        if isinstance(s, FLAC) and isinstance(d, FLAC):
            d.clear_pictures()
            for p in s.pictures:
                d.add_picture(p)
        d.save()


def _read_alt_synced(path: Path) -> str | None:
    if path.suffix.lower() not in (".flac", ".opus", ".ogg"):
        return None
    f = MutagenFile(path)
    v = ((f.tags.get("SYNCEDLYRICS") if f is not None and f.tags else None) or [None])[0]
    return v if is_synced(v) else None


def _write_alt_synced(path: Path, text: str) -> None:
    f = MutagenFile(path)
    f["SYNCEDLYRICS"] = [text]
    f.save()


def write_replaygain(path: Path, gain: float, peak: float) -> None:
    """Escribe SOLO el ReplayGain de pista (el resto de las etiquetas quedan igual)."""
    g, p = f"{gain:+.2f} dB", f"{peak:.6f}"
    ext = path.suffix.lower()
    if ext == ".mp3":
        try:
            tags = ID3(path)
        except ID3NoHeaderError:
            tags = ID3()
        v2 = tags.version[1] if tags.version[1] in (3, 4) else 3
        for desc, val in (("REPLAYGAIN_TRACK_GAIN", g), ("REPLAYGAIN_TRACK_PEAK", p)):
            tags.delall(f"TXXX:{desc}")
            tags.add(TXXX(encoding=3, desc=desc, text=[val]))
        tags.save(path, v2_version=v2)
    elif ext in (".m4a", ".mp4"):
        f = MP4(path)
        if f.tags is None:
            f.add_tags()
        f.tags["----:com.apple.iTunes:replaygain_track_gain"] = [MP4FreeForm(g.encode())]
        f.tags["----:com.apple.iTunes:replaygain_track_peak"] = [MP4FreeForm(p.encode())]
        f.save()
    else:
        f = MutagenFile(path)
        if f.tags is None:
            f.add_tags()
        if isinstance(f.tags, ID3):
            # WAV/AIFF guardan sus etiquetas como ID3: van como TXXX (igual que en MP3)
            for desc, val in (("REPLAYGAIN_TRACK_GAIN", g), ("REPLAYGAIN_TRACK_PEAK", p)):
                f.tags.delall(f"TXXX:{desc}")
                f.tags.add(TXXX(encoding=3, desc=desc, text=[val]))
            f.save()
            return
        f["REPLAYGAIN_TRACK_GAIN"] = [g]
        f["REPLAYGAIN_TRACK_PEAK"] = [p]
        if ext == ".opus":
            # R128 en Q7.8 relativo a -23 LUFS (5 dB por debajo de ReplayGain)
            f["R128_TRACK_GAIN"] = [str(round((gain - 5) * 256))]
        f.save()


# ---------------------------------------------------------------------------
# Respaldo
# ---------------------------------------------------------------------------

def backup_path(path: Path) -> Path:
    """`Canción.mp3` → `Canción.mp3.orig` (Jellyfin no lo indexa: la extensión ya no es de audio)."""
    return path.with_name(path.name + ".orig")


def _replace(src: Path, dst: Path, attempts: int = 15, wait: float = 0.3) -> None:
    """Reemplazo con reintentos: en Windows falla (WinError 32) si un reproductor tiene abierto el archivo
    un momento (p. ej. el de la web)."""
    for i in range(attempts):
        try:
            src.replace(dst)
            return
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(wait)


def restore(path: Path) -> list[str]:
    """Regresa el audio (y el .lrc) a como estaban antes del primer corte."""
    done = []
    for p in (path, lrc_path(path)):
        b = backup_path(p)
        if b.is_file():
            _replace(b, p)
            done.append(p.name)
    if not done:
        raise FileNotFoundError(f"No hay respaldo ({backup_path(path).name})")
    return done


def restore_keep_tags(path: Path) -> list[str]:
    """Como `restore`, pero conserva las etiquetas, la portada y las estrellas de ahora (pudieron cambiar
    después del corte). La letra y el ReplayGain sí vuelven a los del original: dependen de los tiempos."""
    orig = backup_path(path)
    if not orig.is_file():
        raise FileNotFoundError(f"No hay respaldo ({orig.name})")
    # copia de trabajo con su extensión de audio (mutagen se guía por ella)
    tmp = path.with_name(f".{path.stem}.corte{path.suffix}")
    try:
        shutil.copy2(orig, tmp)
        lyr, alt, rg = tagger.read_lyrics(tmp), _read_alt_synced(tmp), replaygain.measure([str(tmp)])
        _copy_tags(path, tmp)
        if is_synced(lyr):
            tagger.write_lyrics(tmp, lyr)
        if alt:
            _write_alt_synced(tmp, alt)
        if rg:
            write_replaygain(tmp, *rg)
        _replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    orig.unlink()
    done = [path.name]
    lrc = lrc_path(path)
    if backup_path(lrc).is_file():
        _replace(backup_path(lrc), lrc)
        done.append(lrc.name)
    return done


# ---------------------------------------------------------------------------
# Corte completo
# ---------------------------------------------------------------------------

@dataclass
class Result:
    before: float
    after: float
    keep: list[Segment]
    lyrics: list[str] = field(default_factory=list)   # qué letras se recorrieron
    rg: tuple[float, float] | None = None
    backup: Path | None = None


def cut(path: Path, keep: list[Segment], backup: bool = True, sidecar: bool = True,
        replay: bool = True, exact: bool = False) -> Result:
    """Corta `path` en su lugar. Con `backup` guarda el original como `.orig` (solo la primera vez:
    los cortes siguientes conservan el original verdadero)."""
    ext = path.suffix.lower()
    if ext not in tagger.SUPPORTED:
        raise ValueError(f"Formato no soportado: {ext}")
    before = duration_of(path)
    tmp = path.with_name(f".{path.stem}.corte{path.suffix}")
    try:
        _ffmpeg_cut(path, tmp, keep, exact)
        _copy_tags(path, tmp)
        res = Result(before=before, after=duration_of(tmp), keep=keep)

        # Letra incrustada (y SYNCEDLYRICS) desfasada → recorrerla
        lyr = tagger.read_lyrics(tmp)
        if is_synced(lyr):
            tagger.write_lyrics(tmp, shift_lrc(lyr, keep))
            res.lyrics.append("incrustada")
        if alt := _read_alt_synced(tmp):
            _write_alt_synced(tmp, shift_lrc(alt, keep))
            res.lyrics.append("SYNCEDLYRICS")

        if replay and (rg := replaygain.measure([str(tmp)])):
            write_replaygain(tmp, *rg)
            res.rg = rg

        if backup:
            b = backup_path(path)
            if not b.exists():
                shutil.copy2(path, b)
            res.backup = b
        _replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise

    lrc = lrc_path(path)
    if sidecar and lrc.is_file():
        text = lrc.read_text(encoding="utf-8-sig")
        if is_synced(text):
            if backup and not backup_path(lrc).exists():
                shutil.copy2(lrc, backup_path(lrc))
            lrc.write_text(shift_lrc(text, keep), encoding="utf-8")
            res.lyrics.append(".lrc")
    return res
