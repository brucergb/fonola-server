"""La configuración, toda en variables de entorno `FONOLA_…` (ver el README)."""

from __future__ import annotations

import os
from dataclasses import dataclass, fields
from pathlib import Path

# Aquí viven el índice, las estrellas, las listas y el historial (en Docker, /data)
DATA = Path(os.environ.get("FONOLA_DATA", "data")).resolve()


@dataclass
class Config:
    fonola_root: str = ""               # la carpeta de música
    fonola_write_ratings: bool = True   # escribir las estrellas en los archivos (POPM/RATING)
    fonola_similar: bool = True         # analizar cómo suena cada canción para «Más como esta»
    web_host: str = "0.0.0.0"           # todas las redes: lo que protege es la contraseña
    web_port: int = 8765
    web_root_path: str = ""             # detrás de un proxy en una ruta, p. ej. "/fonola"
    web_password: str = ""
    acoustid_key: str = ""              # para «Buscar datos correctos» (gratis en acoustid.org)
    ollama_url: str = ""                # Ollama para traducir letras (vacío = no se traducen aquí)
    ollama_model: str = "gemma3:4b"
    jellyfin_url: str = ""              # si además usas Jellyfin: avisarle cuando cambia una canción
    jellyfin_api_key: str = ""

    @property
    def music_root(self) -> str:
        return self.fonola_root


ENV = {
    "FONOLA_MUSIC": "fonola_root",
    "FONOLA_WRITE_RATINGS": "fonola_write_ratings",
    "FONOLA_SIMILAR": "fonola_similar",
    "FONOLA_HOST": "web_host",
    "FONOLA_PORT": "web_port",
    "FONOLA_ROOT_PATH": "web_root_path",
    "FONOLA_PASSWORD": "web_password",
    "FONOLA_ACOUSTID_KEY": "acoustid_key",
    "FONOLA_OLLAMA_URL": "ollama_url",
    "FONOLA_OLLAMA_MODEL": "ollama_model",
    "FONOLA_JELLYFIN_URL": "jellyfin_url",
    "FONOLA_JELLYFIN_API_KEY": "jellyfin_api_key",
}

_SI_NO = {"1": True, "true": True, "si": True, "sí": True, "yes": True, "on": True,
          "0": False, "false": False, "no": False, "off": False}


def _leer(nombre: str, texto: str, tipo: str):
    try:
        if tipo == "bool":
            return _SI_NO[texto.lower()]
        return int(texto) if tipo == "int" else texto
    except (KeyError, ValueError):
        raise SystemExit(f"{nombre}: no entiendo «{texto}» (va {'1 o 0' if tipo == 'bool' else 'un número'})") from None


def load(env=os.environ) -> Config:
    """Una variable vacía cuenta como no puesta: así llegan las que Docker Compose deja en blanco."""
    tipos = {f.name: f.type for f in fields(Config)}
    puestas = {campo: _leer(nombre, env[nombre].strip(), tipos[campo])
               for nombre, campo in ENV.items() if env.get(nombre, "").strip()}
    return Config(**puestas)
