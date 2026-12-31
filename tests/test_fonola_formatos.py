"""Fonola con otros formatos (FLAC, Ogg), letras incrustadas, portadas y escritura de estrellas.

Como test_fonola.py, arma audio real con ffmpeg: sin ffmpeg se salta."""
import io
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, POPM, SYLT, USLT
from mutagen.oggvorbis import OggVorbis
from PIL import Image

from fonola_server import config, fonola
from fonola_server.web import fonola_api
from fonola_server.web.biblioteca import create_app

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="sin ffmpeg")


def _audio(path: Path, *codec: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                    *codec, str(path)], check=True)
    return path


def _jpeg(size: int = 64, color=(200, 40, 40)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (size, size), color).save(out, "JPEG")
    return out.getvalue()


def test_utilidades():
    assert [fonola.popm_to_stars(v) for v in (0, 1, 64, 128, 196, 255)] == [0, 1, 2, 3, 4, 5]
    assert fonola._num("3/12") == 3 and fonola._num("x") is None and fonola._num("") is None
    assert fonola._gain("-6.5 dB") == -6.5 and fonola._gain("nada") is None
    big = Image.new("RGB", (400, 200), (10, 20, 30))
    raw = io.BytesIO()
    big.save(raw, "PNG")
    thumb = Image.open(io.BytesIO(fonola.thumbnail(raw.getvalue(), 100)))
    assert thumb.size == (100, 50) and thumb.format == "JPEG"


def test_flac_etiquetas_letra_portada_y_estrellas(tmp_path):
    p = _audio(tmp_path / "Ana - Sol.flac", "-c:a", "flac")
    f = FLAC(p)
    f["TITLE"], f["ARTIST"], f["ALBUM"], f["DATE"] = "Sol", "Ana", "Uno", "2021-05-01"
    f["TRACKNUMBER"], f["REPLAYGAIN_TRACK_GAIN"] = "2/10", "-3.00 dB"
    f["LYRICS"] = "[00:01.00]Hola sol"
    pic = Picture()
    pic.type, pic.mime, pic.data = 3, "image/jpeg", _jpeg()
    f.add_picture(pic)
    f.save()

    m = fonola.read_meta(p)
    assert (m.title, m.artist, m.album, m.year, m.track) == ("Sol", "Ana", "Uno", "2021", 2)
    assert m.rg_track == -3.0 and m.cover and m.lyrics == 2
    assert fonola.lyrics_kind(p) == 2
    assert fonola.lyrics_of(p) == {"synced": True, "text": "[00:01.00]Hola sol"}
    assert fonola.cover_bytes(p) == pic.data
    # los metadatos de FLAC no son audio: cambiar etiquetas no cambia la huella
    start, end = fonola.audio_region(p)
    assert start > 4 and end == p.stat().st_size
    before = fonola.audio_hash(p)
    f = FLAC(p)
    f["TITLE"] = "Sol (otra etiqueta)"
    f.save()
    assert fonola.audio_hash(p) == before

    fonola.write_rating(p, 4)
    assert FLAC(p)["RATING"] == ["80"] and fonola.read_meta(p).rating == 4
    fonola.write_rating(p, 0)
    assert "RATING" not in FLAC(p)


def test_ogg_letra_sin_sincronizar_y_portada_de_carpeta(tmp_path):
    p = _audio(tmp_path / "Beto - Luna.ogg", "-c:a", "libvorbis")
    f = OggVorbis(p)
    f["TITLE"], f["LYRICS"] = "Luna", "[Coro]\nsolo texto"
    f.save()
    assert fonola.read_meta(p).lyrics == 1
    assert fonola.lyrics_kind(p) == 1
    assert fonola.lyrics_of(p)["synced"] is False
    assert fonola.cover_bytes(p) is None
    (tmp_path / "folder.jpg").write_bytes(b"jpg")
    assert fonola.cover_bytes(p) == b"jpg"
    assert fonola.read_meta(p).cover


