"""Búsqueda de letras en LRCLIB: la elegida y la lista de coincidencias para escoger a mano."""

from types import SimpleNamespace

from fonola_server import lyrics, net


def item(artist, track, duration, synced=True, album=""):
    text = f"letra de {artist}"
    return {"artistName": artist, "trackName": track, "albumName": album, "duration": duration,
            "syncedLyrics": f"[00:01.00]{text}" if synced else None, "plainLyrics": text}


# lo que LRCLIB tenía para «How We Roll» de Concept Art (215 s) el 2026-12-28: nada del artista
HOMONIMAS = [item("Alvin & The Chipmunks", "How We Roll", 232), item("Ciara", "How We Roll", 200),
             item("Loick Essien", "How We Roll", 213), item("Digital Punk feat. Mean Machine", "How We Roll", 215, synced=False),
             item("Hollywood Undead", "How We Roll", 285)]


def lrclib(monkeypatch, exact=None, by_query=None):
    """`by_query`: respuesta de /search según las llaves de la consulta."""
    asked = []
    monkeypatch.setattr(net, "request", lambda *a, **k: SimpleNamespace(status_code=200 if exact else 404, json=lambda: exact))

    def get_json(url, params=None):
        asked.append(tuple(params))
        return (by_query or {}).get(tuple(params), [])

    monkeypatch.setattr(net, "get_json", get_json)
    return asked


def test_homonimas_de_otro_artista_son_dudosas_y_se_listan(monkeypatch):
    lrclib(monkeypatch, by_query={("track_name",): HOMONIMAS})
    found = lyrics.candidates("How We Roll", "Concept Art, Firelite, OMZ", "How We Roll", 215.4)
    # solo las que duran casi lo mismo (213 s ya queda fuera); ninguna es segura y cada una dice por qué
    assert [f.artist for f in found] == ["Digital Punk feat. Mean Machine"]
    assert not any(f.confident for f in found)
    assert all("otro artista" in f.reason for f in found)
    # la que antes se cargaba sola sigue siendo la primera: search no cambia
    assert lyrics.search("How We Roll", "Concept Art, Firelite, OMZ", "How We Roll", 215.4, loose=True).artist == "Digital Punk feat. Mean Machine"


def test_la_segura_va_primero_y_deja_de_preguntar(monkeypatch):
    buena = item("Beto", "Luna", 200)
    asked = lrclib(monkeypatch, by_query={("track_name", "artist_name"): [item("Beto", "Luna (Live)", 203), buena],
                                           ("track_name",): [item("Otro", "Luna", 200)]})
    found = lyrics.candidates("Luna", "Beto", None, 200)
    assert found[0].confident and found[0].text == buena["syncedLyrics"]
    assert asked == [("track_name", "artist_name")]


def test_todas_sigue_preguntando_y_no_repite(monkeypatch):
    buena = item("Beto", "Luna", 200)
    asked = lrclib(monkeypatch, exact=buena, by_query={("track_name", "artist_name"): [buena], ("q",): [buena],
                                                        ("track_name",): [item("Otro", "Luna", 201)]})
    # sin `everything`, la firma exacta basta
    assert [f.artist for f in lyrics.candidates("Luna", "Beto", None, 200)] == ["Beto"] and asked == []
    found = lyrics.candidates("Luna", "Beto", None, 200, everything=True)
    assert [(f.artist, f.confident) for f in found] == [("Beto", True), ("Otro", False)]
    assert len(asked) == 3


def test_sin_resultados(monkeypatch):
    lrclib(monkeypatch)
    assert lyrics.candidates("Nada", "Nadie", None, 100) == []
    assert lyrics.search("Nada", "Nadie", None, 100, loose=True) is None
