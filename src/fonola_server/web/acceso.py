"""La contraseña del servidor , para cuando no basta con «solo se llega desde mi red».

Es «Basic»: el navegador la pregunta solo y Fonola la manda en cada petición; el usuario puede ser cualquiera. Va en
claro si la conexión no es https. `abierta` dice qué rutas no la piden.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hmac
from collections.abc import Callable

from starlette.responses import JSONResponse

MINIMO = 12
PIDE = {"WWW-Authenticate": 'Basic realm="Fonola", charset="UTF-8"'}


def proteger(app, clave: str, root_path: str = "", abierta: Callable[[str], bool] = lambda _: False) -> None:
    """Pone la contraseña a toda la aplicación; vacía = no se pide. Una corta no arranca: mejor saberlo ahí."""
    if not clave:
        return
    if len(clave) < MINIMO:
        raise SystemExit(f"La contraseña del servidor necesita al menos {MINIMO} caracteres (o quítala para no pedirla)")
    app.add_middleware(Acceso, clave=clave, root_path=root_path, abierta=abierta)


def clave_de(encabezado: str) -> str:
    """La contraseña de un `Authorization: Basic …`; vacía si no trae o no se entiende."""
    tipo, _, valor = encabezado.partition(" ")
    if tipo.lower() != "basic":
        return ""
    try:
        return base64.b64decode(valor.strip(), validate=True).decode().partition(":")[2]
    except (binascii.Error, UnicodeDecodeError):
        return ""


class Acceso:
    """Middleware ASGI (y no `BaseHTTPMiddleware`, que estorba a los eventos en vivo y al audio por partes)."""

    def __init__(self, app, clave: str, root_path: str, abierta: Callable[[str], bool]) -> None:
        self.app = app
        self.clave = clave.encode()
        self.abierta = abierta
        self.root = root_path.rstrip("/")

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "lifespan" or self.abierta(scope["path"].removeprefix(self.root)) or self._entra(scope):
            await self.app(scope, receive, send)
            return
        if self._dice(scope):
            await asyncio.sleep(0.5)        # probar contraseñas una tras otra sale lento
        await JSONResponse({"detail": "El servidor pide su contraseña (Ajustes → Servidor)"}, 401, PIDE)(scope, receive, send)

    @staticmethod
    def _dice(scope) -> str:
        return next((v.decode("latin-1") for k, v in scope["headers"] if k == b"authorization"), "")

    def _entra(self, scope) -> bool:
        return hmac.compare_digest(clave_de(self._dice(scope)).encode(), self.clave)
