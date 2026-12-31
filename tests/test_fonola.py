"""Fonola: índice, ids estables, eventos y estrellas en los archivos (con MP3 reales hechos con ffmpeg)."""
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from mutagen.id3 import APIC, ID3, POPM, TIT2, TPE1, TXXX

from fonola_server import config, fonola
from fonola_server.web.biblioteca import create_app

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="sin ffmpeg")


def _mp3(path: Path, freq: int = 440, secs: float = 1.0, title: str = "", artist: str = "", stars: int = 0):
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={secs}",
                    "-b:a", "128k", str(path)], check=True)
    tags = ID3()
    if title:
        tags.add(TIT2(encoding=3, text=title))
    if artist:
        tags.add(TPE1(encoding=3, text=artist))
    tags.add(TXXX(encoding=3, desc="REPLAYGAIN_TRACK_GAIN", text="-6.50 dB"))
    if stars:
        tags.add(POPM(email=fonola.POPM_EMAIL, rating=fonola.POPM_VALUES[stars]))
    tags.save(path)
    return path


def _later(path: Path, secs: float = 5) -> None:
    """Fecha del archivo más nueva (en Windows varias escrituras pueden caer en el mismo instante)."""
    t = time.time() + secs
    os.utime(path, (t, t))


@pytest.fixture
def lib(tmp_path: Path):
    root = tmp_path / "Musica"
    _mp3(root / "Pop" / "Ana" / "2020 - Uno" / "Ana - Sol.mp3", 440, title="Sol", artist="Ana")
    _mp3(root / "Rock" / "Beto - Luna.mp3", 660, stars=4)
    (root / "Pop" / "Ana" / "2020 - Uno" / "Ana - Sol.lrc").write_text("[00:00.50]Hola sol\n", "utf-8")
    (root / ".stversions").mkdir()
    _mp3(root / ".stversions" / "viejo.mp3", 300)
    lib = fonola.Library(root, tmp_path / "fonola.db")
    lib.scan(log=lambda *_: None)
    return lib


def _by_path(lib: fonola.Library) -> dict:
    data = lib.tracks_since(0)
    return {row[data["fields"].index("path")]: dict(zip(data["fields"], row, strict=True)) for row in data["tracks"]}


def test_escaneo(lib):
    t = _by_path(lib)
    assert set(t) == {"Pop/Ana/2020 - Uno/Ana - Sol.mp3", "Rock/Beto - Luna.mp3"}   # sin .stversions
    sol = t["Pop/Ana/2020 - Uno/Ana - Sol.mp3"]
    assert (sol["title"], sol["artist"], sol["lyrics"], sol["rg_track"]) == ("Sol", "Ana", 2, -6.5)
    assert 0.9 < sol["duration"] < 1.2
    luna = t["Rock/Beto - Luna.mp3"]
    assert (luna["title"], luna["artist"], luna["rating"]) == ("Luna", "Beto", 4)   # nombre y POPM de AIMP


def test_huella_no_cambia_con_etiquetas(tmp_path):
    p = _mp3(tmp_path / "a.mp3", title="Uno")
    h = fonola.audio_hash(p)
    tags = ID3(p)
    tags.add(APIC(encoding=3, mime="image/jpeg", type=3, data=b"\xff\xd8" + b"x" * 50000))
    tags.save(p)
    assert fonola.audio_hash(p) == h
    assert fonola.audio_hash(_mp3(tmp_path / "b.mp3", 880)) != h


def test_movida_conserva_id_y_estrellas(lib):
    luna = _by_path(lib)["Rock/Beto - Luna.mp3"]
    nuevo = lib.root / "Rock" / "Beto" / "Beto - Luna (2024).mp3"
    nuevo.parent.mkdir()
    (lib.root / "Rock" / "Beto - Luna.mp3").rename(nuevo)
    rev = lib.rev()
    stats = lib.scan(log=lambda *_: None)
    assert stats["movidas"] == 1 and stats["borradas"] == 0
    t = _by_path(lib)
    assert t["Rock/Beto/Beto - Luna (2024).mp3"]["id"] == luna["id"]
    assert t["Rock/Beto/Beto - Luna (2024).mp3"]["rating"] == 4
    assert lib.tracks_since(rev)["deleted"] == []


def test_reemplazo_en_misma_ruta_conserva_id(lib):
    sol = _by_path(lib)["Pop/Ana/2020 - Uno/Ana - Sol.mp3"]
    _mp3(lib.root / "Pop/Ana/2020 - Uno/Ana - Sol.mp3", 523, secs=2, title="Sol", artist="Ana")
    _later(lib.root / "Pop/Ana/2020 - Uno/Ana - Sol.mp3")
    lib.scan(log=lambda *_: None)
    nuevo = _by_path(lib)["Pop/Ana/2020 - Uno/Ana - Sol.mp3"]
    assert nuevo["id"] == sol["id"] and nuevo["ahash"] != sol["ahash"]


