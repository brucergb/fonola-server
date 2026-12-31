# Servidor Fonola

Tu biblioteca de música en tu propio servidor, para escucharla con [Fonola](https://brucers.dev/fonola/) en la
computadora y el teléfono. Las estrellas, las listas y el historial son los mismos en todos tus equipos.

*Self-hosted music library server for the Fonola player. Docs are in Spanish; see the Docker commands below.*

**Qué hace**

- Lee tu carpeta de música (MP3, M4A, FLAC, Ogg, Opus, WAV, AAC, WMA) y nota solo lo que agregas o cambias.
- Manda el audio, las portadas y las letras (las del archivo, las `.lrc` y las de [LRCLIB](https://lrclib.net)).
- Guarda estrellas, listas, reproducciones y las estadísticas de «Tu música».
- Desde Fonola puedes corregir etiquetas y portadas, recortar canciones y mandarlas a la papelera.
- «Más como esta»: compara cómo suenan tus canciones, en tu servidor y sin mandar nada a nadie.
- Pasa la música de un equipo a otro y contrólala a distancia.

**Qué no hace:** no descarga música. Trabaja con la que ya tienes.

## Instalar con Docker

Necesitas Docker con Compose. La imagen sirve en PC (amd64) y en ARM de 64 bits (Raspberry Pi 4 y 5, muchos NAS).

```bash
mkdir fonola-server && cd fonola-server
curl -O https://raw.githubusercontent.com/brucergb/fonola-server/main/compose.yaml
curl -o .env https://raw.githubusercontent.com/brucergb/fonola-server/main/.env.example
# abre .env y pon tu carpeta (MUSIC) y una contraseña (FONOLA_PASSWORD)
docker compose up -d
```

En Fonola: **Ajustes → Música y servidor**, elige **Mi servidor** (en la computadora, **Servidor ytm**), escribe
`http://LA-IP-DE-TU-SERVIDOR:8765` y la contraseña, y guarda. Necesitas Fonola 0.2.59 o más nueva. La primera vez tarda según el tamaño de tu biblioteca, porque lee las etiquetas de cada archivo.

Para revisar que está vivo: `http://LA-IP-DE-TU-SERVIDOR:8765/health` responde `{"ok":true}`.

**Actualizar:** `docker compose pull && docker compose up -d`. Tus datos se quedan.

## Antes de usarlo, tres cosas

1. **Respalda tu música.** Las estrellas, etiquetas, portadas y recortes que haces en Fonola se escriben en tus archivos. Lo que
   borras va a la carpeta `_papelera` dentro de tu música, y al recortar se guarda el original junto a la canción (`.orig`).
2. **No lo abras a internet tal cual.** Sin HTTPS la contraseña viaja sin cifrar. En casa está bien; para usarlo fuera, entra
   por una red privada como Tailscale o WireGuard, o ponlo detrás de un proxy con HTTPS.
3. **Permisos en Linux.** `PUID` y `PGID` deben ser los del dueño de la carpeta (`id -u`, `id -g`). Si no coinciden, podrás oír la
   música pero no guardar cambios en ella.

## Opciones

Van en `.env`; en blanco quedan apagadas o con su valor normal.

| Variable | Para qué |
|---|---|
| `MUSIC` | La carpeta de tu música. Obligatoria |
| `FONOLA_PASSWORD` | La contraseña, de 12 caracteres o más. Obligatoria en Docker |
| `PUID`, `PGID` | Con qué usuario se escriben los archivos (1000) |
| `PORT` | El puerto (8765) |
| `FONOLA_ACOUSTID_KEY` | Llave gratis de [AcoustID](https://acoustid.org/new-application) para «Buscar datos correctos» |
| `FONOLA_SIMILAR` | `0` para no analizar las canciones. El primer análisis usa el procesador un buen rato |
| `FONOLA_WRITE_RATINGS` | `0` para no escribir las estrellas en los archivos |
| `FONOLA_OLLAMA_URL`, `FONOLA_OLLAMA_MODEL` | Traducir letras con un [Ollama](https://ollama.com) tuyo |

Detrás de un proxy en una ruta, o junto a Jellyfin: `FONOLA_ROOT_PATH`, `FONOLA_JELLYFIN_URL` y `FONOLA_JELLYFIN_API_KEY`
(agrégalas en `compose.yaml`, en `environment`).

**Qué sale de tu servidor:** al buscar letras, portadas o datos de una canción se consultan LRCLIB, Lololyrics, iTunes, Deezer,
AcoustID y MusicBrainz con el título y el artista (o la huella del audio). Nada más.

**Respaldar:** el índice, las listas y el historial están en el volumen `fonola-data`.

## Sin Docker

Python 3.11 o más nuevo, `ffmpeg` y, para reconocer canciones, `fpcalc` (Chromaprint).

```bash
pip install .
FONOLA_MUSIC=~/Musica FONOLA_DATA=~/.fonola-server FONOLA_PASSWORD='tu contraseña larga' python -m fonola_server
```

## Desarrollo

```bash
pip install -e ".[dev]"
pytest -q && ruff check .
bash tools/humo.sh        # arma la imagen y la prueba con una canción
```

Este repo se genera a partir de otro más grande, así que los cambios de `src/` y `tests/` se integran allá y vuelven aquí en la
siguiente versión. Los reportes y las propuestas son bienvenidos en *Issues*.

## Licencia

[AGPL-3.0](LICENSE) o posterior: puedes usarlo, cambiarlo y compartirlo; si ofreces una versión cambiada como servicio, comparte
también tus cambios.
