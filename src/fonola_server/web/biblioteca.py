"""El «Servidor Fonola»: la biblioteca, para escucharla desde tus equipos.

Biblioteca, letras, estrellas, listas, historial y equipos. No descarga nada, y nada de lo que importa sabe descargar
(lo cuida `tests/test_biblioteca.py`).
"""

from __future__ import annotations

from fastapi import FastAPI

from fonola_server import __version__, config, fonola
from fonola_server.web import acceso, conexion_api, fonola_api


def montar(app: FastAPI, cfg: config.Config, downloads: bool = False) -> fonola.Library | None:
    """Agrega la biblioteca a `app`. `downloads`: si además sabe descargar; Fonola esconde esos botones si no."""
    router, lib = fonola_api.create_router(cfg, downloads=downloads)
    app.include_router(router)

    @app.on_event("startup")
    async def _start_fonola() -> None:
        if lib is not None:
            lib.start()

    @app.on_event("shutdown")
    def _stop_fonola() -> None:
        if lib is not None:
            lib.stop()

    # Fonola en varios equipos: pasar la música y controlarla a distancia
    app.include_router(conexion_api.create_router()[0])
    app.state.fonola = lib
    return lib


def create_app(cfg: config.Config) -> FastAPI:
    app = FastAPI(title="Servidor Fonola", version=__version__, root_path=cfg.web_root_path)
    acceso.proteger(app, cfg.web_password, cfg.web_root_path, lambda ruta: ruta == "/health")
    montar(app, cfg)

    @app.get("/health")
    def health() -> dict:
        return {"ok": True}

    return app
