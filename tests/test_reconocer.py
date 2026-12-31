"""Reconocer una canción por su huella (sin red: AcoustID y MusicBrainz simulados)."""
import shutil
import subprocess
from pathlib import Path

import pytest

from fonola_server import reconocer

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="sin ffmpeg")


def _mp3(path: Path) -> Path:
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                    "-c:a", "libmp3lame", "-b:a", "64k", str(path)], check=True)
    return path


def test_adivinar():
    assert reconocer.adivinar("03 - Maná - Rayando el sol") == ("Maná", "Rayando el sol")
    assert reconocer.adivinar("Track 1") == ("", "Track 1")


def test_contradice():
    c = reconocer.contradice
    assert c("Toy Soldiers", ["Carbon Leaf"], "Toy Soldiers", "GUNZ FOR HIRE")
    assert not c("Cthulhu Sleeps", ["deadmau5"], "Cthulhu Sleeps", "Deadmau5")
    assert not c("Kernkraft 400", ["Afrojack", "Steve Aoki"], "Kernkraft 400", "Afrojack & Steve Aoki ft Miss Palmer")
    assert c("The Commanders", ["USAO"], "USAO", "The Commanders")
    assert not c("Yellow", ["Coldplay"], "", "")


def test_mejor_huella(monkeypatch):
    class R:
        status_code = 200

        def __init__(self, d):
            self.d = d

        def json(self):
            return self.d

    from types import SimpleNamespace

    cfg = SimpleNamespace(acoustid_key="k")
    monkeypatch.setattr(reconocer, "fingerprint", lambda p: (200, "fp"))
    rec = [{"id": "sin-datos"}, {"id": "live", "title": "Yellow (Live)", "artists": [{"name": "Otra"}]},
           {"id": "buena", "title": "Yellow", "artists": [{"name": "Coldplay"}], "releasegroups": [{"type": "Album"}]}]
    monkeypatch.setattr(reconocer.net, "request", lambda *a, **k: R({"status": "ok", "results": [{"id": "a", "score": 0.9, "recordings": rec}]}))
    seed = reconocer.Seed(title="Yellow", artists=["Coldplay"])
    assert reconocer.acoustid_best(cfg, Path("x"), seed) == (0.9, "buena", "a")
    monkeypatch.setattr(reconocer.net, "request", lambda *a, **k: R({"status": "error", "error": {"message": "llave"}}))
    with pytest.raises(RuntimeError, match="llave"):
        reconocer.acoustid_best(cfg, Path("x"), seed)
    monkeypatch.setattr(reconocer, "fingerprint", lambda p: None)
    with pytest.raises(RuntimeError, match="huella"):
        reconocer.acoustid_best(cfg, Path("x"), seed)


def test_sugerir_no_escribe_y_avisa_si_es_otra(tmp_path, monkeypatch):
    from fonola_server.models import Metadata

    f = _mp3(tmp_path / "Coldplay - Yellow.mp3")
    antes = f.read_bytes()
    md = Metadata(title="Yellow", artist="Coldplay", artists=["Coldplay"], album="Parachutes", album_artist="Coldplay",
                  year="2000", track=5, track_total=10, disc=1, disc_total=1, genre="rock")
    monkeypatch.setattr(reconocer, "acoustid_best", lambda *a: (0.97, "rec", "ac"))
    monkeypatch.setattr(reconocer, "mb_recording", lambda rid: {"id": rid})
    monkeypatch.setattr(reconocer, "mb_build", lambda rec, seed: md)
    r = reconocer.sugerir(None, f)
    assert r["found"] and not r["doubt"] and r["album"] == "Parachutes" and r["track"] == "5/10" and "genre" not in r
    md.album_weak = True                                       # solo en compilaciones: sin álbum ni pista
    r = reconocer.sugerir(None, f)
    assert (r["title"], r["album"], r["year"], r["track"]) == ("Yellow", "", "", "")
    md.title, md.artists = "Otra cosa", ["Alguien Más"]
    assert reconocer.sugerir(None, f)["doubt"]
    monkeypatch.setattr(reconocer, "acoustid_best", lambda *a: None)
    assert reconocer.sugerir(None, f) == {"found": False}
    assert f.read_bytes() == antes