def test_mp3_letras_incrustadas_y_etiquetas_al_final(tmp_path):
    p = _audio(tmp_path / "Ana - Sol.mp3", "-b:a", "128k")
    tags = ID3()
    tags.add(USLT(encoding=3, lang="spa", desc="", text="Hola sin tiempos"))
    tags.add(POPM(email="otro@programa", rating=10))
    tags.add(APIC(encoding=3, mime="image/jpeg", type=0, desc="atrás", data=b"atras"))
    tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="frente", data=b"frente"))
    tags.save(p)
    assert fonola.lyrics_kind(p) == 1 and fonola.read_meta(p).lyrics == 1
    assert fonola.lyrics_of(p) == {"synced": False, "text": "Hola sin tiempos"}
    assert fonola.cover_bytes(p) == b"frente"
    tags.add(SYLT(encoding=3, lang="spa", format=2, type=1, text=[("Hola", 1000)]))
    tags.save(p)
    assert fonola.lyrics_kind(p) == 2 and fonola.read_meta(p).lyrics == 2

    # estrellas: la de otro programa se queda
    fonola.write_rating(p, 5)
    emails = {x.email: x.rating for x in ID3(p).getall("POPM")}
    assert emails == {"otro@programa": 10, fonola.POPM_EMAIL: 255}

    # ID3v1 y APE al final no son audio
    region = fonola.audio_region(p)
    with open(p, "ab") as fh:
        fh.write(b"APETAGEX" + (2000).to_bytes(4, "little") + (32).to_bytes(4, "little") + bytes(16))
        fh.write(b"TAG" + bytes(125))
    start, end = fonola.audio_region(p)
    assert start == region[0] and end == p.stat().st_size - 128 - 32

    sin = _audio(tmp_path / "x.mp3", "-b:a", "128k")
    fonola.write_rating(sin, 3)
    assert fonola.popm_to_stars(ID3(sin).getall("POPM")[0].rating) == 3
    assert fonola.lyrics_kind(tmp_path / "no-existe.mp3") == 0


def test_formato_sin_estrellas(tmp_path):
    w = _audio(tmp_path / "a.wav")
    with pytest.raises(ValueError):
        fonola.write_rating(w, 3)


def test_pendientes_se_escriben_en_el_archivo(tmp_path):
    root = tmp_path / "M"
    p = _audio(root / "Ana - Sol.mp3", "-b:a", "128k")
    lib = fonola.Library(root, tmp_path / "f.db")
    lib.scan(log=lambda *_: None)
    tid = lib.db.execute("SELECT id FROM tracks").fetchone()[0]
    lib.add_events([{"eid": "e1", "track": tid, "kind": "rating", "value": 4}])
    assert lib.write_pending(log=lambda *_: None) == 1
    assert fonola.read_meta(p).rating == 4 and not lib.pending_writes()
    # sin permiso de escribir no toca nada
    lib.write_ratings = False
    lib.add_events([{"eid": "e2", "track": tid, "kind": "rating", "value": 2}])
    assert lib.write_pending() == 0


