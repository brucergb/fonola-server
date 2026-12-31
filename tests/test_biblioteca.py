"""«Servidor Fonola»: la biblioteca sola, sin nada de descargas."""

import base64

from fastapi.testclient import TestClient

from fonola_server import config, fonola

CLAVE = "clave de prueba"


def abrir(tmp_path, monkeypatch, **kw):
    from fonola_server.web import biblioteca

    monkeypatch.setattr(config, "DATA", tmp_path)
    monkeypatch.setattr(fonola, "DB_PATH", tmp_path / "fonola.db")
    (tmp_path / "musica").mkdir()
    return TestClient(biblioteca.create_app(config.Config(fonola_root=str(tmp_path / "musica"), fonola_similar=False, **kw)))


def test_da_la_biblioteca_y_los_equipos(tmp_path, monkeypatch):
    with abrir(tmp_path, monkeypatch) as c:
        info = c.get("/api/fonola/info").json()
        assert info["library"] is True
        assert info["downloads"] is False         # Fonola esconde «Descargar» y «Para descubrir»
        assert c.get("/api/fonola/library").status_code == 200
        assert c.delete("/api/fonola/connect/pc").status_code < 300


def test_pide_la_contrasena(tmp_path, monkeypatch):
    c = abrir(tmp_path, monkeypatch, web_password=CLAVE)
    assert c.get("/api/fonola/info").status_code == 401
    clave = base64.b64encode(f"fonola:{CLAVE}".encode()).decode()
    assert c.get("/api/fonola/info", headers={"Authorization": f"Basic {clave}"}).status_code == 200


def test_la_salud_no_pide_contrasena_ni_cuenta_nada(tmp_path, monkeypatch):
    """La consulta Docker para saber si está vivo; no debe decir qué hay adentro."""
    c = abrir(tmp_path, monkeypatch, web_password=CLAVE)
    r = c.get("/health")
    assert (r.status_code, r.json()) == (200, {"ok": True})
