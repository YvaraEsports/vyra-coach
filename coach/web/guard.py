"""Schutz der lokalen Oberfläche gegen fremde Webseiten (CSRF) und DNS-Rebinding."""
from __future__ import annotations

import logging

from aiohttp import web

log = logging.getLogger(__name__)

LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]")


def _host_name(host: str | None) -> str:
    h = (host or "").strip().lower()
    if h.startswith("["):
        return h.split("]", 1)[0] + "]"
    return h.rsplit(":", 1)[0] if h.count(":") == 1 else h


def _origin_netloc(origin: str) -> str:
    import urllib.parse

    try:
        return urllib.parse.urlsplit(origin).netloc.lower()
    except ValueError:
        return "?"


def browser_request_ok(method: str, path: str, host: str | None, origin: str | None, fetch_site: str | None,
                       lan_paths: tuple[str, ...] = ()) -> bool:
    """Schutz gegen fremde Webseiten (CSRF) und DNS-Rebinding.

    Eine Webseite im Browser läuft auf demselben PC und kann deshalb Anfragen an 127.0.0.1 schicken. Darum:
    - Host muss 127.0.0.1/localhost sein (eine umgebogene Fremd-Domain wird abgewiesen) – außer für die
      Overlay-Pfade, die OBS im Heimnetz per LAN-IP aufruft.
    - Ändernde Anfragen (POST/DELETE …) nur von der eigenen Oberfläche: Origin (falls gesendet) muss genau diese Oberfläche sein,
      und der Browser darf sie nicht als „cross-site“ markiert haben.
    """
    safe = method in ("GET", "HEAD", "OPTIONS")
    if _host_name(host) not in LOCAL_HOSTS and not (safe and lan_paths and path.startswith(lan_paths)):
        return False
    if safe:
        return True
    if origin and origin != "null" and _origin_netloc(origin) != (host or "").strip().lower():
        return False  # andere Seite oder anderer Port (z. B. fremder Dienst auf localhost)
    if origin == "null" or (fetch_site or "").lower() == "cross-site":
        return False
    return True




@web.middleware
async def local_only(request, handler):
    """Middleware für Oberflächen ohne LAN-Freigabe (z. B. Sync-Sender)."""
    h = request.headers
    if not browser_request_ok(request.method, request.path, request.host, h.get("Origin"), h.get("Sec-Fetch-Site")):
        log.warning("🔒 Sicherheit: fremde Anfrage abgewiesen (%s %s, Host %s, Origin %s)", request.method,
                    request.path, request.host, h.get("Origin"))
        raise web.HTTPForbidden(text="Anfrage von fremder Webseite abgewiesen")
    return await handler(request)
