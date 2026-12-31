from types import SimpleNamespace

from fonola_server import lololyrics as lolo

ARTIST = '<a href="/lyrics/5.html" class="bbcode_url artist">Warriors Unite</a><a href="/lyrics/6.html" class="bbcode_url artist">Otra</a>'


def test_busca_y_no_recuerda_las_fallas(monkeypatch):
    calls, ok = [], [False]

    def get(_m, url, **k):
        calls.append(url)
        if not ok[0]:
            return SimpleNamespace(ok=False, status_code=503, text="")
        body = '<div id="lyrics_txt" class="x">Uno<br />Dos &amp; tres</div>' if "/lyrics/" in url else ARTIST
        return SimpleNamespace(ok=True, status_code=200, text=body)

    monkeypatch.setattr(lolo, "_cache", {})
    monkeypatch.setattr(lolo.net, "request", get)
    assert lolo.search("Warriors Unite", "Zeta") is None
    ok[0] = True
    assert lolo.search("Warriors Unite", "Zeta") == {"text": "Uno\nDos & tres", "track": "Warriors Unite", "artist": "Zeta"}
    n = len(calls)
    assert lolo.search("No existe", "Zeta") is None and len(calls) == n     # la página del artista se guarda un día
