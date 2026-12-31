"""HTTP compartido: User-Agent identificable, reintentos y rate-limit por servicio."""

from __future__ import annotations

import contextlib
import threading
import time
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPSConnection
from urllib3.util.retry import Retry

from fonola_server import __version__


class RateLimiter:
    """Garantiza un intervalo mínimo entre peticiones, compartido entre hilos."""

    def __init__(self, interval: float):
        self.interval = interval
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            delay = self._next - now
            self._next = max(now, self._next) + self.interval
        if delay > 0:
            time.sleep(delay)

    def slow_down(self, pause: float, max_interval: float = 2.0) -> None:
        """Tras un 429: duplica el intervalo y frena a todos los hilos `pause` segundos."""
        with self._lock:
            self.interval = min(self.interval * 2, max_interval)
            self._next = max(self._next, time.monotonic() + pause)


def slow_down(host: str, pause: float = 30.0) -> None:
    limiter = _LIMITS.get(host)
    if limiter:
        limiter.slow_down(pause)


# MusicBrainz: 1 req/s; Discogs autenticado: 60 req/min; AcoustID: 3 req/s
_LIMITS = {
    "musicbrainz.org": RateLimiter(1.05),
    "api.discogs.com": RateLimiter(1.0),
    "api.acoustid.org": RateLimiter(0.34),
    "itunes.apple.com": RateLimiter(3.0),   # ~20 req/min
    "api.deezer.com": RateLimiter(0.2),     # 50 req/5 s
    "lrclib.net": RateLimiter(0.25),        # sin límite publicado; responde 429 si se satura
    "www.lololyrics.com": RateLimiter(2.0), # sitio pequeño sin API: una página cada 2 s
}

# (conectar, leer): una conexión perdida no contesta nunca, así que se suelta pronto; ya conectado sí se espera
TIMEOUT = (4, 20)
# el saludo TLS va aparte: MusicBrainz y Cover Art Archive tardan de 2 a 8 s en cada conexión nueva (medido el
# 2026-12-23) y cortarlo con la espera de conectar lo hacía fallar siempre
TLS_TIMEOUT = 20


class _Conexion(HTTPSConnection):
    def _new_conn(self):
        s = super()._new_conn()
        s.settimeout(TLS_TIMEOUT)
        return s


class _Adaptador(HTTPAdapter):
    def get_connection_with_tls_context(self, *a, **kw):
        pool = super().get_connection_with_tls_context(*a, **kw)
        if pool.scheme == "https":
            pool.ConnectionCls = _Conexion
        return pool


_shared: requests.Session | None = None
_shared_lock = threading.Lock()
_user_agent = f"fonola_server/{__version__}"


def set_contact(contact: str) -> None:
    global _user_agent
    if contact:
        _user_agent = f"fonola_server/{__version__} ( {contact} )"


def _session() -> requests.Session:
    """Una para todos los hilos: reutiliza las conexiones que ya entraron en vez de arriesgar otra nueva por hilo."""
    global _shared
    with _shared_lock:
        s = _shared
        if s is not None:
            s.headers["User-Agent"] = _user_agent
            return s
        s = requests.Session()
        retry = Retry(
            # conectar es barato de repetir: la red de casa pierde ráfagas de conexiones nuevas (20-40 % medido el
            # 2026-12-23) y la siguiente suele entrar al momento
            total=8,
            connect=8,
            read=3,
            status=4,
            other=2,
            backoff_factor=0.4,
            backoff_max=4,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=None,
            respect_retry_after_header=True,
            raise_on_status=False,
        )
        adapter = _Adaptador(max_retries=retry, pool_connections=20, pool_maxsize=8)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        s.headers["User-Agent"] = _user_agent
        _shared = s
        return s


def request(method: str, url: str, **kw) -> requests.Response:
    limiter = _LIMITS.get(urlparse(url).hostname or "")
    if limiter:
        limiter.wait()
    kw.setdefault("timeout", TIMEOUT)
    return _session().request(method, url, **kw)


def preparar(url: str) -> None:
    """Abre ya la conexión con un servicio lento, en segundo plano, para que esté lista cuando haga falta."""
    def abrir() -> None:
        with contextlib.suppress(requests.RequestException):
            request("HEAD", url)
    threading.Thread(target=abrir, daemon=True).start()


def get_json(url: str, **kw):
    r = request("GET", url, **kw)
    r.raise_for_status()
    return r.json()


def get_bytes(url: str, **kw) -> bytes | None:
    r = request("GET", url, **kw)
    if r.status_code != 200 or not r.content:
        return None
    return r.content