def test_uid_estable_por_base(lib, tmp_path):
    uid = lib.tracks_since(0)["uid"]
    assert fonola.Library(lib.root, lib.db_path).uid == uid                  # misma base: mismo uid
    assert fonola.Library(lib.root, tmp_path / "otra.db").uid != uid         # base nueva: otro


def test_borrada_sale_en_deleted(lib):
    sol = _by_path(lib)["Pop/Ana/2020 - Uno/Ana - Sol.mp3"]
    rev = lib.rev()
    (lib.root / "Pop/Ana/2020 - Uno/Ana - Sol.mp3").unlink()
    lib.scan(log=lambda *_: None)
    assert lib.tracks_since(rev)["deleted"] == [sol["id"]]
    assert lib.count() == 1


def test_eventos_idempotentes_y_ultimo_gana(lib):
    sol = _by_path(lib)["Pop/Ana/2020 - Uno/Ana - Sol.mp3"]["id"]
    now = time.time()
    evs = [{"eid": "e1", "track": sol, "kind": "rating", "value": 5, "ts": now - 10, "device": "pc"},
           {"eid": "e2", "track": sol, "kind": "rating", "value": 2, "ts": now - 20, "device": "tel"},  # más viejo
           {"eid": "e3", "track": sol, "kind": "play", "value": 200, "ts": now - 5, "device": "pc"},
           {"eid": "x", "track": "no-existe", "kind": "play"}, {"eid": "y", "track": sol, "kind": "raro"}]
    assert lib.add_events(evs)["accepted"] == 3
    assert lib.add_events(evs[:3])["accepted"] == 3          # reintento: no cuenta doble
    t = _by_path(lib)["Pop/Ana/2020 - Uno/Ana - Sol.mp3"]
    assert (t["rating"], t["plays"]) == (5, 1)


def test_historial_por_tandas(lib, monkeypatch):
    """Reproducciones y saltos con su fecha, desde donde se quedó el cliente, aunque la canción ya no esté."""
    sol = _by_path(lib)["Pop/Ana/2020 - Uno/Ana - Sol.mp3"]["id"]
    now = time.time()
    lib.add_events([{"eid": "e1", "track": sol, "kind": "play", "value": 95, "ts": now - 50, "device": "pc"},
                    {"eid": "e2", "track": sol, "kind": "rating", "value": 5, "ts": now - 40, "device": "pc"}])
    first = lib.history(0)
    assert [(h["ts"], h["track"], h["kind"], h["secs"], h["title"], h["artist"]) for h in first["heard"]] == [
        (now - 50, sol, "play", 95, "Sol", "Ana")]
    assert first["heard"][0]["dur"] > 0
    assert lib.history(first["next"]) == {"heard": [], "next": first["next"]}
    # llega tarde (el teléfono estaba sin conexión) y mientras tanto la canción se quitó
    monkeypatch.setattr(fonola.time, "time", lambda: now + 10)
    (lib.root / "Pop/Ana/2020 - Uno/Ana - Sol.mp3").unlink()
    lib.scan(log=lambda *_: None)
    lib.add_events([{"eid": "e3", "track": sol, "kind": "skip", "value": 4, "ts": now - 3600, "device": "tel"}])
    later = lib.history(first["next"])
    assert [(h["kind"], h["title"]) for h in later["heard"]] == [("skip", "Sol")]


def test_escribe_popm_y_no_reimporta(lib):
    sol = _by_path(lib)["Pop/Ana/2020 - Uno/Ana - Sol.mp3"]["id"]
    lib.add_events([{"eid": "e1", "track": sol, "kind": "rating", "value": 3, "ts": time.time(), "device": "pc"}])
    assert lib.write_pending(log=lambda *_: None) == 1
    pops = ID3(lib.root / "Pop/Ana/2020 - Uno/Ana - Sol.mp3").getall("POPM")
    assert [(p.email, p.rating) for p in pops] == [(fonola.POPM_EMAIL, 128)]
    assert lib.scan(log=lambda *_: None)["estrellas_importadas"] == 0
    assert lib.pending_writes() == []
    # Quitar la calificación borra el POPM
    lib.add_events([{"eid": "e2", "track": sol, "kind": "rating", "value": 0, "ts": time.time() + 1, "device": "pc"}])
    lib.write_pending(log=lambda *_: None)
    assert ID3(lib.root / "Pop/Ana/2020 - Uno/Ana - Sol.mp3").getall("POPM") == []


def test_importa_estrella_cambiada_por_aimp(lib):
    p = lib.root / "Rock/Beto - Luna.mp3"
    tags = ID3(p)
    tags.delall("POPM")
    tags.add(POPM(email=fonola.POPM_EMAIL, rating=255))
    tags.save(p)
    _later(p)
    assert lib.scan(log=lambda *_: None)["estrellas_importadas"] == 1
    assert _by_path(lib)["Rock/Beto - Luna.mp3"]["rating"] == 5


