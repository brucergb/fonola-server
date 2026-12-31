"""Papelera de Fonola: listar, escuchar, restaurar con el mismo id y borrar para siempre."""
import shutil

import pytest
from test_fonola import _by_path, _mp3, lib  # noqa: F401 - `lib` es la biblioteca de prueba

from fonola_server import fonola

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="sin ffmpeg")
SOL = "Pop/Ana/2020 - Uno/Ana - Sol.mp3"
LUNA = "Rock/Beto - Luna.mp3"


def _scan(lib):  # noqa: F811
    return lib.scan(log=lambda *_: None)


def test_restaurar_conserva_todo(lib):  # noqa: F811
    tid = _by_path(lib)[SOL]["id"]
    lib.add_events([{"eid": "a", "track": tid, "kind": "rating", "value": 5, "ts": 2e9, "device": "x"}])
    before = dict(lib.row(tid))
    lib.trash(tid)
    (item,) = lib.trash_list()
    assert (item["file"], item["path"], item["title"], item["rating"]) == (SOL, SOL, "Sol", 5)
    rev = lib.rev()
    assert lib.trash_restore(SOL) == SOL
    after = dict(lib.row(tid))
    assert after["rev"] > rev and {**after, "rev": 0} == {**before, "rev": 0}
    assert _by_path(lib)[SOL]["rating"] == 5
    assert (lib.root / SOL).with_suffix(".lrc").is_file()
    assert lib.trash_list() == [] and not (lib.root / "_papelera" / "Pop").exists()
    assert not any(v for k, v in _scan(lib).items() if k != "cambiadas")


def test_lugar_ocupado(lib):  # noqa: F811
    """Bajó la buena al mismo lugar: la restaurada queda al lado y ninguna se pisa."""
    tid = _by_path(lib)[LUNA]["id"]
    old = (lib.root / LUNA).read_bytes()
    lib.trash(tid)
    _mp3(lib.root / LUNA, 900, title="Otra")
    _scan(lib)
    new = (lib.root / LUNA).read_bytes()
    assert lib.trash_restore(LUNA) == "Rock/Beto - Luna (2).mp3"
    assert (lib.root / LUNA).read_bytes() == new and (lib.root / "Rock/Beto - Luna (2).mp3").read_bytes() == old
    t = _by_path(lib)
    assert len({x["id"] for x in t.values()}) == 3
    _scan(lib)
    assert set(_by_path(lib)) == set(t)


def test_repetida_en_la_papelera_y_sin_registro(lib):  # noqa: F811
    lib.trash(_by_path(lib)[LUNA]["id"])
    _mp3(lib.root / LUNA, 900, title="Otra")
    _scan(lib)
    lib.trash(_by_path(lib)[LUNA]["id"])
    items = lib.trash_list()
    assert len(items) == 2 and {i["path"] for i in items} == {LUNA}
    # quitada antes de que hubiera registro (o a mano)
    lib.db.execute("DELETE FROM papelera")
    _scan(lib)
    assert len(lib.trash_list()) == 2
    for i in items:
        lib.trash_restore(i["file"])
    assert lib.trash_list() == [] and len(_by_path(lib)) == 3


def test_borrar_y_rutas_tramposas(lib):  # noqa: F811
    t = _by_path(lib)
    lib.trash(t[SOL]["id"])
    lib.trash(t[LUNA]["id"])
    out = lib.root.parent / "fuera.mp3"
    out.write_bytes(b"x")
    _mp3(lib.root / "viva.mp3", 500)
    bad = ["../viva.mp3", "../../fuera.mp3", str(out), "", ".", ".ignore", "Pop", "Pop/Ana/2020 - Uno/Ana - Sol.lrc", "a\0.mp3"]
    assert all(lib.trash_path(b) is None for b in bad)
    assert lib.trash_purge(bad) == 0 and out.is_file() and (lib.root / "viva.mp3").is_file()
    assert lib.trash_purge([SOL, SOL]) == 1
    assert [i["file"] for i in lib.trash_list()] == [LUNA]
    assert not (lib.root / fonola.TRASH / "Pop").exists() and (lib.root / fonola.TRASH / ".ignore").is_file()
    with pytest.raises(KeyError):
        lib.trash_restore(SOL)


def test_api(lib, monkeypatch, tmp_path):  # noqa: F811
    from fastapi.testclient import TestClient

    from fonola_server import config
    from fonola_server.web.biblioteca import create_app

    cfg = config.Config()
    cfg.fonola_root = str(lib.root)
    monkeypatch.setattr(fonola, "DB_PATH", tmp_path / "api.db")
    monkeypatch.setattr(fonola.Library, "start", fonola.Library.scan)
    with TestClient(create_app(cfg)) as c:
        data = c.get("/api/fonola/library").json()
        tid = next(r[0] for r in data["tracks"] if SOL in r)
        assert c.get("/api/fonola/trash").json() == {"items": []}
        c.delete(f"/api/fonola/tracks/{tid}")
        f = c.get("/api/fonola/trash").json()["items"][0]["file"]
        assert c.get("/api/fonola/trash/audio", params={"file": f}).content[:3] == b"ID3"
        assert c.get("/api/fonola/trash/audio", params={"file": "../" + LUNA}).status_code == 404
        assert c.get("/api/fonola/trash/cover", params={"file": f}).status_code == 404
        assert c.post("/api/fonola/trash/restore", json={"files": [f]}).json()["paths"] == [SOL]
        assert c.post("/api/fonola/trash/restore", json={"files": [f]}).status_code == 404
        c.delete(f"/api/fonola/tracks/{tid}")
        assert c.post("/api/fonola/trash/purge", json={"files": []}).status_code == 422
        assert c.post("/api/fonola/trash/purge", json={"files": [f]}).json()["purged"] == 1
        assert c.get("/api/fonola/trash").json() == {"items": []}
