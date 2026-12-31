"""`python -m fonola_server`: arranca el servidor con lo que digan las variables `FONOLA_…`."""

from __future__ import annotations

from pathlib import Path

import uvicorn

from fonola_server import __version__, config, net
from fonola_server.web.biblioteca import create_app


def main() -> None:
    cfg = config.load()
    if not cfg.music_root or not Path(cfg.music_root).is_dir():
        raise SystemExit(f"No encuentro la carpeta de música «{cfg.music_root}». Ponla en FONOLA_MUSIC (en Docker, móntala en /music)")
    config.DATA.mkdir(parents=True, exist_ok=True)
    # MusicBrainz y LRCLIB piden que cada programa diga quién es
    net.set_contact("https://github.com/brucergb/fonola-server")
    app = create_app(cfg)
    print(f"Servidor Fonola {__version__} en http://{cfg.web_host}:{cfg.web_port}  ·  música: {cfg.music_root}", flush=True)
    if not cfg.web_password:
        print("Aviso: sin FONOLA_PASSWORD, cualquiera que llegue a este puerto puede oír, editar y borrar tu música", flush=True)
    # Los equipos dejan peticiones largas abiertas: al apagar no se les espera más de 3 s
    uvicorn.run(app, host=cfg.web_host, port=cfg.web_port, log_level="warning", timeout_graceful_shutdown=3)


main()