def test_reetiquetado_no_pisa_estrella_nueva(lib):
    """Calificas en el teléfono y, antes de que el servidor la escriba, fonola_server re-etiqueta el archivo
    (con la estrella vieja): gana la tuya."""
    luna = _by_path(lib)["Rock/Beto - Luna.mp3"]["id"]
    lib.add_events([{"eid": "e1", "track": luna, "kind": "rating", "value": 1, "ts": time.time(), "device": "tel"}])
    p = lib.root / "Rock/Beto - Luna.mp3"
    tags = ID3(p)
    tags.add(TIT2(encoding=3, text="Luna (nuevo título)"))
    tags.save(p)
    _later(p)
    lib.scan(log=lambda *_: None)
    assert _by_path(lib)["Rock/Beto - Luna.mp3"]["rating"] == 1
    assert len(lib.pending_writes()) == 1


def test_api(tmp_path, lib, monkeypatch):
    cfg = config.Config()
    cfg.fonola_root = str(lib.root)
    monkeypatch.setattr(fonola, "DB_PATH", tmp_path / "api.db")
    monkeypatch.setattr(fonola.Library, "start", fonola.Library.scan)
    with TestClient(create_app(cfg)) as c:
        info = c.get("/api/fonola/info").json()
        assert info["library"] and info["tracks"] == 2
        data = c.get("/api/fonola/library").json()
        tid = data["tracks"][0][0]
        r = c.get(f"/api/fonola/tracks/{tid}/audio", headers={"Range": "bytes=0-99"})
        assert r.status_code == 206 and len(r.content) == 100
        sol = next(row[0] for row in data["tracks"] if row[1].endswith("Sol.mp3"))
        assert c.get(f"/api/fonola/tracks/{sol}/lyrics").json()["synced"] is True
        assert c.get("/api/fonola/tracks/nada/audio").status_code == 404
        r = c.post("/api/fonola/events", json={"events": [{"eid": "a", "track": sol, "kind": "rating", "value": 4}]})
        assert r.json()["accepted"] == 1
        assert c.get("/api/fonola/library", params={"since": data["rev"]}).json()["tracks"][0][0] == sol
        luna = next(row[0] for row in data["tracks"] if row[1].endswith("Luna.mp3"))
        rev = c.get("/api/fonola/info").json()["rev"]
        assert c.put(f"/api/fonola/tracks/{luna}/lyrics", json={"text": "[00:01.00]Hola luna\n"}).json()["ok"]
        assert (lib.root / "Rock" / "Beto - Luna.lrc").read_text("utf-8") == "[00:01.00]Hola luna\n"
        assert c.get(f"/api/fonola/tracks/{luna}/lyrics").json()["text"].startswith("[00:01.00]")
        changed = c.get("/api/fonola/library", params={"since": rev}).json()
        assert [r[0] for r in changed["tracks"]] == [luna]
        assert changed["tracks"][0][changed["fields"].index("lyrics")] == 2
        assert c.put("/api/fonola/tracks/nada/lyrics", json={"text": "x"}).status_code == 404
        # vacía: la quita, con su traducción, y avisa a los demás equipos
        rev = c.get("/api/fonola/info").json()["rev"]
        c.put(f"/api/fonola/tracks/{luna}/translation", json={"lang": "es", "lines": {"a": "b"}, "by": "x"})
        assert c.put(f"/api/fonola/tracks/{luna}/lyrics", json={"text": " \n"}).json()["ok"]
        assert c.get(f"/api/fonola/tracks/{luna}/lyrics").status_code == 404
        assert c.get(f"/api/fonola/tracks/{luna}/translation", params={"lang": "es"}).status_code == 404
        assert not (lib.root / "Rock" / "Beto - Luna.lrc").exists()
        changed = c.get("/api/fonola/library", params={"since": rev}).json()
        assert [(r[0], r[changed["fields"].index("lyrics")]) for r in changed["tracks"]] == [(luna, 0)]
        c.put(f"/api/fonola/tracks/{luna}/lyrics", json={"text": "[00:01.00]Hola luna\n"})
        # buscar en LRCLIB: no escribe nada, solo la devuelve
        from fonola_server import lyrics as lrc
        seen = {}

        def fake(title, artist, album, duration, everything=False):
            seen.update(title=title, artist=artist, everything=everything)
            return [lrc.Found("[00:02.00]Luna llena", True, False, track="Luna", artist="Beto", reason="duración"),
                    lrc.Found("Luna de otro", False, False, track="Luna", artist="Otro", reason="otro artista (Otro)")]

        monkeypatch.setattr(lrc, "candidates", fake)
        r = c.get(f"/api/fonola/tracks/{luna}/lyrics/search").json()
        assert r["found"] and r["synced"] and not r["confident"] and r["text"].startswith("[00:02.00]")
        assert seen["artist"] == "Beto" and not seen["everything"]
        # la elegida va primero en la lista para escoger; cada una con su origen y por qué es dudosa
        assert [(x["source"], x["artist"], x["reason"]) for x in r["candidates"]] == [
            ("LRCLIB", "Beto", "duración"), ("LRCLIB", "Otro", "otro artista (Otro)")]
        assert r["candidates"][0]["text"] == r["text"]
        c.get(f"/api/fonola/tracks/{luna}/lyrics/search", params={"title": "Otra"})
        assert seen["title"] == "Otra"
        assert (lib.root / "Rock" / "Beto - Luna.lrc").read_text("utf-8") == "[00:01.00]Hola luna\n"
        from fonola_server import lololyrics
        monkeypatch.setattr(lololyrics, "search", lambda t, a: {"text": "Hola", "track": t, "artist": a})
        # dudosa y sin tiempos en LRCLIB: gana LoloLyrics, y la otra queda en la lista
        monkeypatch.setattr(lrc, "candidates", lambda *a, **k: fake(*a, **k)[1:])
        r = c.get(f"/api/fonola/tracks/{luna}/lyrics/search").json()
        assert (r["source"], r["text"]) == ("LoloLyrics", "Hola")
        assert [x["source"] for x in r["candidates"]] == ["LoloLyrics", "LRCLIB"]
        # «otras coincidencias»: pregunta todo, también a LoloLyrics aunque LRCLIB ya trajera una con tiempos
        monkeypatch.setattr(lrc, "candidates", fake)
        r = c.get(f"/api/fonola/tracks/{luna}/lyrics/search", params={"all": 1}).json()
        assert seen["everything"] and r["source"] == "LRCLIB"
        assert [x["source"] for x in r["candidates"]] == ["LRCLIB", "LRCLIB", "LoloLyrics"]
        monkeypatch.setattr(lrc, "candidates", lambda *a, **k: [])
        r = c.get(f"/api/fonola/tracks/{luna}/lyrics/search").json()
        assert (r["source"], r["text"], r["synced"]) == ("LoloLyrics", "Hola", False)
        monkeypatch.setattr(lololyrics, "search", lambda t, a: None)
        # reconocer por el audio: propone sin escribir; sin llave de AcoustID lo dice
        assert c.get("/api/fonola/tracks/nada/identify").status_code == 404
        assert c.get(f"/api/fonola/tracks/{luna}/lyrics/search").json() == {"found": False}
        assert c.get("/api/fonola/tracks/nada/lyrics/search").status_code == 404
        # portada: se pone (cualquier imagen → JPEG), cambia el tamaño del archivo y se puede quitar
        import io as _io

        from PIL import Image as _Image
        buf = _io.BytesIO()
        _Image.new("RGB", (1600, 900), (200, 30, 30)).save(buf, "PNG")
        size_i = changed["fields"].index("size")
        before = next(r for r in c.get("/api/fonola/library", params={"ext": 1}).json()["tracks"] if r[0] == luna)[size_i]
        assert c.put(f"/api/fonola/tracks/{luna}/cover", content=buf.getvalue()).json()["ok"]
        got = c.get(f"/api/fonola/tracks/{luna}/cover")
        assert got.headers["content-type"] == "image/jpeg"
        assert _Image.open(_io.BytesIO(got.content)).size == (1200, 675)
        after = next(r for r in c.get("/api/fonola/library", params={"ext": 1}).json()["tracks"] if r[0] == luna)
        assert after[size_i] != before and after[changed["fields"].index("cover")] == 1
        assert c.put(f"/api/fonola/tracks/{luna}/cover", content=b"no es imagen").status_code == 400
        assert c.put("/api/fonola/tracks/nada/cover", content=buf.getvalue()).status_code == 404
        # buscar en iTunes/Deezer: solo URLs; poner una de ellas la baja el servidor (solo de esos sitios)
        from fonola_server import cover_search as cv
        from fonola_server import net
        monkeypatch.setattr(cv, "itunes_cover_url", lambda al, ar: f"https://is1.mzstatic.com/{al}-{ar}.jpg")
        monkeypatch.setattr(cv, "deezer_cover_url", lambda al, ar: None)
        r = c.get(f"/api/fonola/tracks/{luna}/cover/search").json()
        assert [x["source"] for x in r["candidates"]] == ["iTunes"]
        assert c.put(f"/api/fonola/tracks/{luna}/cover", params={"url": "https://evil.example/x.jpg"}).status_code == 400
        monkeypatch.setattr(net, "get_bytes", lambda url, **kw: None)
        assert c.put(f"/api/fonola/tracks/{luna}/cover", params={"url": r["candidates"][0]["url"]}).status_code == 502
        assert c.get(f"/api/fonola/tracks/{luna}/cover").status_code == 200     # sigue la de antes
        monkeypatch.setattr(net, "get_bytes", lambda url, **kw: buf.getvalue())
        assert c.put(f"/api/fonola/tracks/{luna}/cover", params={"url": r["candidates"][0]["url"]}).json()["ok"]
        assert c.delete(f"/api/fonola/tracks/{luna}/cover").json()["ok"]
        assert c.get(f"/api/fonola/tracks/{luna}/cover").status_code == 404
        # marcas de inicio/final: solo en el índice y viajan con la biblioteca (las pruebas duran 1 s)
        rev = c.get("/api/fonola/info").json()["rev"]
        assert c.put(f"/api/fonola/tracks/{luna}/cues", json={"cue_in": 0.456, "cue_out": None}).json()["ok"]
        changed = c.get("/api/fonola/library", params={"since": rev, "ext": 1}).json()
        row = changed["tracks"][0]
        assert row[0] == luna and row[changed["fields"].index("cue_in")] == 0.46
        assert row[changed["fields"].index("cue_out")] is None
        assert c.put(f"/api/fonola/tracks/{luna}/cues", json={"cue_in": 5}).status_code == 400
        assert c.put("/api/fonola/tracks/nada/cues", json={}).status_code == 404
        rev = c.get("/api/fonola/info").json()["rev"]
        assert c.put(f"/api/fonola/tracks/{luna}/cues", json={}).json()["ok"]
        changed = c.get("/api/fonola/library", params={"since": rev, "ext": 1}).json()
        assert changed["tracks"][0][changed["fields"].index("cue_in")] is None
        # quitar: a la papelera con su .lrc, y los clientes reciben el borrado
        rev = c.get("/api/fonola/info").json()["rev"]
        r = c.delete(f"/api/fonola/tracks/{luna}").json()
        assert r["ok"] and r["trash"] == "_papelera/Rock/Beto - Luna.mp3"
        assert (lib.root / "_papelera" / "Rock" / "Beto - Luna.lrc").is_file()
        assert (lib.root / "_papelera" / ".ignore").is_file()
        assert not (lib.root / "Rock" / "Beto - Luna.mp3").exists()
        changed = c.get("/api/fonola/library", params={"since": rev}).json()
        assert changed["deleted"] == [luna]
        assert c.delete(f"/api/fonola/tracks/{luna}").status_code == 404
        c.post("/api/fonola/rescan")


