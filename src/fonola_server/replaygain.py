"""ReplayGain 2.0 (referencia -18 LUFS) medido con el filtro ebur128 de ffmpeg."""

from __future__ import annotations

import re
import subprocess

REFERENCE_LUFS = -18.0

_I = re.compile(r"I:\s+(-?\d+(?:\.\d+)?)\s+LUFS")
_PEAK = re.compile(r"Peak:\s+(-?\d+(?:\.\d+)?|-inf)\s+dBFS")


def measure(paths: list[str]) -> tuple[float, float] | None:
    """Devuelve (ganancia dB, pico lineal) de uno o varios archivos tratados como un todo."""
    if not paths:
        return None
    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-vn"]
    for p in paths:
        cmd += ["-i", p]
    ebur = "ebur128=peak=true:framelog=quiet"
    if len(paths) == 1:
        cmd += ["-af", ebur]
    else:
        norm = "".join(
            f"[{i}:a]aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo[a{i}];"
            for i in range(len(paths))
        )
        inputs = "".join(f"[a{i}]" for i in range(len(paths)))
        cmd += ["-filter_complex", f"{norm}{inputs}concat=n={len(paths)}:v=0:a=1,{ebur}"]
    cmd += ["-f", "null", "-"]
    proc = subprocess.run(cmd, check=False, capture_output=True, text=True, encoding="utf-8", errors="replace")
    i_vals = _I.findall(proc.stderr)
    peaks = _PEAK.findall(proc.stderr)
    if proc.returncode != 0 or not i_vals:
        return None
    loudness = float(i_vals[-1])
    peak_db = peaks[-1] if peaks else "0"
    peak = 0.0 if peak_db == "-inf" else 10 ** (float(peak_db) / 20)
    return round(REFERENCE_LUFS - loudness, 2), round(peak, 6)
