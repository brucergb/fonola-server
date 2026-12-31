"""Traducción de letras en el servidor, con un modelo local (Ollama), para lo que pide el teléfono.

La PC es varias veces más rápida (GPU): si Fonola está abierto ahí —se sabe porque pregunta cada 20 s por las
pendientes—, se le deja a ella un rato; si no, la hace este hilo. Mismo modelo, mismas instrucciones y mismo formato
(línea original → traducción) que core/src/translate.rs de Fonola."""

from __future__ import annotations

import json
import re
import threading
import time

import requests

LANGS = {"es": "español de México", "en": "inglés", "pt": "portugués de Brasil", "fr": "francés", "it": "italiano"}
CHUNK = 14
MAKER_ALIVE = 60       # s desde la última consulta de la PC para darla por abierta
MAKER_GRACE = 240      # s que se le dejan si está abierta
TRIES = 3

_STAMP = re.compile(r"^\s*\[[^\]]*\]")
_WORD = re.compile(r"<\d+:\d+(?:[.:]\d+)?>")


def lines_of(text: str) -> list[str]:
    """Líneas con letra, en orden y sin repetir, tal como las ve Fonola: sin marcas de tiempo, vacías, «♪» ni rótulos."""
    out: dict[str, None] = {}
    for line in text.splitlines():
        while m := _STAMP.match(line):
            line = line[m.end():]
        line = _WORD.sub("", line).strip()
        if any(c.isalpha() for c in line):
            out[line] = None
    return list(out)