def test_marcas_validan(lib):
    tid = lib.db.execute("SELECT id FROM tracks LIMIT 1").fetchone()[0]
    lib.db.execute("UPDATE tracks SET duration=200 WHERE id=?", (tid,))
    lib.set_cues(tid, 12.345, 190)
    assert (lib.row(tid)["cue_in"], lib.row(tid)["cue_out"]) == (12.35, 190)
    for bad in [(-1, None), (None, 0), (None, 260), (100, 103)]:
        with pytest.raises(ValueError):
            lib.set_cues(tid, *bad)
    lib.set_cues(tid, 0, None)
    assert lib.row(tid)["cue_in"] is None
    with pytest.raises(KeyError):
        lib.set_cues("nada", 1, None)


def test_api_sin_biblioteca():
    with TestClient(create_app(config.Config())) as c:
        assert c.get("/api/fonola/info").json()["library"] is False
        assert c.get("/api/fonola/library").status_code == 503


def test_tipo_de_letra(tmp_path):
    assert fonola.synced_text("[00:01.50]Hola") and fonola.synced_text("[ar:x]\n[01:02]Hola")
    assert not fonola.synced_text("[Coro]\nHola") and not fonola.synced_text("Hola")
    root = tmp_path / "M"
    _mp3(root / "A - Uno.mp3", 440)
    _mp3(root / "A - Dos.mp3", 550)
    (root / "A - Uno.lrc").write_text("[Coro]\nsolo texto\n", "utf-8")
    (root / "A - Dos.lrc").write_text("[00:01.00]con tiempo\n", "utf-8")
    lib = fonola.Library(root, tmp_path / "f.db")
    lib.scan(log=lambda *_: None)
    kinds = {r["path"]: r["lyrics"] for r in lib.db.execute("SELECT path, lyrics FROM tracks")}
    assert kinds == {"A - Uno.mp3": 1, "A - Dos.mp3": 2}
    # una base vieja (todo en 1) se corrige una vez y avisa a los clientes
    lib.db.execute("UPDATE tracks SET lyrics=1")
    lib.db.execute("DELETE FROM meta WHERE key='lyrics_kind'")
    rev = lib.rev()
    lib.scan(log=lambda *_: None)
    assert [t[0] for t in lib.tracks_since(rev)["tracks"]] == [lib.db.execute(
        "SELECT id FROM tracks WHERE path='A - Dos.mp3'").fetchone()[0]]


