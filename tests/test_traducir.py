"""Traducción de letras en el servidor, con un Ollama de mentira."""

import json
import time

import pytest

from fonola_server import traducir


class Lib:
    textos = None

    def __init__(self, path):
        self.path, self.pend, self.saved = path, [("a", "es", time.time())], {}

    def path_of(self, tid):
        return self.path

    def pending_translations(self, with_ts=False):
        return [{"id": t, "lang": lg, "ts": ts} for t, lg, ts in self.pend]

    def translation(self, tid, lang):
        return self.saved.get((tid, lang))

    def save_translation(self, tid, lang, lines, by):
        self.saved[tid, lang] = {"lines": lines, "by": by}
        self.drop_translation_request(tid, lang)

    def drop_translation_request(self, tid, lang):
        self.pend = [p for p in self.pend if p[:2] != (tid, lang)]


@pytest.fixture
def lib(tmp_path):
    song = tmp_path / "x.mp3"
    song.write_bytes(b"")
    text = "[ar:Alguien]\n[00:01.00]Hello <00:01.50>world\n[00:02.00]♪\n[00:03.00][Chorus]\n[00:04.00]Hello world\n"
    song.with_suffix(".lrc").write_text(text + "".join(f"[00:{i:02}.00]line {chr(97 + i)}\n" for i in range(10, 26)), "utf-8")
    return Lib(song)


@pytest.fixture(autouse=True)
def modelos(monkeypatch):
    """Los que tiene bajados Ollama."""
    have = [{"name": "m"}]

    class R:
        def raise_for_status(self):
            pass

        def json(self):
            return {"models": have}

    monkeypatch.setattr(traducir.requests, "get", lambda url, timeout: R())
    return have


@pytest.fixture
def ollama(monkeypatch):
    calls = []

    class R:
        def __init__(self, body):
            self.body = body

        def raise_for_status(self):
            pass

        def json(self):
            keys = self.body["format"]["required"]
            return {"message": {"content": json.dumps({k: f"t{k}" for k in keys})}}

    monkeypatch.setattr(traducir.requests, "post", lambda url, json, timeout: calls.append(json) or R(json))
    return calls


def test_lineas_como_las_ve_fonola():
    assert traducir.lines_of("[00:01.00][00:09.00]Hola <00:01.20>mundo\n[00:02.00]\n♪\n[Coro]\n  Sin tiempo \nSin tiempo") == \
        ["Hola mundo", "Sin tiempo"]


def test_traduce_por_partes_con_contexto(lib, ollama):
    t = traducir.Traductor(lib, "http://x/", "m", log=lambda *_: None)
    assert t.step() and not lib.pend
    got = lib.saved["a", "es"]
    assert got["by"] == "m" and len(got["lines"]) == 17 and got["lines"]["Hello world"] == "t1"
    assert len(ollama) == 2 and "ya traducido" in ollama[1]["messages"][1]["content"]
    assert not t.step()


def test_deja_la_primera_oportunidad_a_la_pc(lib, ollama):
    t = traducir.Traductor(lib, "http://x", "m", log=lambda *_: None)
    t.maker_seen = time.time()
    assert not t.step() and not ollama
    lib.pend = [("a", "es", time.time() - traducir.MAKER_GRACE - 1)]
    assert t.step() and ollama


def test_no_insiste_para_siempre(lib, monkeypatch):
    def nope(*a, **k):
        raise OSError("sin conexión")

    monkeypatch.setattr(traducir.requests, "post", nope)
    t = traducir.Traductor(lib, "http://x", "m", log=lambda *_: None)
    for _ in range(traducir.TRIES):
        assert lib.pend and not t.step()
    assert not lib.pend and not lib.saved


def test_sin_el_modelo_las_pedidas_esperan(lib, ollama, modelos):
    modelos.clear()
    logs = []
    t = traducir.Traductor(lib, "http://x", "m", log=logs.append)
    for _ in range(traducir.TRIES + 2):
        assert not t.step() and lib.pend
    assert len(logs) == 1 and not ollama
    modelos.append({"name": "m"})
    assert t.step() and not lib.pend


def test_ollama_apagado_no_borra_las_pedidas(lib, monkeypatch):
    def nope(*a, **k):
        raise traducir.requests.ConnectionError("apagado")

    monkeypatch.setattr(traducir.requests, "get", nope)
    t = traducir.Traductor(lib, "http://x", "m", log=lambda *_: None)
    for _ in range(traducir.TRIES + 2):
        assert not t.step() and lib.pend