class Traductor:
    def __init__(self, lib, url: str, model: str, log=print) -> None:
        self.lib, self.url, self.model, self.log = lib, url.rstrip("/"), model, log
        self.maker_seen = 0.0
        self.texts_seen = 0.0  # ídem, una PC que también hace las letras de la familia
        self._wake = threading.Event()
        self._fails: dict[tuple[str, str], int] = {}
        self._down = False     # ya se avisó en el registro que Ollama no contesta

    def start(self) -> None:
        threading.Thread(target=self._loop, name="traducir", daemon=True).start()

    def wake(self) -> None:
        self._wake.set()

    def _loop(self) -> None:
        while True:
            self._wake.wait(20)
            self._wake.clear()
            try:
                while self.step():
                    pass
            except Exception as e:  # noqa: BLE001 - el hilo no debe morir
                self.log(f"traducir: {e}")

    def _mine(self, ts: float, seen: float) -> bool:
        now = time.time()
        return now - seen > MAKER_ALIVE or now - ts > MAKER_GRACE

    def _ready(self) -> bool:
        """¿Ollama contesta y ya tiene el modelo? Si no (arrancando, apagado, sin bajar), las pedidas esperan sin perderse."""
        try:
            r = requests.get(f"{self.url}/api/tags", timeout=10)
            r.raise_for_status()
            why = "" if any(m["name"] == self.model for m in r.json()["models"]) else f"falta el modelo {self.model}"
        except (requests.RequestException, ValueError, KeyError) as e:
            why = str(e)
        if why and not self._down:
            self.log(f"traducir: Ollama no está listo, las pedidas esperan: {why}")
        self._down = bool(why)
        return not why

    def step(self) -> bool:
        """Hace una de las pedidas. False = no hay nada que le toque."""
        for p in self.lib.pending_translations(with_ts=True):
            if not self._mine(p["ts"], self.maker_seen):
                continue
            if not self._ready():
                return False
            key = (p["id"], p["lang"])
            t0 = time.time()
            try:
                n = self.translate(*key)
                self.log(f"traducir: {p['id']} al {p['lang']}, {n} líneas en {time.time() - t0:.0f} s")
                self._fails.pop(key, None)
                return True
            except Exception as e:  # noqa: BLE001 - respuesta rara, se acabó el tiempo…
                self._fails[key] = self._fails.get(key, 0) + 1
                self.log(f"traducir: {p['id']} al {p['lang']} falló ({self._fails[key]}): {e}")
                if self._fails[key] >= TRIES:      # no insistir para siempre; se puede volver a pedir
                    self._fails.pop(key)
                    self.lib.drop_translation_request(*key)
                return False
        return self._step_text()

    def _step_text(self) -> bool:
        """Una de las letras que pidió la familia (después de las tuyas). Se va guardando por partes: allá se ve el avance."""
        textos = self.lib.textos
        for p in textos.por_traducir() if textos else ():
            if not self._mine(p["ts"], self.texts_seen):
                continue
            if not self._ready():
                return False
            key = (p["id"], p["lang"])
            t0 = time.time()
            try:
                self._fill(p["lang"], p["lines"], p["done"], lambda d, i=p["id"]: textos.guardar_traduccion(i, d, self.model))
                self.log(f"traducir: letra de la familia al {p['lang']}, {len(p['lines'])} líneas en {time.time() - t0:.0f} s")
                self._fails.pop(key, None)
                return True
            except Exception as e:  # noqa: BLE001
                self._fails[key] = self._fails.get(key, 0) + 1
                self.log(f"traducir: letra de la familia al {p['lang']} falló ({self._fails[key]}): {e}")
                if self._fails[key] >= TRIES:
                    self._fails.pop(key)
                    textos.olvidar_traduccion(p["id"])
                return False
        return False

    def _fill(self, lang: str, lines: list[str], done: dict[str, str], step) -> int:
        """Completa `done`; `step(done)` después de cada trozo: False = ya no hace falta."""
        todo = [x for x in lines if x not in done]
        for i in range(0, len(todo), CHUNK):
            part = todo[i:i + CHUNK]
            at = lines.index(part[0])
            before = [f"{x} → {done[x]}" for x in lines[max(0, at - 6):at] if x in done]
            done.update(zip(part, self._chunk(LANGS[lang], before, part), strict=True))
            if step(done) is False:
                return 0
        return len(todo)

    def translate(self, tid: str, lang: str) -> int:
        from fonola_server.fonola import lyrics_of

        path = self.lib.path_of(tid)
        found = lyrics_of(path) if path else None
        lines = lines_of(found["text"]) if found else []
        if not lines or lang not in LANGS:
            self.lib.drop_translation_request(tid, lang)
            return 0
        done = dict((self.lib.translation(tid, lang) or {}).get("lines") or {})

        def step(_):
            # la PC se adelantó mientras tanto: queda la suya
            other = self.lib.translation(tid, lang)
            return not (other and all(x in other["lines"] for x in lines))

        missing = any(x not in done for x in lines)
        n = self._fill(lang, lines, done, step)
        if n or not missing:
            self.lib.save_translation(tid, lang, done, self.model)
        return n

    def _chunk(self, lang: str, before: list[str], lines: list[str]) -> list[str]:
        keys = [str(i + 1) for i in range(len(lines))]
        system = (f"Traduces letras de canciones al {lang}. Traduce el sentido natural de cada línea, no palabra por palabra, "
                  "usando el contexto de las demás. Una traducción por línea, breve, sin notas ni comillas. Si una línea ya "
                  f"está en {lang}, o son solo sonidos (oh, na na), déjala igual. Responde un objeto JSON con las mismas claves.")
        user = json.dumps(dict(zip(keys, lines, strict=True)), ensure_ascii=False)
        if before:
            user = "Lo anterior de la canción, ya traducido (solo de contexto):\n" + "\n".join(before) + "\n\nTraduce:\n" + user
        r = requests.post(f"{self.url}/api/chat", timeout=600, json={
            "model": self.model, "stream": False, "think": False, "keep_alive": "2m",
            "options": {"temperature": 0.2, "num_ctx": 4096, "num_predict": 1500},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "format": {"type": "object", "properties": {k: {"type": "string"} for k in keys}, "required": keys},
        })
        r.raise_for_status()
        got = json.loads(r.json()["message"]["content"])
        return [" ".join(str(got[k]).split()) or x for k, x in zip(keys, lines, strict=True)]