def test_traducciones(tmp_path, lib, monkeypatch):
    cfg = config.Config()
    cfg.fonola_root = str(lib.root)
    monkeypatch.setattr(fonola, "DB_PATH", tmp_path / "api.db")
    monkeypatch.setattr(fonola.Library, "start", fonola.Library.scan)
    with TestClient(create_app(cfg)) as c:
        _traducciones(c)


def _traducciones(c):
    tid = next(r[0] for r in c.get("/api/fonola/library").json()["tracks"] if r[1].endswith("Sol.mp3"))
    url = f"/api/fonola/tracks/{tid}/translation"
    assert c.get(url, params={"lang": "es"}).status_code == 404
    assert c.get(url, params={"lang": "español"}).status_code == 422
    # el teléfono la pide; pedirla dos veces es una sola
    assert c.post(url + "/request", params={"lang": "es"}).status_code == 200
    assert c.post(url + "/request", params={"lang": "es"}).status_code == 200
    pend = lambda: c.get("/api/fonola/translations/pending").json()["items"]
    assert pend() == [{"id": tid, "lang": "es"}]
    # la PC la guarda y deja de estar pendiente
    body = {"lang": "es", "by": "gemma3:4b", "lines": {"Hello": "Hola", "¿Ñu?": "sí"}}
    assert c.put(url, json=body).status_code == 200
    assert pend() == [] and c.get(url, params={"lang": "es"}).json() == body
    # volver a pedirla no borra la que había
    c.post(url + "/request", params={"lang": "es"})
    assert c.get(url, params={"lang": "es"}).json() == body
    assert c.get(url, params={"lang": "en"}).status_code == 404
    assert c.put("/api/fonola/tracks/nada/translation", json=body).status_code == 404
    assert c.post("/api/fonola/tracks/nada/translation/request", params={"lang": "es"}).status_code == 404
    assert c.put(url, json={**body, "lines": {"a": "b" * 200_001}}).status_code == 413


