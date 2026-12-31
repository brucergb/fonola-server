"""Red con conexiones perdidas: lo atorado no detiene a lo demás."""

from fonola_server import net


def test_espera_corta_para_conectar_y_una_sola_sesion():
    assert net.TIMEOUT[0] <= 5
    s = net._session()
    assert net._session() is s
    r = s.get_adapter("https://x").max_retries
    assert r.connect >= 5


def test_el_saludo_seguro_tiene_su_propia_espera(monkeypatch):
    class S:
        espera = None

        def settimeout(self, x):
            self.espera = x

    monkeypatch.setattr(net.HTTPSConnection, "_new_conn", lambda self: S())
    assert net._Conexion("x")._new_conn().espera == net.TLS_TIMEOUT > net.TIMEOUT[0]
    a = net._session().get_adapter("https://x")
    pool = a.get_connection_with_tls_context(net.requests.Request("GET", "https://x/").prepare(), True, proxies={})
    assert pool.ConnectionCls is net._Conexion
