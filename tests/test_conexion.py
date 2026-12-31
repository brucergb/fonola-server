import threading
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient

from fonola_server.web import conexion_api

B = "/api/fonola/connect"


def _app():
    t = [1000.0]
    router, centro = conexion_api.create_router(lambda: t[0])
    app = FastAPI()
    app.include_router(router)
    return TestClient(app), centro, t


def _alta(c, dev, **estado):
    r = c.put(f"{B}/{dev}", json={"name": dev.upper(), "kind": "pc", "state": estado, "queue": {"ids": ["a", "b"], "index": 1}})
    assert r.status_code == 200
    return r.json()["rev"]


def test_pasar_la_musica():
    c, _, t = _app()
    _alta(c, "pc", track="b", position=61.5, playing=True)
    rev = _alta(c, "tel")
    d = c.get(f"{B}/tel/wait?rev=0").json()
    assert [(x["id"], x["position"], x["queue_len"]) for x in d["devices"]] == [("pc", 61.5, 2)] and d["commands"] == []
    assert c.get(f"{B}/pc/queue").json()["ids"] == ["a", "b"]
    # el teléfono la pide; la PC se la manda; el teléfono confirma
    assert c.post(f"{B}/pc/command", json={"sender": "tel", "op": "give"}).status_code == 200
    assert c.get(f"{B}/pc/wait?rev={rev}").json()["commands"][0]["sender"] == "tel"
    c.post(f"{B}/tel/command", json={"sender": "pc", "op": "load", "queue": {"ids": ["a", "b"], "index": 1}, "position": 62})
    t[0] += 0.5
    o = c.get(f"{B}/tel/wait?rev={rev}").json()["commands"][0]
    assert (o["op"], o["position"], o["queue"]["index"], o["age"]) == ("load", 62, 1, 0.5)
    assert c.get(f"{B}/tel/wait?rev={rev}&wait=0").json()["commands"] == []          # una sola vez


def test_ordenes_viejas_y_equipos_cerrados():
    c, _, t = _app()
    _alta(c, "pc")
    _alta(c, "tel")
    c.post(f"{B}/tel/command", json={"sender": "pc", "op": "play"})
    t[0] += 11
    assert c.get(f"{B}/tel/wait?rev=0").json()["commands"] == []                      # no suena solo al despertar
    for v in (0.2, 0.5, 0.7):
        c.post(f"{B}/tel/command", json={"sender": "pc", "op": "volume", "value": v})
    assert [x["value"] for x in c.get(f"{B}/tel/wait?rev=0").json()["commands"]] == [0.7]
    t[0] += 40                                                                        # la PC lleva 51 s callada
    assert c.get(f"{B}/tel/wait?rev=0").json()["devices"] == []
    assert c.post(f"{B}/pc/command", json={"sender": "tel", "op": "pause"}).status_code == 404
    assert c.get(f"{B}/pc/wait").status_code == 404                                   # tiene que volver a anunciarse
    _alta(c, "pc")
    c.delete(f"{B}/pc")
    assert c.get(f"{B}/tel/wait?rev=0").json()["devices"] == []


def test_datos_malos():
    c, _, _ = _app()
    _alta(c, "pc")
    for o in ({"op": "load"}, {"op": "seek"}, {"op": "jump"}):
        assert c.post(f"{B}/pc/command", json={"sender": "x", **o}).status_code == 400
    assert c.post(f"{B}/pc/command", json={"sender": "x", "op": "borrar"}).status_code == 422


def test_la_espera_despierta_con_una_orden():
    router, _ = conexion_api.create_router()
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as c:
        rev = _alta(c, "pc")
        threading.Timer(0.4, lambda: c.post(f"{B}/pc/command", json={"sender": "x", "op": "next"})).start()
        t0 = time.monotonic()
        d = c.get(f"{B}/pc/wait?rev={rev}&wait=5").json()
        assert d["commands"][0]["op"] == "next" and 0.2 < time.monotonic() - t0 < 2


def test_la_espera_abandonada_no_se_lleva_las_ordenes():
    """El teléfono cambió de red: su espera anterior sigue viva en fonola_server, pero la orden es para la nueva."""
    c, centro, _ = _app()
    rev = _alta(c, "tel")
    got = {}

    def espera(k):
        got[k] = c.get(f"{B}/tel/wait?rev={rev}&wait=5").json()["commands"]

    hilos = []
    for i, k in enumerate(("vieja", "nueva"), 1):
        hilos.append(threading.Thread(target=espera, args=(k,)))
        hilos[-1].start()
        t0 = time.monotonic()
        while centro.equipos["tel"]["turno"] < i and time.monotonic() - t0 < 5:
            time.sleep(0.01)
    c.post(f"{B}/tel/command", json={"sender": "pc", "op": "play"})
    for h in hilos:
        h.join(10)
    assert got["vieja"] == [] and [o["op"] for o in got["nueva"]] == ["play"]