def test_letra_con_ia(tmp_path, lib, monkeypatch):
    cfg = config.Config()
    cfg.fonola_root = str(lib.root)
    monkeypatch.setattr(fonola, "DB_PATH", tmp_path / "api.db")
    monkeypatch.setattr(fonola.Library, "start", fonola.Library.scan)
    with TestClient(create_app(cfg)) as c:
        tid = next(r[0] for r in c.get("/api/fonola/library").json()["tracks"] if r[1].endswith("Sol.mp3"))
        c.put(f"/api/fonola/tracks/{tid}/lyrics", json={"text": "hola\nadiós", "synced": False})
        url = f"/api/fonola/tracks/{tid}/lyrics/ai"
        pend = lambda: c.get("/api/fonola/lyrics/ai/pending").json()["items"]
        assert c.get(url).status_code == 404 and c.post("/api/fonola/tracks/nada/lyrics/ai").status_code == 404
        assert c.post(url).json() == {"estado": "pendiente", "pct": 0, "msg": "", "maker": False}
        assert pend() == [tid]
        # la PC avisa cómo va; pedirla otra vez no la reinicia
        assert c.put(url, json={"estado": "haciendo", "pct": 40, "msg": "voz"}).status_code == 200
        assert c.post(url).json() == {"estado": "haciendo", "pct": 40, "msg": "voz", "maker": True}
        assert pend() == [] and c.put(url, json={"estado": "otra"}).status_code == 422
        # se cerró a la mitad: se vuelve a ofrecer
        monkeypatch.setattr(fonola, "LETRA_IA_ATORADA", -1)
        assert pend() == [tid]
        # cancelada: la PC se entera en el siguiente aviso
        assert c.delete(url).status_code == 200 and c.put(url, json={"estado": "haciendo"}).status_code == 404
        # la que ya está sincronizada no se toca
        c.put(f"/api/fonola/tracks/{tid}/lyrics", json={"text": "[00:01.00]hola\n", "synced": True})
        assert c.post(url).status_code == 409


def test_editar_etiquetas_y_mover(lib):
    root = lib.root
    sol = _by_path(lib)["Pop/Ana/2020 - Uno/Ana - Sol.mp3"]
    tags = ID3(root / "Pop/Ana/2020 - Uno/Ana - Sol.mp3")
    tags.add(POPM(email=fonola.POPM_EMAIL, rating=fonola.POPM_VALUES[5]))
    tags.save()
    (root / "Pop/Ana/2020 - Uno/Folder.jpg").write_bytes(b"portada")
    (root / "Pop/Ana/2020 - Uno/AlbumArtSmall.jpg").write_bytes(b"chica")
    assert lib.tags_of(sol["id"])["artists"] == ["Ana"]
    out = lib.edit_tags(sol["id"], {"title": "Sol nuevo", "artists": ["Ana", "Beto"], "album": "Dos"},
                        "Pop/Ana/2021 - Dos/Ana & Beto - Sol nuevo.mp3")
    assert out["path"] == "Pop/Ana/2021 - Dos/Ana & Beto - Sol nuevo.mp3"
    new = root / out["path"]
    assert new.is_file() and new.with_suffix(".lrc").is_file()
    assert not (root / "Pop/Ana/2020 - Uno").exists()          # la carpeta vacía se borra
    assert (new.parent / "Folder.jpg").read_bytes() == b"portada"    # la portada de carpeta se muda
    assert (new.parent / "AlbumArtSmall.jpg").is_file()
    t = ID3(new)
    assert str(t["TIT2"]) == "Sol nuevo" and str(t["TPE1"]) == "Ana, Beto" and str(t["TALB"]) == "Dos"
    assert [f.text[0] for f in t.getall("TXXX") if f.desc == "ARTISTS"] == ["Ana/Beto"]
    assert t.getall("POPM") and [f for f in t.getall("TXXX") if f.desc == "REPLAYGAIN_TRACK_GAIN"]  # intactos
    row = _by_path(lib)[out["path"]]
    assert row["id"] == sol["id"] and row["title"] == "Sol nuevo" and row["album"] == "Dos"
    assert lib.tags_of(sol["id"])["artists"] == ["Ana", "Beto"]
    lib.scan(log=lambda *_: None)                                # el escaneo no la duplica ni la cambia de id
    assert {r["id"] for r in _by_path(lib).values()} == {sol["id"], _by_path(lib)["Rock/Beto - Luna.mp3"]["id"]}


