import numpy as np
import pytest

from fonola_server import config, fonola, parecido

T = np.arange(int(parecido.RATE * 20)) / parecido.RATE


def _golpes(bpm, tono, brillo, seed=0):
    """Pista de prueba: un bombo a `bpm`, un tono y ruido (más o menos brillante)."""
    rng = np.random.default_rng(seed)
    fase = (T * bpm / 60) % 1
    ruido = rng.normal(size=len(T)) * brillo
    return (np.sin(2 * np.pi * 55 * T) * np.exp(-fase * 12) + 0.3 * np.sin(2 * np.pi * tono * T) + ruido).astype(np.float32)


@pytest.mark.parametrize("bpm", [90, 128, 150, 174])
def test_tempo(bpm):
    _, got = parecido.features(_golpes(bpm, 440, 0.02))
    assert min(abs(got / bpm - k) for k in (0.5, 1, 2)) < 0.03


def test_silencio_y_muy_corta():
    assert parecido.features(np.zeros(parecido.RATE * 20, dtype=np.float32)) is None
    assert parecido.features(np.ones(100, dtype=np.float32)) is None


def test_el_volumen_no_cuenta():
    x = _golpes(128, 440, 0.05)
    a, b = parecido.features(x)[0], parecido.features(x * 0.2)[0]
    assert np.allclose(a, b, atol=0.02)


@pytest.fixture
def lib(tmp_path):
    lib = fonola.Library(tmp_path / "m", tmp_path / "f.db")
    (tmp_path / "m").mkdir()
    return lib


def _pista(lib, tid, artist, title="T", genre="", cat="Electro"):
    lib.db.execute("INSERT INTO tracks (id, path, ahash, title, artist, genre, duration, rev) VALUES (?,?,?,?,?,?,60,1)",
                   (tid, f"{cat}/{artist}/{tid}.mp3", "h" + tid, title, artist, genre))


def test_parecidas(lib, monkeypatch):
    # dos familias de sonido; las de la misma deben salir primero
    audio = {}
    for i in range(8):
        audio[f"a{i}"] = _golpes(150 + i % 2, 200 + 5 * i, 0.4, i)
        audio[f"b{i}"] = _golpes(90 + i % 2, 900 + 5 * i, 0.01, i)
    for t in audio:
        _pista(lib, t, f"Artista {t}", f"Título {t}")
    _pista(lib, "mala", "Rota")
    monkeypatch.setattr(parecido, "decode", lambda p, d: audio.get(p.stem, np.zeros(0, dtype=np.float32)))
    p = parecido.Parecido(lib, log=lambda *_: None)
    assert p.similar("a0") is None
    assert p.run() == 16
    assert p.run() == 0         # nada nuevo, y la que no se pudo leer no se repite
    assert p.status() == {"analyzed": 16, "total": 17, "running": False}
    got = p.similar("a0", n=7)
    assert len(got) == 7 and "a0" not in got and all(x.startswith("a") for x in got)
    # si el audio cambia (se recortó), se analiza otra vez
    lib.db.execute("UPDATE tracks SET ahash='otro' WHERE id='a1'")
    assert [r["id"] for r in p.missing()] == ["a1"]


def test_parecidas_variadas(lib, monkeypatch):
    for i in range(9):
        _pista(lib, f"x{i}", "El Mismo", f"Título {i % 8}")
    _pista(lib, "y", "Otra Persona")
    monkeypatch.setattr(parecido, "decode", lambda p, d: _golpes(128, 440, 0.1, hash(p.stem) % 99))
    p = parecido.Parecido(lib, log=lambda *_: None)
    p.run()
    got = p.similar("x0")
    assert "x8" not in got                                  # otra copia de la misma canción
    assert sum(g.startswith("x") for g in got) == 3 and "y" in got      # no puro mismo artista


def test_rutas(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from fonola_server.web.biblioteca import create_app

    monkeypatch.setattr(fonola, "DB_PATH", tmp_path / "x.db")
    monkeypatch.setattr(fonola.Library, "start", lambda self: None)     # sin escanear: la pista es de mentira
    (tmp_path / "musica").mkdir()
    with TestClient(create_app(config.Config(fonola_root=str(tmp_path / "musica")))) as c:
        lib = c.app.state.fonola
        _pista(lib, "a", "A1", "Una")
        lib.path_of = lambda tid: tmp_path if tid == "a" else None
        assert c.get("/api/fonola/tracks/a/similar").json() == []       # sin analizar todavía
        assert c.get("/api/fonola/tracks/zz/similar").status_code == 404
        assert c.get("/api/fonola/sounds").json()["analyzed"] == 0
