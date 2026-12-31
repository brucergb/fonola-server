"""«Más como esta»: cómo suena cada canción, para encontrar las parecidas en la biblioteca.

De cada canción se escuchan 60 s (a partir del primer tercio) y se resume en un vector: timbre (MFCC), brillo, reparto
de energía entre graves, medios y agudos, dinámica y ritmo. Todo local: ffmpeg decodifica y numpy hace las cuentas
(~0.5 s por canción y núcleo). La primera vez se analiza la biblioteca completa; después, solo lo nuevo.

Parecerse = estar cerca en ese espacio, ya normalizado con toda la biblioteca, más un empujón si comparten género."""

from __future__ import annotations

import concurrent.futures as cf
import os
import subprocess
import threading
import time
from pathlib import Path

import numpy as np

RATE = 22050
WINDOW = 60.0           # segundos que se escuchan
N, HOP = 2048, 512
VERSION = 1             # al cambiar las medidas, se vuelve a analizar todo
CHECK_EVERY = 600       # s entre revisiones de «¿hay canciones nuevas?»

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sounds (id TEXT PRIMARY KEY, ahash TEXT, ver INTEGER, vec BLOB, bpm REAL);
"""


def _mel(bands: int = 40) -> np.ndarray:
    """Banco de filtros triangulares en escala mel (bandas × bins)."""
    def mel(f):
        return 2595 * np.log10(1 + f / 700)
    edges = 700 * (10 ** (np.linspace(mel(40), mel(RATE / 2), bands + 2) / 2595) - 1)
    freqs = np.fft.rfftfreq(N, 1 / RATE)
    lo, mid, hi = edges[:-2, None], edges[1:-1, None], edges[2:, None]
    return np.maximum(0, np.minimum((freqs - lo) / (mid - lo), (hi - freqs) / (hi - mid))).astype(np.float32)


_MEL = _mel()
_DCT = np.cos(np.pi / 40 * (np.arange(40) + 0.5)[None, :] * np.arange(1, 21)[:, None]).astype(np.float32)
_FREQS = np.fft.rfftfreq(N, 1 / RATE)
_HANN = np.hanning(N).astype(np.float32)


def decode(path: Path, duration: float) -> np.ndarray:
    start = max(0.0, min(duration / 3, duration - WINDOW)) if duration else 0.0
    r = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-threads", "1", "-ss", f"{start:.2f}", "-t", str(WINDOW),
                        "-i", str(path), "-map", "0:a:0", "-ac", "1", "-ar", str(RATE), "-f", "f32le", "-"],
                       capture_output=True, timeout=120, check=False)
    return np.frombuffer(r.stdout, dtype=np.float32)


def tempo(onset: np.ndarray) -> tuple[float, float]:
    """(pulsos por minuto, qué tan marcado es el pulso 0..1) por autocorrelación de los ataques."""
    x = onset - onset.mean()
    n = len(x)
    ac = np.fft.irfft(np.abs(np.fft.rfft(x, 2 * n)) ** 2)[:n]
    if ac[0] <= 0:
        return 0.0, 0.0
    ac = ac / ac[0]
    lags = np.arange(1, n)
    bpm = 60 * RATE / HOP / lags
    ok = (bpm >= 60) & (bpm <= 200)
    if not ok.any():
        return 0.0, 0.0
    # preferencia suave por tempos comunes, para no caer en la mitad ni en el doble
    weight = np.exp(-0.5 * (np.log2(bpm[ok] / 125) / 0.7) ** 2)
    k = int(np.argmax(ac[1:][ok] * weight))
    return float(bpm[ok][k]), float(max(0.0, ac[1:][ok][k]))


def features(x: np.ndarray) -> tuple[np.ndarray, float] | None:
    """Vector que resume cómo suena `x` (mono a RATE) y sus BPM. None si es muy corta o puro silencio."""
    if len(x) < RATE * 5 or float(np.abs(x).max()) < 1e-3:
        return None
    x = x / np.sqrt(np.mean(x ** 2))        # el volumen al que se masterizó no cuenta
    frames = np.lib.stride_tricks.sliding_window_view(x, N)[::HOP]
    # por partes: con varias canciones a la vez, todo junto pesaría cientos de MB
    power = np.concatenate([np.abs(np.fft.rfft(frames[i:i + 128] * _HANN, axis=1)).astype(np.float32) ** 2
                            for i in range(0, len(frames), 128)])
    logmel = np.log(power @ _MEL.T + 1e-3)
    mfcc = logmel @ _DCT.T / 20
    total = power.sum(axis=1) + 1e-9
    centroid = np.log2((power @ _FREQS) / total + 50)
    flat = np.exp(np.log(power + 1e-9).mean(axis=1)) / (total / power.shape[1])
    bands = [np.log10(power[:, (_FREQS >= a) & (_FREQS < b)].sum(axis=1).mean() / total.mean() + 1e-6)
             for a, b in ((20, 120), (120, 400), (400, 2000), (2000, 6000), (6000, 11025))]
    level = np.log10(total)
    onset = np.maximum(0, np.diff(logmel, axis=0)).mean(axis=1)
    bpm, pulse = tempo(onset)
    octave = 2 * np.pi * np.log2(bpm / 60) if bpm else 0.0
    vec = np.concatenate([
        mfcc.mean(axis=0), mfcc.std(axis=0), np.abs(np.diff(mfcc, axis=0)).mean(axis=0)[:10],
        [centroid.mean(), centroid.std(), np.log10(flat.mean() + 1e-6), level.std(), np.percentile(level, 95) - np.percentile(level, 10)],
        bands,
        # el tempo como ángulo: 87 y 174 BPM se bailan parecido
        [np.cos(octave), np.sin(octave), pulse, onset.mean(), onset.std()],
    ]).astype(np.float32)
    return (vec, bpm) if np.isfinite(vec).all() else None


# peso de cada grupo en la distancia (según sus tamaños: 20 + 20 + 10 + 5 + 5 + 5)
_WEIGHTS = np.repeat(np.array([1.0, 0.6, 0.6, 1.2, 1.6, 2.0], dtype=np.float32), [20, 20, 10, 5, 5, 5])


def first_artist(row) -> str:
    return (row["albumartist"] or row["artist"] or "").split(",")[0].strip().lower()


class Parecido:
    def __init__(self, lib, log=print) -> None:
        self.lib, self.log = lib, log
        self.running = False
        self.done = self.total = 0
        self._bad: set[tuple[str, str]] = set()     # no se pudieron leer: no insistir en cada vuelta
        self._cache: tuple[int, list, np.ndarray] | None = None
        self._stamp = 0
        self._lock = threading.Lock()
        with lib._lock:
            lib.db.executescript(_SCHEMA)
            lib.db.commit()

    def start(self) -> None:
        threading.Thread(target=self._loop, name="parecido", daemon=True).start()

    def _loop(self) -> None:
        time.sleep(60)
        while True:
            try:
                self.run()
            except Exception as e:  # noqa: BLE001 - el hilo no debe morir
                self.log(f"parecido: {e}")
            time.sleep(CHECK_EVERY)

    def missing(self) -> list:
        with self.lib._lock:
            rows = self.lib.db.execute(
                "SELECT t.id, t.path, t.duration, t.ahash FROM tracks t LEFT JOIN sounds s ON s.id=t.id "
                "WHERE t.deleted=0 AND (s.id IS NULL OR s.ahash IS NOT t.ahash OR s.ver IS NOT ?)", (VERSION,)).fetchall()
        return [r for r in rows if (r["id"], r["ahash"]) not in self._bad]

    def _one(self, r) -> tuple:
        try:
            return r, features(decode(self.lib.root / r["path"], r["duration"] or 0))
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            self.log(f"parecido: {r['path']}: {e}")
            return r, None

    def run(self) -> int:
        """Analiza lo que falte. Devuelve cuántas quedaron."""
        with self._lock:
            if self.running:
                return 0
            self.running = True
        try:
            todo = self.missing()
            self.done, self.total = 0, len(todo)
            if not todo:
                return 0
            t0 = last = time.time()
            good = 0
            # la mitad de los núcleos: el servidor sigue atendiendo lo demás sin notarse
            with cf.ThreadPoolExecutor(max_workers=max(1, min(6, (os.cpu_count() or 2) // 2))) as ex:
                for r, got in ex.map(self._one, todo):
                    self.done += 1
                    if got is None:
                        self._bad.add((r["id"], r["ahash"]))
                    else:
                        good += 1
                        with self.lib._lock:
                            self.lib.db.execute("INSERT OR REPLACE INTO sounds VALUES (?,?,?,?,?)",
                                                (r["id"], r["ahash"], VERSION, got[0].tobytes(), got[1]))
                            if self.done % 50 == 0:
                                self.lib.db.commit()
                    if time.time() - last > 15:
                        last = time.time()
                        eta = (last - t0) / self.done * (self.total - self.done)
                        self.log(f"parecido: [{100 * self.done // self.total}%] {self.done}/{self.total} (faltan ~{eta / 60:.0f} min)")
            with self.lib._lock:
                self.lib.db.commit()
            self._stamp += 1
            self.log(f"parecido: {good} canciones analizadas en {time.time() - t0:.0f} s, {self.total - good} no se pudieron")
            return good
        finally:
            self.running = False

    def status(self) -> dict:
        with self.lib._lock:
            total = self.lib.db.execute("SELECT COUNT(*) FROM tracks WHERE deleted=0").fetchone()[0]
            have = self.lib.db.execute("SELECT COUNT(*) FROM sounds s JOIN tracks t ON t.id=s.id WHERE t.deleted=0 AND s.ver=?",
                                       (VERSION,)).fetchone()[0]
        return {"analyzed": have, "total": total, "running": self.running}

    def _matrix(self) -> tuple[list, np.ndarray]:
        """(filas, vectores normalizados y con peso), en memoria hasta que cambie la biblioteca."""
        key = hash((self._stamp, self.lib.rev(), self.done if self.running else -1))
        if self._cache and self._cache[0] == key:
            return self._cache[1], self._cache[2]
        with self.lib._lock:
            rows = self.lib.db.execute(
                "SELECT t.id, t.path, t.title, t.artist, t.albumartist, t.genre, s.vec FROM sounds s JOIN tracks t ON t.id=s.id "
                "WHERE t.deleted=0 AND s.ver=?", (VERSION,)).fetchall()
        if not rows:
            return [], np.zeros((0, 0), dtype=np.float32)
        m = np.frombuffer(b"".join(r["vec"] for r in rows), dtype=np.float32).reshape(len(rows), -1)
        z = (m - m.mean(axis=0)) / (m.std(axis=0) + 1e-6)
        z = np.clip(z, -4, 4) * _WEIGHTS
        self._cache = (key, rows, z)
        return rows, z

    def similar(self, tid: str, n: int = 60, per_artist: int = 3) -> list[str] | None:
        """Las más parecidas, de más a menos (sin ella misma ni otras copias de la misma canción). None si no está
        analizada."""
        rows, z = self._matrix()
        at = next((i for i, r in enumerate(rows) if r["id"] == tid), None)
        if at is None:
            return None
        me = rows[at]
        d = np.sqrt(((z - z[at]) ** 2).sum(axis=1))
        scale = float(np.median(d)) or 1.0
        genre, cat = (me["genre"] or "").lower(), me["path"].split("/")[0]
        bonus = np.array([0.12 * bool(genre and (r["genre"] or "").lower() == genre) + 0.08 * (r["path"].split("/")[0] == cat)
                          for r in rows], dtype=np.float32)
        out, seen, count = [], {(first_artist(me), (me["title"] or "").lower())}, {}
        for i in np.argsort(d / scale - bonus):
            r = rows[i]
            who = first_artist(r)
            key = (who, (r["title"] or "").lower())
            if i == at or key in seen or count.get(who, 0) >= per_artist:
                continue
            seen.add(key)
            if who:
                count[who] = count.get(who, 0) + 1
            out.append(r["id"])
            if len(out) >= n:
                break
        return out
