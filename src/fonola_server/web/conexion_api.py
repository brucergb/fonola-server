"""Fonola en varios equipos: pasar la música de uno a otro y controlarlo a distancia.

El servidor solo hace de intermediario: cada Fonola abierto dice quién es y qué suena, y espera órdenes con una petición larga
(`/wait`). Todo vive en memoria: al reiniciarlo, los equipos se vuelven a anunciar solos.
"""

from __future__ import annotations

import asyncio
import time
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

VIVO = 45.0          # s sin noticias para darlo por cerrado
CADUCA = 10.0        # una orden que nadie recogió: un teléfono que despierta tarde no debe empezar a sonar solo
ESPERA = 25.0
MAX_COLA = 50_000
MAX_EQUIPOS = 50
Id = Field(min_length=1, max_length=64)


class Estado(BaseModel):
    track: str | None = Field(None, max_length=64)
    title: str = Field("", max_length=500)
    artist: str = Field("", max_length=500)
    position: float = Field(0, ge=0)
    duration: float = Field(0, ge=0)
    index: int = Field(0, ge=0)                          # lugar en la cola (la cola solo viaja cuando cambia)
    playing: bool = False
    volume: float | None = Field(None, ge=0, le=1)      # None: lo manejan los botones del equipo (teléfono)


class Cola(BaseModel):
    ids: list[str] = Field(default_factory=list, max_length=MAX_COLA)
    index: int = Field(0, ge=0)
    shuffle: bool = False
    repeat: Literal["off", "all", "one"] = "off"
    original: list[str] = Field(default_factory=list, max_length=MAX_COLA)    # al pasarla: el orden sin mezclar
    skip: list[str] = Field(default_factory=list, max_length=MAX_COLA)        # las desmarcadas


class Equipo(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    kind: Literal["pc", "phone"] = "pc"
    state: Estado = Estado()
    queue: Cola | None = None        # solo cuando cambia


class Orden(BaseModel):
    sender: str = Id
    # load: toca esto · give: pásamelo · taken: ya suena acá (el que lo tenía se pausa)
    op: Literal["load", "give", "taken", "play", "pause", "next", "prev", "seek", "volume", "jump"]
    value: float | None = None       # seek: segundos · volume: 0–1 · jump: lugar en la cola
    track: str | None = Field(None, max_length=64)    # jump: la canción que se vio ahí (la cola pudo cambiar)
    queue: Cola | None = None
    position: float = Field(0, ge=0)
    playing: bool = True


class Centro:
    """Los métodos solo se llaman desde el bucle de asyncio: no necesitan candado."""

    def __init__(self, reloj=time.monotonic):
        self.reloj = reloj
        self.rev = int(time.time())      # tras reiniciar nadie se queda esperando una revisión vieja
        self.equipos: dict[str, dict] = {}

    def limpiar(self) -> None:
        ahora = self.reloj()
        for k in [k for k, e in self.equipos.items() if ahora - e["visto"] > VIVO]:
            del self.equipos[k]
            self.rev += 1

    def anunciar(self, dev: str, e: Equipo) -> int:
        self.limpiar()
        ahora = self.reloj()
        x = self.equipos.get(dev)
        if x is None:
            if len(self.equipos) >= MAX_EQUIPOS:
                raise HTTPException(429, "Demasiados equipos conectados")
            x = self.equipos[dev] = {"cola": Cola(), "cola_rev": 0, "ordenes": [], "turno": 0}
        if e.queue is not None and e.queue != x["cola"]:
            x["cola"] = e.queue
            x["cola_rev"] += 1
        x.update(name=e.name, kind=e.kind, state=e.state, visto=ahora, desde=ahora)
        self.rev += 1
        return self.rev

    def otros(self, dev: str) -> list[dict]:
        ahora = self.reloj()
        out = [{"id": k, "name": e["name"], "kind": e["kind"], "queue_rev": e["cola_rev"], "queue_len": len(e["cola"].ids),
                "age": round(ahora - e["desde"], 2), **e["state"].model_dump()}
               for k, e in self.equipos.items() if k != dev]
        return sorted(out, key=lambda d: (not d["playing"], d["name"].casefold()))

    def mandar(self, dev: str, o: Orden) -> None:
        self.limpiar()
        if dev not in self.equipos:
            raise HTTPException(404, "Ese equipo ya no está abierto")
        ordenes = self.equipos[dev]["ordenes"]
        if o.op in ("seek", "volume"):       # al arrastrar solo importa la última
            ordenes[:] = [x for x in ordenes if x[1].op != o.op]
        ordenes.append((self.reloj(), o))
        del ordenes[:-50]

    def recoger(self, dev: str) -> list[dict]:
        ahora = self.reloj()
        x = self.equipos[dev]
        out = [{**o.model_dump(exclude_none=True), "age": round(ahora - t, 2)} for t, o in x["ordenes"] if ahora - t <= CADUCA]
        x["ordenes"] = []
        return out


def create_router(reloj=time.monotonic) -> tuple[APIRouter, Centro]:
    c = Centro(reloj)
    r = APIRouter(prefix="/api/fonola/connect")

    @r.put("/{dev}")
    async def anunciar(dev: str, body: Equipo):
        if len(dev) > 64:
            raise HTTPException(400, "Identificador muy largo")
        return {"rev": c.anunciar(dev, body)}

    @r.get("/{dev}/wait")
    async def esperar(request: Request, dev: str, rev: int = 0, wait: float = Query(ESPERA, ge=0, le=ESPERA)):
        """Responde en cuanto haya órdenes o cambie algún equipo (rev distinta), o a los `wait` segundos."""
        fin = time.monotonic() + wait
        turno = None
        while True:
            if dev not in c.equipos:
                raise HTTPException(404, "Anúnciate primero")      # el servidor se reinició: el equipo se vuelve a anunciar
            # al cambiar de red queda viva la espera anterior: que no se lleve las órdenes, porque ya nadie la lee
            if turno is None:
                turno = c.equipos[dev]["turno"] = c.equipos[dev]["turno"] + 1
            if turno != c.equipos[dev]["turno"] or await request.is_disconnected():
                return {"rev": rev, "devices": [], "commands": []}
            c.equipos[dev]["visto"] = c.reloj()
            c.limpiar()
            ordenes = c.recoger(dev)
            if ordenes or c.rev != rev or time.monotonic() >= fin:
                return {"rev": c.rev, "devices": c.otros(dev), "commands": ordenes}
            await asyncio.sleep(0.1)

    @r.get("/{dev}/queue")
    async def cola(dev: str):
        c.limpiar()
        if dev not in c.equipos:
            raise HTTPException(404, "Ese equipo ya no está abierto")
        return {"rev": c.equipos[dev]["cola_rev"], **c.equipos[dev]["cola"].model_dump()}

    @r.post("/{dev}/command")
    async def mandar(dev: str, body: Orden):
        if body.op == "load" and not (body.queue and body.queue.ids):
            raise HTTPException(400, "Falta la cola")
        if body.op in ("seek", "volume", "jump") and body.value is None:
            raise HTTPException(400, "Falta el valor")
        c.mandar(dev, body)
        return {"ok": True}

    @r.delete("/{dev}")
    async def cerrar(dev: str):
        if c.equipos.pop(dev, None):
            c.rev += 1
        return {"ok": True}

    return r, c