def test_editar_rechaza_rutas_malas(lib):
    sol = _by_path(lib)["Pop/Ana/2020 - Uno/Ana - Sol.mp3"]["id"]
    for bad in ("../fuera.mp3", "Pop/x.flac", "_papelera/x.mp3", "C:/x.mp3", "Pop/a?.mp3"):
        with pytest.raises(ValueError):
            lib.edit_tags(sol, {}, bad)
    with pytest.raises(FileExistsError):
        lib.edit_tags(sol, {}, "Rock/Beto - Luna.mp3")
    assert (lib.root / "Pop/Ana/2020 - Uno/Ana - Sol.mp3").is_file()


def test_api_etiquetas(tmp_path, lib, monkeypatch):
    cfg = config.Config()
    cfg.fonola_root = str(lib.root)
    monkeypatch.setattr(fonola, "DB_PATH", tmp_path / "api.db")
    monkeypatch.setattr(fonola.Library, "start", fonola.Library.scan)
    with TestClient(create_app(cfg)) as c:
        data = c.get("/api/fonola/library").json()
        luna = next(row[0] for row in data["tracks"] if row[1].endswith("Luna.mp3"))
        got = c.get(f"/api/fonola/tracks/{luna}/tags").json()
        assert (got["title"], got["artists"], got["path"]) == ("Luna", ["Beto"], "Rock/Beto - Luna.mp3")
        r = c.put(f"/api/fonola/tracks/{luna}/tags", json={"year": "1999", "path": "Rock/Beto/1999 - Luna/Beto - Luna.mp3"})
        assert r.json()["ok"] and r.json()["path"] == "Rock/Beto/1999 - Luna/Beto - Luna.mp3"
        assert c.get(f"/api/fonola/tracks/{luna}/tags").json()["year"] == "1999"
        assert c.get(f"/api/fonola/tracks/{luna}/audio").status_code == 200
        assert c.put(f"/api/fonola/tracks/{luna}/tags", json={"path": "../x.mp3"}).status_code == 400
        assert c.put("/api/fonola/tracks/nada/tags", json={"title": "x"}).status_code == 404
        sol = next(row[0] for row in data["tracks"] if row[1].endswith("Sol.mp3"))
        assert c.put(f"/api/fonola/tracks/{sol}/tags", json={"path": "Rock/Beto/1999 - Luna/Beto - Luna.mp3"}).status_code == 409


def test_listas_gana_la_mas_nueva(lib):
    a = {"id": "p1", "name": "Viaje", "tracks": ["x", "y"], "updated": 100.0}
    out = lib.sync_playlists([a])
    assert out == [{"id": "p1", "name": "Viaje", "tracks": ["x", "y"], "updated": 100.0, "deleted": False}]
    # una versión más vieja (de otro equipo) no pisa la nueva
    out = lib.sync_playlists([{**a, "name": "Vieja", "updated": 50.0}])
    assert out[0]["name"] == "Viaje"
    # borrarla viaja como lápida
    out = lib.sync_playlists([{**a, "deleted": True, "updated": 200.0}])
    assert out[0]["deleted"] and out[0]["tracks"] == []


def test_listas_api(tmp_path, lib, monkeypatch):
    cfg = config.Config()
    cfg.fonola_root = str(lib.root)
    monkeypatch.setattr(fonola, "DB_PATH", tmp_path / "api.db")
    monkeypatch.setattr(fonola.Library, "start", fonola.Library.scan)
    with TestClient(create_app(cfg)) as c:
        r = c.post("/api/fonola/playlists", json={"items": [{"id": "p", "name": "L", "tracks": ["t"], "updated": 1}]})
        assert r.status_code == 200
        assert r.json()["items"] == [{"id": "p", "name": "L", "tracks": ["t"], "updated": 1.0, "deleted": False}]
        # otro equipo sin cambios recibe la lista
        assert c.post("/api/fonola/playlists", json={"items": []}).json()["items"][0]["id"] == "p"