def test_portada_por_la_api(tmp_path, monkeypatch):
    root = tmp_path / "M"
    p = _audio(root / "Ana - Sol.mp3", "-b:a", "128k")
    tags = ID3()
    tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="", data=_jpeg(300)))
    tags.save(p)
    _audio(root / "Beto - Luna.mp3", "-b:a", "128k")
    cfg = config.Config()
    cfg.fonola_root = str(root)
    monkeypatch.setattr(fonola, "DB_PATH", tmp_path / "api.db")
    monkeypatch.setattr(fonola_api, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(fonola.Library, "start", fonola.Library.scan)
    with TestClient(create_app(cfg)) as c:
        rows = c.get("/api/fonola/library").json()["tracks"]
        sol = next(r[0] for r in rows if r[1].endswith("Sol.mp3"))
        luna = next(r[0] for r in rows if r[1].endswith("Luna.mp3"))
        r = c.get(f"/api/fonola/tracks/{sol}/cover", params={"size": 100})
        assert r.status_code == 200 and Image.open(io.BytesIO(r.content)).size == (100, 100)
        assert any((tmp_path / "cache").iterdir())
        again = c.get(f"/api/fonola/tracks/{sol}/cover", params={"size": 100})   # ya en caché
        assert again.content == r.content
        assert len(c.get(f"/api/fonola/tracks/{sol}/cover").content) > len(r.content)
        assert c.get(f"/api/fonola/tracks/{luna}/cover").status_code == 404
        assert c.get(f"/api/fonola/tracks/{luna}/lyrics").status_code == 404


def test_sylt_se_manda_con_tiempos(tmp_path):
    p = _audio(tmp_path / "A - Sur.mp3", "-b:a", "128k")
    tags = ID3()
    tags.add(USLT(encoding=3, lang="eng", desc="", text="Watch out\nBring it up"))
    tags.add(SYLT(encoding=3, lang="eng", format=2, type=1, text=[("Watch out", 31000), ("Bring it up", 62345)]))
    tags.save(p)
    assert fonola.lyrics_of(p) == {"synced": True, "text": "[00:31.00]Watch out\n[01:02.34]Bring it up\n"}


def test_explicita(tmp_path):
    root = tmp_path / "M"
    mp3 = _audio(root / "A - Uno.mp3", "-b:a", "128k")
    flac = _audio(root / "A - Dos.flac", "-c:a", "flac")
    m4a = _audio(root / "A - Tres.m4a", "-c:a", "aac")
    for p in (mp3, flac, m4a):
        assert not fonola.read_meta(p).explicit
        fonola.write_explicit(p, True)
        assert fonola.read_meta(p).explicit, p.suffix
    fonola.write_explicit(mp3, False)
    assert not fonola.read_meta(mp3).explicit
    with pytest.raises(ValueError):
        fonola.write_explicit(_audio(root / "x.wav"), True)

    lib = fonola.Library(root, tmp_path / "f.db")
    lib.scan(log=lambda *_: None)
    ids = {r["path"]: r["id"] for r in lib.db.execute("SELECT id, path FROM tracks")}
    kinds = {r["path"]: r["explicit"] for r in lib.db.execute("SELECT path, explicit FROM tracks")}
    assert kinds["A - Dos.flac"] == 1 and kinds["A - Uno.mp3"] == 0
    rev = lib.rev()
    lib.set_explicit(ids["A - Uno.mp3"], True)
    data = lib.tracks_since(rev)
    assert [t[0] for t in data["tracks"]] == [ids["A - Uno.mp3"]]
    assert data["tracks"][0][data["fields"].index("explicit")] == 1
    # el escaneo siguiente no lo toma como cambio externo
    rev = lib.rev()
    lib.scan(log=lambda *_: None)
    assert lib.tracks_since(rev)["tracks"] == []
    with pytest.raises(KeyError):
        lib.set_explicit("nada", True)


def test_explicita_por_la_api(tmp_path, monkeypatch):
    root = tmp_path / "M"
    _audio(root / "A - Uno.mp3", "-b:a", "128k")
    _audio(root / "A - Dos.wav")
    cfg = config.Config()
    cfg.fonola_root = str(root)
    monkeypatch.setattr(fonola, "DB_PATH", tmp_path / "api.db")
    monkeypatch.setattr(fonola.Library, "start", fonola.Library.scan)
    with TestClient(create_app(cfg)) as c:
        rows = c.get("/api/fonola/library").json()["tracks"]
        uno = next(r[0] for r in rows if r[1].endswith(".mp3"))
        assert "explicit" not in c.get("/api/fonola/library").json()["fields"], "clientes viejos: campos de antes"
        assert "explicit" in c.get("/api/fonola/library", params={"ext": 1}).json()["fields"]
        dos = next(r[0] for r in rows if r[1].endswith(".wav"))
        assert c.put(f"/api/fonola/tracks/{uno}/explicit", json={"value": True}).json()["ok"]
        assert fonola.read_meta(root / "A - Uno.mp3").explicit
        assert c.put(f"/api/fonola/tracks/{dos}/explicit", json={"value": True}).status_code == 400
        assert c.put("/api/fonola/tracks/nada/explicit", json={"value": True}).status_code == 404


def test_base_vieja_sin_columna(tmp_path):
    import sqlite3

    db = tmp_path / "v.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE tracks (id TEXT PRIMARY KEY, path TEXT UNIQUE NOT NULL, size INTEGER, mtime REAL, "
                "ahash TEXT, title TEXT, artist TEXT, album TEXT, albumartist TEXT, year TEXT, track INTEGER, "
                "disc INTEGER, genre TEXT, duration REAL, bitrate INTEGER, format TEXT, rg_track REAL, rg_album REAL, "
                "rg_track_peak REAL, rg_album_peak REAL, lyrics INTEGER DEFAULT 0, cover INTEGER DEFAULT 0, "
                "file_rating INTEGER DEFAULT 0, added REAL, rev INTEGER, deleted INTEGER DEFAULT 0)")
    con.commit()
    con.close()
    lib = fonola.Library(tmp_path / "M", db)
    assert "explicit" in {r[1] for r in lib.db.execute("PRAGMA table_info(tracks)")}


