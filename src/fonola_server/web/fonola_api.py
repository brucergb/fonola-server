"""API de la biblioteca para Fonola (el reproductor): /api/fonola/…

Solo funciona donde la biblioteca es una carpeta local. Sin biblioteca, todo responde
503 para que el cliente lo explique en vez de fallar raro.
"""

from __future__ import annotations

import gzip
import json
import mimetypes
import time
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from fonola_server import __version__, fonola, traducir
from fonola_server.config import DATA, Config

CACHE = DATA / "fonola-cache"
API_VERSION = 1


LANG = r"^[a-z]{2}$"


class TrashIn(BaseModel):
    files: list[str] = Field(min_length=1, max_length=20000)


class EventsIn(BaseModel):
    events: list[dict]


class ExplicitIn(BaseModel):
    value: bool


class TagsIn(BaseModel):
    # solo los campos presentes se escriben; path: ruta relativa nueva (None: no se mueve)
    title: str | None = None
    artists: list[str] | None = None
    album: str | None = None
    albumartist: str | None = None
    year: str | None = None
    track: str | None = None
    disc: str | None = None
    genre: str | None = None
    path: str | None = None


class PlaylistsIn(BaseModel):
    items: list[dict]


class CuesIn(BaseModel):
    cue_in: float | None = None
    cue_out: float | None = None


class TrackCutIn(BaseModel):
    start: float | None = None       # segundos del audio actual
    end: float | None = None
    remove: list[tuple[float, float]] = []
    exact: bool = False              # re-codificar para cortar a la muestra


class LyricsIn(BaseModel):
    text: str
    synced: bool = True


class TranslationIn(BaseModel):
    lang: str = Field(pattern=LANG)
    by: str = Field("", max_length=80)
    lines: dict[str, str]


class LetraIaIn(BaseModel):
    estado: Literal["pendiente", "haciendo", "lista", "fallo"]
    pct: int = Field(0, ge=0, le=100)
    msg: str = Field("", max_length=300)