def test_replaygain_lote(tmp_path, monkeypatch):
    root = tmp_path / "Musica"
    p = _mp3(root / "Pop" / "Ana - Sin.mp3", 500, title="Sin", artist="Ana", stars=3)
    tags = ID3(p)
    tags.delall("TXXX:REPLAYGAIN_TRACK_GAIN")
    tags.save(p)
    _mp3(root / "Pop" / "Ana - Con.mp3", 700, title="Con", artist="Ana")
    cfg = config.Config()
    cfg.fonola_root = str(root)
    monkeypatch.setattr(fonola, "DB_PATH", tmp_path / "api.db")
    monkeypatch.setattr(fonola.Library, "start", fonola.Library.scan)
    with TestClient(create_app(cfg)) as c:
        assert c.get("/api/fonola/replaygain").json()["missing"] == 1
        assert c.post("/api/fonola/replaygain?limit=5").json()["started"] == 1
        for _ in range(100):
            st = c.get("/api/fonola/replaygain").json()
            if not st["running"]:
                break
            time.sleep(0.1)
        assert (st["done"], st["failed"], st["missing"]) == (1, 0, 0)
    tags = ID3(p)
    assert tags.getall("TXXX:REPLAYGAIN_TRACK_GAIN")[0].text[0].endswith(" dB")
    assert tags.getall("TIT2")[0].text[0] == "Sin" and tags.getall("POPM")   # lo demás queda igual


def test_replaygain_en_wav(tmp_path):
    """WAV con etiquetas ID3: el ReplayGain va como TXXX (antes fallaba con «not a Frame instance»)."""
    import wave

    from mutagen.wave import WAVE

    from fonola_server.cut import write_replaygain

    p = tmp_path / "x.wav"
    with wave.open(str(p), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\0\0" * 800)
    write_replaygain(p, -7.3, 0.5)
    tags = WAVE(p).tags
    assert str(tags["TXXX:REPLAYGAIN_TRACK_GAIN"]) == "-7.30 dB"
    assert str(tags["TXXX:REPLAYGAIN_TRACK_PEAK"]) == "0.500000"


def test_recortar_y_deshacer(tmp_path, monkeypatch):
    """Corta en su lugar (con un tramo de en medio), ajusta letra, marcas e índice; deshacer conserva las etiquetas."""
    root = tmp_path / "Musica"
    p = _mp3(root / "Pop" / "Eva - Mar.mp3", 440, secs=12, title="Mar", artist="Eva", stars=3)
    p.with_suffix(".lrc").write_text("[00:01.00]uno\n[00:05.00]dos\n[00:09.00]tres\n", "utf-8")
    cfg = config.Config()
    cfg.fonola_root = str(root)
    monkeypatch.setattr(fonola, "DB_PATH", tmp_path / "api.db")
    monkeypatch.setattr(fonola.Library, "start", fonola.Library.scan)
    with TestClient(create_app(cfg)) as c:
        def fila():
            d = c.get("/api/fonola/library", params={"ext": 1}).json()
            return dict(zip(d["fields"], d["tracks"][0], strict=True))

        antes = fila()
        url = f"/api/fonola/tracks/{antes['id']}/cut"
        assert c.get(url).json()["cut"] is False
        assert c.delete(url).status_code == 409
        assert c.post(url, json={}).status_code == 400                       # nada que cortar
        assert c.post(url, json={"start": 11.9}).status_code == 400           # quedaría vacío
        assert c.post("/api/fonola/tracks/nada/cut", json={"start": 1}).status_code == 404
        assert not (root / "Pop" / "Eva - Mar.mp3.orig").exists()
        c.put(f"/api/fonola/tracks/{antes['id']}/cues", json={"cue_in": 3, "cue_out": 10})
        # quitar 0–2 y 6–8: quedan 2–6 y 8–12 = 8 s
        r = c.post(url, json={"start": 2, "remove": [[6, 8]], "exact": True}).json()
        assert r["ok"] and r["cut"] and abs(r["duration"] - 8) < 0.15
        f = fila()
        assert f["id"] == antes["id"] and f["rev"] > antes["rev"] if "rev" in f else True
        assert abs(f["duration"] - 8) < 0.15 and f["size"] != antes["size"]
        assert abs(f["cue_in"] - 1) < 0.01 and abs(f["cue_out"] - 6) < 0.01
        assert (f["title"], f["artist"], f["rating"]) == ("Mar", "Eva", 3)
        letra = p.with_suffix(".lrc").read_text("utf-8")
        assert "[00:03.00]dos" in letra and "[00:05.00]tres" in letra
        assert c.get("/api/fonola/info").json()["tracks"] == 1                # el .orig no se indexa
        # cambiar el título y mover después de cortar: el original acompaña
        r = c.put(f"/api/fonola/tracks/{antes['id']}/tags", json={"title": "Mar 2", "path": "Rock/Eva - Mar 2.mp3"})
        assert r.json()["ok"]
        nuevo = root / "Rock" / "Eva - Mar 2.mp3"
        assert (root / "Rock" / "Eva - Mar 2.mp3.orig").is_file() and (root / "Rock" / "Eva - Mar 2.lrc.orig").is_file()
        assert not (root / "Pop").exists()
        r = c.delete(url).json()
        assert r["ok"] and not r["cut"] and abs(r["duration"] - 12) < 0.15
        f = fila()
        assert f["title"] == "Mar 2" and f["rating"] == 3 and f["cue_in"] is None
        assert "[00:09.00]tres" in nuevo.with_suffix(".lrc").read_text("utf-8")
        assert not list(root.rglob("*.orig")) and not list(root.rglob(".*corte*"))