def test_quitar_la_letra(tmp_path):
    p = _audio(tmp_path / "Ana - Sol.mp3", "-b:a", "128k")
    tags = ID3()
    tags.add(USLT(encoding=3, lang="spa", desc="", text="equivocada"))
    tags.add(SYLT(encoding=3, lang="spa", format=2, type=1, text=[("equivocada", 1000)]))
    tags.add(POPM(email=fonola.POPM_EMAIL, rating=196))
    tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="frente", data=b"frente"))
    tags.save(p, v2_version=3)
    p.with_suffix(".lrc").write_text("[00:01.00]equivocada", "utf-8")
    before = fonola.audio_hash(p)
    fonola.drop_lyrics(p)
    assert fonola.lyrics_of(p) is None and fonola.lyrics_kind(p) == 0 and not p.with_suffix(".lrc").exists()
    # lo demás sigue igual
    assert ID3(p).version[1] == 3 and ID3(p).getall("POPM")[0].rating == 196
    assert fonola.cover_bytes(p) == b"frente" and fonola.audio_hash(p) == before

    f = _audio(tmp_path / "Beto - Luna.flac", "-c:a", "flac")
    x = FLAC(f)
    x["TITLE"], x["LYRICS"] = "Luna", "[00:01.00]equivocada"
    x.save()
    fonola.drop_lyrics(f)
    assert fonola.lyrics_of(f) is None and FLAC(f)["TITLE"] == ["Luna"]

    # sin letra: no toca el archivo
    m = f.stat().st_mtime_ns
    fonola.drop_lyrics(f)
    assert f.stat().st_mtime_ns == m


def test_genero_solo_a_mano(tmp_path):
    from mutagen.id3 import TCON

    mp3 = _audio(tmp_path / "Ana - Sol.mp3", "-c:a", "libmp3lame")
    t = ID3()
    t.add(TCON(encoding=3, text=["(17)"]))
    t.save(mp3, v2_version=3)
    assert fonola.read_tags(mp3)["genre"] == "Rock"
    fonola.write_tags(mp3, {"title": "Sol"})
    assert str(ID3(mp3)["TCON"].genres[0]) == "Rock"           # editar otra cosa no lo cambia
    m4a = _audio(tmp_path / "Ana - Sol.m4a", "-c:a", "aac")
    flac = _audio(tmp_path / "Ana - Sol.flac", "-c:a", "flac")
    for p in (mp3, m4a, flac):
        fonola.write_tags(p, {"genre": "Hardstyle"})
        assert fonola.read_tags(p)["genre"] == "Hardstyle"
        fonola.write_tags(p, {"genre": ""})
        assert fonola.read_tags(p)["genre"] == ""


def test_lo_deducido_del_nombre_se_senala(tmp_path):
    (tmp_path / "Pop").mkdir()
    _audio(tmp_path / "Pop" / "Ana - Sol.mp3", "-c:a", "libmp3lame", "-map_metadata", "-1")
    lib = fonola.Library(tmp_path, tmp_path / "f.db")
    lib.scan()
    tid = lib.tracks_since(0)["tracks"][0][0]
    t = lib.tags_of(tid)
    assert (t["title"], t["artists"], t["guessed"]) == ("Sol", ["Ana"], ["title", "artists"])
    lib.edit_tags(tid, {"title": "Sol", "artists": ["Ana"]})
    assert "guessed" not in lib.tags_of(tid)