def _gzip_json(request: Request, data) -> Response:
    body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    if "gzip" in request.headers.get("accept-encoding", "") and len(body) > 1024:
        return Response(gzip.compress(body, 6), media_type="application/json",
                        headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding"})
    return Response(body, media_type="application/json")


def create_router(cfg: Config, log=print, downloads: bool = False) -> tuple[APIRouter, fonola.Library | None]:
    root = cfg.music_root
    lib = fonola.Library(root, fonola.DB_PATH, write_ratings=cfg.fonola_write_ratings) if root and Path(root).is_dir() else None
    traductor = traducir.Traductor(lib, cfg.ollama_url, cfg.ollama_model, log) if lib and cfg.ollama_url else None
    if traductor:
        lib.traductor = traductor
        traductor.start()
    parecidas = None
    if lib and cfg.fonola_similar:
        try:
            from fonola_server import parecido
        except ImportError:         # sin numpy (instalación mínima en la PC): solo falta «Más como esta»
            log("fonola: sin numpy no hay «Más como esta»")
        else:
            parecidas = parecido.Parecido(lib, log)
            parecidas.start()
    r = APIRouter(prefix="/api/fonola")

    def need() -> fonola.Library:
        if lib is None:
            raise HTTPException(503, "Este servidor no tiene la biblioteca como carpeta local")
        return lib

    def path_or_404(tid: str) -> Path:
        p = need().path_of(tid)
        if p is None:
            raise HTTPException(404, "No existe esa canción")
        return p

    @r.get("/info")
    def info():
        if lib is None:
            return {"api": API_VERSION, "ytm": __version__, "library": False, "downloads": downloads}
        done, total = lib.progress
        return {"api": API_VERSION, "ytm": __version__, "library": True, "downloads": downloads, "rev": lib.rev(), "tracks": lib.count(),
                "scanning": lib.scanning, "progress": [done, total], "last_scan": lib.last_scan,
                "error": lib.last_error, "pending_ratings": len(lib.pending_writes())}

    @r.get("/tracks/{tid}/similar")
    def similar(tid: str, limit: int = 60):
        """Canciones que suenan parecido, de más a menos. [] = todavía no se analiza."""
        path_or_404(tid)
        return (parecidas.similar(tid, max(1, min(limit, 200))) if parecidas else None) or []

    @r.get("/sounds")
    def sounds():
        """Avance del análisis de sonido."""
        return parecidas.status() if parecidas else {"analyzed": 0, "total": need().count(), "running": False}

    @r.get("/library")
    def tracks(request: Request, since: int = 0, ext: int = 0):
        # ext=1: el cliente entiende los campos nuevos (explicit). Fonola ≤ 0.2.2 se rompía si cambiaban.
        return _gzip_json(request, need().tracks_since(since, extended=bool(ext)))

    @r.get("/history")
    def history(request: Request, since: float = 0):
        """Lo que ha sonado, con fecha, para «Tu música» (ver `Library.history`)."""
        return _gzip_json(request, need().history(since))

    @r.get("/tracks/{tid}/audio")
    def audio(tid: str):
        p = path_or_404(tid)
        return FileResponse(p, media_type=mimetypes.guess_type(p.name)[0] or "application/octet-stream",
                            headers={"Cache-Control": "private, max-age=3600"})

    @r.get("/tracks/{tid}/cover")
    def cover(tid: str, size: int = 0):
        p = path_or_404(tid)
        row = need().row(tid)
        size = max(0, min(size, 1200))
        cached = CACHE / f"{tid}-{row['ahash']}-{int(row['mtime'])}-{size}.jpg"
        if cached.is_file():
            return FileResponse(cached, media_type="image/jpeg", headers={"Cache-Control": "max-age=86400"})
        data = fonola.cover_bytes(p)
        if not data:
            raise HTTPException(404, "Sin portada")
        if size:
            try:
                data = fonola.thumbnail(data, size)
                CACHE.mkdir(parents=True, exist_ok=True)
                cached.write_bytes(data)
            except Exception as e:  # noqa: BLE001 - imagen rara: se manda tal cual
                log(f"fonola: no pude reducir la portada de {p.name}: {e}")
        kind = "image/png" if data[:4] == b"\x89PNG" else "image/jpeg"
        return Response(data, media_type=kind, headers={"Cache-Control": "max-age=86400"})

    @r.get("/tracks/{tid}/cover/search")
    def search_cover(tid: str):
        """Portadas oficiales del álbum en iTunes y Deezer (solo las URL; no se guarda nada)."""
        from fonola_server import cover_search as cv

        row = need().row(tid)
        if row is None or row["deleted"]:
            raise HTTPException(404, "No existe esa canción")
        album = row["album"] or row["title"] or ""
        artist = row["albumartist"] or row["artist"] or ""
        out = []
        for source, fn in (("iTunes", cv.itunes_cover_url), ("Deezer", cv.deezer_cover_url)):
            try:
                url = fn(album, artist) if album and artist else None
            except Exception as e:  # noqa: BLE001 - un servicio caído no tumba al otro
                log(f"fonola: portada de {source} falló: {e}")
                url = None
            if url:
                out.append({"source": source, "url": url})
        return {"album": album, "artist": artist, "candidates": out}

    @r.put("/tracks/{tid}/cover")
    async def put_cover(tid: str, request: Request, url: str = ""):
        """Portada nueva: la imagen va en el cuerpo (JPEG/PNG/WebP) o, con `url`, una de las que dio la
        búsqueda (solo de iTunes o Deezer). Se guarda como JPEG ≤1200 px."""
        from starlette.concurrency import run_in_threadpool

        if url:
            from urllib.parse import urlparse

            host = urlparse(url).hostname or ""
            if urlparse(url).scheme != "https" or not f".{host}".endswith((".mzstatic.com", ".dzcdn.net", ".deezer.com")):
                raise HTTPException(400, "Solo portadas de iTunes o Deezer")
            from fonola_server import net

            try:
                data = await run_in_threadpool(net.get_bytes, url)
            except Exception as e:  # noqa: BLE001
                raise HTTPException(502, f"No se pudo bajar la portada: {e}") from None
            if not data:     # (None quitaría la portada)
                raise HTTPException(502, "No se pudo bajar la portada")
            return await run_in_threadpool(_cover_change, tid, data)
        data = await request.body()
        if not data:
            raise HTTPException(400, "Falta la imagen")
        if len(data) > 15_000_000:
            raise HTTPException(413, "Imagen demasiado grande")
        return await run_in_threadpool(_cover_change, tid, data)

    @r.delete("/tracks/{tid}/cover")
    def delete_cover(tid: str):
        return _cover_change(tid, None)

    def _cover_change(tid: str, data: bytes | None) -> dict:
        try:
            rev = need().set_cover(tid, data)
        except KeyError:
            raise HTTPException(404, "No existe esa canción") from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"ok": True, "rev": rev}

    @r.get("/tracks/{tid}/lyrics")
    def lyrics(tid: str):
        found = fonola.lyrics_of(path_or_404(tid))
        if not found:
            raise HTTPException(404, "Sin letra")
        return found

    @r.get("/tracks/{tid}/lyrics/search")
    def search_lyrics(tid: str, title: str = "", artist: str = "", all: bool = False):
        """Busca la letra en LRCLIB (y, si ahí no está, en LoloLyrics) con las etiquetas de la pista (o el título/artista que mande el cliente)
        y la devuelve sin escribir nada: Fonola la muestra en su editor y guarda con PUT si el usuario quiere.
        `candidates` trae todas las coincidencias (la elegida primero) para escoger otra cuando no es la canción;
        con `all=1` se pregunta todo: es el botón «Otras coincidencias»."""
        import requests

        from fonola_server import lololyrics
        from fonola_server import lyrics as lrc

        row = need().row(tid)
        if row is None or row["deleted"]:
            raise HTTPException(404, "No existe esa canción")
        title = title.strip() or row["title"] or Path(row["path"]).stem
        artist = artist.strip() or row["artist"] or ""
        try:
            found = lrc.candidates(title, artist, row["album"] or None, float(row["duration"] or 0), everything=all)
            error = None
        except (requests.RequestException, ValueError) as e:
            found, error = [], e
        f = found[0] if found else None
        sure = f is not None and bool(f.text) and (f.confident or f.synced)
        listed = [{"found": True, "source": "LRCLIB", "text": x.text or "", "synced": x.synced, "confident": x.confident,
                   "instrumental": x.instrumental, "reason": x.reason, "track": x.track, "artist": x.artist,
                   "album": x.album, "duration": x.duration} for x in found]
        # la electrónica suele estar solo en LoloLyrics (sin tiempos); LRCLIB a veces la marca como instrumental
        if all or not sure:
            try:
                lolo = lololyrics.search(title, artist)
            except (requests.RequestException, ValueError):
                lolo = None
            if lolo:
                mine = {"found": True, "source": "LoloLyrics", "synced": False, "confident": True, "instrumental": False,
                        "reason": "", "album": "", "duration": 0, **lolo}
                listed = [*listed, mine] if sure else [mine, *listed]
        if not listed:
            if error:
                raise HTTPException(502, f"LRCLIB no respondió: {error}")
            return {"found": False}
        return {**listed[0], "candidates": [x for x in listed if x["text"]]}

    @r.put("/tracks/{tid}/lyrics")
    def save_lyrics(tid: str, body: LyricsIn):
        if len(body.text) > 200_000:
            raise HTTPException(413, "Letra demasiado larga")
        try:
            rev = need().save_lyrics(tid, body.text)
        except KeyError:
            raise HTTPException(404, "No existe esa canción") from None
        return {"ok": True, "rev": rev}

    # -- letra con IA: la pide el teléfono, la hace Fonola en la PC
    ia_vista = [0.0]        # la última vez que preguntó una PC que puede hacerla

    @r.post("/tracks/{tid}/lyrics/ai")
    def pedir_letra_ia(tid: str):
        try:
            need().pedir_letra_ia(tid)
        except KeyError:
            raise HTTPException(404, "No existe esa canción") from None
        except ValueError as e:
            raise HTTPException(409, str(e)) from None
        return letra_ia(tid)

    @r.get("/tracks/{tid}/lyrics/ai")
    def letra_ia(tid: str):
        r = need().letra_ia(tid)
        if r is None:
            raise HTTPException(404, "No está pedida")
        return r | {"maker": time.time() - ia_vista[0] < 60}

    @r.put("/tracks/{tid}/lyrics/ai")
    def avance_letra_ia(tid: str, body: LetraIaIn):
        ia_vista[0] = time.time()
        if not need().avance_letra_ia(tid, body.estado, body.pct, body.msg):
            raise HTTPException(404, "Ya no hace falta")
        return {"ok": True}

    @r.delete("/tracks/{tid}/lyrics/ai")
    def cancelar_letra_ia(tid: str):
        need().olvidar_letra_ia(tid)
        return {"ok": True}

    @r.get("/lyrics/ai/pending")
    def letras_ia_por_hacer():
        ia_vista[0] = time.time()
        return {"items": need().letras_ia_por_hacer()}

    @r.get("/tracks/{tid}/translation")
    def translation(tid: str, lang: str = Query(pattern=LANG)):
        found = need().translation(tid, lang)
        if not found:
            raise HTTPException(404, "Sin traducción")
        return found

    @r.put("/tracks/{tid}/translation")
    def save_translation(tid: str, body: TranslationIn):
        if sum(len(k) + len(v) for k, v in body.lines.items()) > 200_000:
            raise HTTPException(413, "Traducción demasiado larga")
        try:
            need().save_translation(tid, body.lang, body.lines, body.by)
        except KeyError:
            raise HTTPException(404, "No existe esa canción") from None
        return {"ok": True}

    @r.post("/tracks/{tid}/translation/request")
    def request_translation(tid: str, lang: str = Query(pattern=LANG)):
        """La pide un cliente que no puede traducir (el teléfono): la hace Fonola en la PC si está abierto o, si no,
        el servidor (`server`: true si tiene con qué)."""
        try:
            need().request_translation(tid, lang)
        except KeyError:
            raise HTTPException(404, "No existe esa canción") from None
        if traductor:
            traductor.wake()
        return {"ok": True, "server": traductor is not None}

    @r.get("/translations/pending")
    def pending_translations(texts: int = 0):
        if traductor:        # solo pregunta quien puede traducir: Fonola en la PC
            traductor.maker_seen = time.time()
            if texts:        # las versiones anteriores no hacen las de la familia
                traductor.texts_seen = time.time()
        # `texts`: letras sueltas que pidió la familia (no son canciones de esta biblioteca)
        sueltas = [{k: p[k] for k in ("id", "lang", "lines", "done")} for p in lib.textos.por_traducir()] if texts and lib and lib.textos else []
        return {"items": need().pending_translations(), "texts": sueltas}

    @r.put("/translations/texts/{tid}")
    def save_text_translation(tid: str, body: TranslationIn):
        if not (need().textos and lib.textos.guardar_traduccion(tid, body.lines, body.by)):
            raise HTTPException(404, "Ya no hace falta")
        return {"ok": True}

    @r.put("/tracks/{tid}/explicit")
    def explicit(tid: str, body: ExplicitIn):
        try:
            rev = need().set_explicit(tid, body.value)
        except KeyError:
            raise HTTPException(404, "No existe esa canción") from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"ok": True, "rev": rev}

    @r.put("/tracks/{tid}/cues")
    def cues(tid: str, body: CuesIn):
        """Marcas de inicio/final para saltar intros y outros (null = quitar). No toca el archivo."""
        try:
            rev = need().set_cues(tid, body.cue_in, body.cue_out)
        except KeyError:
            raise HTTPException(404, "No existe esa canción") from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"ok": True, "rev": rev}

    @r.get("/tracks/{tid}/cut")
    def cut_state(tid: str):
        try:
            return need().cut_state(tid)
        except KeyError:
            raise HTTPException(404, "No existe esa canción") from None

    @r.post("/tracks/{tid}/cut")
    def cut_track(tid: str, body: TrackCutIn):
        """Recorta el archivo (inicio, fin y tramos de en medio). El original queda como .orig: DELETE lo regresa."""
        if len(body.remove) > 100:
            raise HTTPException(400, "Demasiados tramos")
        try:
            out = need().cut(tid, body.start, body.end, body.remove, body.exact)
        except KeyError:
            raise HTTPException(404, "No existe esa canción") from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        except Exception as e:  # noqa: BLE001
            raise HTTPException(500, f"No se pudo cortar: {e}") from None
        return {"ok": True, **out}

    @r.delete("/tracks/{tid}/cut")
    def uncut_track(tid: str):
        try:
            out = need().uncut(tid)
        except KeyError:
            raise HTTPException(404, "No existe esa canción") from None
        except FileNotFoundError:
            raise HTTPException(409, "La canción no tiene un original guardado") from None
        except Exception as e:  # noqa: BLE001
            raise HTTPException(500, f"No se pudo deshacer: {e}") from None
        return {"ok": True, **out}

    @r.get("/tracks/{tid}/tags")
    def tags(tid: str):
        try:
            return need().tags_of(tid)
        except KeyError:
            raise HTTPException(404, "No existe esa canción") from None

    @r.get("/tracks/{tid}/identify")
    def identify_track(tid: str):
        """Qué canción es según su audio (AcoustID → MusicBrainz). Solo propone: no escribe nada."""
        from fonola_server import reconocer

        p = need().path_of(tid)
        if p is None:
            raise HTTPException(404, "No existe esa canción")
        if not cfg.acoustid_key:
            raise HTTPException(409, "El servidor no tiene llave de AcoustID")
        try:
            return reconocer.sugerir(cfg, p)
        except Exception as e:  # noqa: BLE001 - AcoustID o MusicBrainz caídos, archivo ilegible…
            log(f"fonola: no pude identificar {p.name}: {e}")
            raise HTTPException(502, "No se pudo consultar el catálogo; intenta más tarde") from None

    @r.put("/tracks/{tid}/tags")
    def edit_tags(tid: str, body: TagsIn):
        changes = body.model_dump(exclude_none=True)
        path = changes.pop("path", None)
        try:
            out = need().edit_tags(tid, changes, path)
        except KeyError:
            raise HTTPException(404, "No existe esa canción") from None
        except FileExistsError as e:
            raise HTTPException(409, f"Ya existe otro archivo en {e}") from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        refresh = getattr(cfg, "jellyfin_url", None)
        if refresh:
            import threading

            from fonola_server import jellyfin

            threading.Thread(target=jellyfin.refresh, args=(cfg,), daemon=True).start()
        return {"ok": True, **out}

    @r.delete("/tracks/{tid}")
    def trash(tid: str):
        """Quita la canción: el archivo va a _papelera/ (se recupera con /trash/restore)."""
        try:
            dest = need().trash(tid)
        except KeyError:
            raise HTTPException(404, "No existe esa canción") from None
        return {"ok": True, "trash": dest, "rev": need().rev()}

    def trashed(file: str) -> Path:
        p = need().trash_path(file)
        if p is None:
            raise HTTPException(404, "Esa canción ya no está en la papelera")
        return p

    @r.get("/trash")
    def trash_list():
        return {"items": need().trash_list()}

    @r.get("/trash/audio")
    def trash_audio(file: str):
        p = trashed(file)
        return FileResponse(p, media_type=mimetypes.guess_type(p.name)[0] or "application/octet-stream")

    @r.get("/trash/cover")
    def trash_cover(file: str, size: int = 160):
        data = fonola.cover_bytes(trashed(file))
        if not data:
            raise HTTPException(404, "Sin portada")
        try:
            data = fonola.thumbnail(data, max(32, min(size, 1200)))
        except Exception as e:  # noqa: BLE001 - imagen rara: se manda tal cual
            log(f"fonola: portada rara en la papelera: {e}")
        return Response(data, media_type="image/png" if data[:4] == b"\x89PNG" else "image/jpeg")

    @r.post("/trash/restore")
    def trash_restore(body: TrashIn):
        done = []
        for f in body.files:
            trashed(f)
            try:
                done.append(need().trash_restore(f))
            except ValueError as e:
                raise HTTPException(400, str(e)) from None
        return {"ok": True, "paths": done, "rev": need().rev()}

    @r.post("/trash/purge")
    def trash_purge(body: TrashIn):
        """Borra para siempre justo estas (no «todo»: así no se va algo que se quitó mientras tanto)."""
        return {"ok": True, "purged": need().trash_purge(body.files)}

    @r.post("/events")
    def events(body: EventsIn):
        if len(body.events) > 5000:
            raise HTTPException(413, "Demasiados eventos en un envío")
        return need().add_events(body.events)

    @r.post("/playlists")
    def playlists(body: PlaylistsIn):
        """Listas de Fonola: el dispositivo manda las suyas y recibe todas, mezcladas."""
        if len(body.items) > 2000:
            raise HTTPException(413, "Demasiadas listas en un envío")
        return {"items": need().sync_playlists(body.items)}

    @r.post("/rescan")
    def rescan():
        import threading

        threading.Thread(target=need().scan, args=(log,), daemon=True).start()
        return {"ok": True}

    # ---- ReplayGain de las que no lo traen (trabajo largo en segundo plano; una sola vez a la vez)
    rg = {"running": False, "total": 0, "done": 0, "failed": 0, "last": "", "started": 0.0, "stop": False}

    def _rg_run(ids: list[str], workers: int) -> None:
        import concurrent.futures as cf
        import time

        def one(tid: str) -> None:
            if rg["stop"]:
                return
            try:
                res = need().write_replaygain(tid)
            except Exception as e:  # noqa: BLE001 - un archivo raro no detiene el lote
                res = None
                log(f"fonola: ReplayGain de {tid} falló: {e}")
            rg["done"] += 1
            if res is None:
                rg["failed"] += 1
            else:
                rg["last"] = tid
            if rg["done"] % 25 == 0 or rg["done"] == rg["total"]:
                pct = 100 * rg["done"] // max(1, rg["total"])
                el = time.time() - rg["started"]
                eta = el / rg["done"] * (rg["total"] - rg["done"])
                log(f"fonola: ReplayGain [{pct}%] {rg['done']}/{rg['total']} (fallaron {rg['failed']}, "
                    f"faltan ~{eta / 60:.0f} min)")

        try:
            with cf.ThreadPoolExecutor(max_workers=workers) as ex:
                list(ex.map(one, ids))
        finally:
            rg["running"] = False
            log(f"fonola: ReplayGain terminado: {rg['done'] - rg['failed']} escritas, {rg['failed']} fallaron")

    @r.get("/replaygain")
    def rg_status():
        """Avance del lote de ReplayGain y cuántas canciones siguen sin él."""
        return {**{k: v for k, v in rg.items() if k != "stop"}, "missing": len(need().missing_replaygain())}

    @r.post("/replaygain")
    def rg_start(limit: int = 0, workers: int = 2, stop: int = 0):
        """Calcula y escribe el ReplayGain de pista en las canciones que no lo traen (limit=0: todas).
        stop=1 detiene el lote después de las que ya van."""
        import threading
        import time

        if stop:
            rg["stop"] = True
            return {"stopping": rg["running"]}
        if rg["running"]:
            raise HTTPException(409, "Ya hay un lote en curso")
        ids = need().missing_replaygain()
        if limit > 0:
            ids = ids[:limit]
        rg.update(running=True, total=len(ids), done=0, failed=0, last="", started=time.time(), stop=False)
        threading.Thread(target=_rg_run, args=(ids, max(1, min(workers, 4))), daemon=True).start()
        return {"started": len(ids)}

    return r, lib
