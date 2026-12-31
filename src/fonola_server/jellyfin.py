"""Avisarle a Jellyfin que la biblioteca cambió (opcional: `[jellyfin] url` y `api_key`)."""

from __future__ import annotations

from fonola_server import net
from fonola_server.config import Config


def refresh(cfg: Config) -> str | None:
    if not cfg.jellyfin_url or not cfg.jellyfin_api_key:
        return None
    r = net.request(
        "POST",
        cfg.jellyfin_url.rstrip("/") + "/Library/Refresh",
        headers={"Authorization": f'MediaBrowser Token="{cfg.jellyfin_api_key}"'},
    )
    return "ok" if r.status_code in (200, 204) else f"HTTP {r.status_code}"
