"""Wissens-Abgleich zwischen zwei Geräten (z. B. MacBook und Gaming-PC) auf Knopfdruck.

Beide Geräte lernen für sich. Ein Druck auf „🔄 Wissen abgleichen“ tauscht das Gelernte in beide Richtungen:
Taktiken, Lektionen, Playbooks, Callouts, Spieler-Beobachtungen und Lernverlauf (data/library/library.db).
Chats, Gedächtnis, Einstellungen, Tokens und Stimmen bleiben auf dem jeweiligen Gerät.

Nur im Heimnetz, nur mit Kopplungs-Code (derselbe wie beim Bild/Ton-Sync), nur wenn eingeschaltet.
Beim ersten Abgleich merken sich beide Geräte gegenseitig – danach geht der Knopf auf beiden Seiten.

Protokoll (TCP, Standard-Port 9101): Anfrage-Zeile JSON {"hello":"yvara-wissen","v":1,"code":…}, Antwort-Zeile
{"ok":true}; dann schickt der Anfragende sein Paket ([4 Byte Länge][JSON]) und bekommt das des anderen zurück.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
import struct
import time

from .config import save_user_value
from .study.merge import export_bundle, merge_bundle
from .sync import LOCK_S, MAX_FAILS, pair_code, private_peer

log = logging.getLogger(__name__)
PORT = 9101
VERSION = 1
MAX_BUNDLE = 128 * 1024 * 1024
TIMEOUT = 120
ERRORS = {
    "code": "Falscher Kopplungs-Code – er steht auf dem anderen Gerät unter 🔗 Sync",
    "locked": "Zu viele falsche Codes – in 15 Minuten nochmal versuchen",
    "version": "Die Geräte haben verschiedene Versionen – bitte beide aktualisieren",
}


class SyncError(Exception):
    """Fehler mit verständlichem Text für die Oberfläche."""


async def _send_bundle(writer: asyncio.StreamWriter, bundle: dict) -> None:
    data = await asyncio.to_thread(lambda: json.dumps(bundle, ensure_ascii=False).encode("utf-8"))
    writer.write(struct.pack(">I", len(data)) + data)
    await asyncio.wait_for(writer.drain(), TIMEOUT)


async def _read_bundle(reader: asyncio.StreamReader) -> dict:
    n = struct.unpack(">I", await asyncio.wait_for(reader.readexactly(4), TIMEOUT))[0]
    if n > MAX_BUNDLE:
        raise ValueError("Paket zu groß")
    data = await asyncio.wait_for(reader.readexactly(n), TIMEOUT)
    return await asyncio.to_thread(json.loads, data)


class KnowledgeSync:
    def __init__(self, cfg, library_fn, active_source_fn=lambda: None, code: str | None = None) -> None:
        self.cfg = cfg
        self._library = library_fn
        self._active_source = active_source_fn  # Quelle, die gerade geschaut wird (noch nicht fertig)
        self._code = code
        self._server: asyncio.base_events.Server | None = None
        self._fails: dict[str, list[float]] = {}
        self.busy = False
        self.error = ""
        self.last: dict | None = None  # letzter Abgleich seit dem Start

    # --------------------------------------------------------- Einstellungen
    def c(self, key: str, default=None):
        return self.cfg.get_path(f"knowledge_sync.{key}", default)

    def _save(self, key: str, value) -> None:
        if self.c(key) != value:
            save_user_value(self.cfg, f"knowledge_sync.{key}", value)

    @property
    def port(self) -> int:
        return int(self.c("port", PORT) or PORT)

    @property
    def code(self) -> str:
        if not self._code:
            self._code = pair_code()
        return self._code

    @property
    def paired(self) -> bool:
        return bool(self.c("host") and self.c("code"))

    def status(self) -> dict:
        on = bool(self.c("enabled", False))
        return {"enabled": on, "listening": self._server is not None, "port": self.port, "code": self.code if on else "",
                "host": self.c("host", "") or "", "peer_code": self.c("code", "") or "", "paired": self.paired,
                "busy": self.busy, "error": self.error,
                "last": self.last, "last_ts": self.c("last_ts", 0) or 0}

    async def configure(self, enabled: bool | None = None, host: str | None = None, code: str | None = None) -> None:
        """Einstellungen aus der App übernehmen (ohne Neustart)."""
        host = None if host is None else host.strip()
        code = None if code is None else code.strip()
        if host and not private_peer(host):
            raise SyncError("Nur Adressen im Heimnetz (z. B. 192.168.178.40)")
        if code and not re.fullmatch(r"[0-9]{6}", code):
            raise SyncError("Der Kopplungs-Code hat 6 Ziffern")
        for k, v in (("enabled", enabled), ("host", host), ("code", code)):
            if v is not None:
                self._save(k, v)
        if enabled is not None:
            await (self.start() if enabled else self.stop())

    # ------------------------------------------------------------- Empfang
    async def start(self) -> None:
        """Auf das andere Gerät warten – nur wenn der Abgleich eingeschaltet ist."""
        if self._server or not self.c("enabled", False):
            return
        try:
            self._server = await asyncio.start_server(self._handle, "0.0.0.0", self.port)
            self.error = ""
            log.info("🔄 Wissens-Abgleich bereit auf Port %s", self.port)
        except OSError as e:
            self.error = f"Port {self.port} ist belegt – läuft Yvara AI doppelt?"
            log.error("Wissens-Abgleich konnte nicht starten: %s", e)

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            self._server = None

    def _locked(self, peer: str) -> bool:
        self._fails[peer] = [t for t in self._fails.get(peer, []) if time.time() - t < LOCK_S]
        return len(self._fails[peer]) >= MAX_FAILS

    def _check(self, peer: str, hello) -> str:
        """Fehler-Kürzel oder leer, wenn das andere Gerät abgleichen darf."""
        if self._locked(peer):
            return "locked"
        if not isinstance(hello, dict) or hello.get("hello") != "yvara-wissen" \
                or not hmac.compare_digest(str(hello.get("code", "")).encode(), self.code.encode()):
            self._fails[peer].append(time.time())
            return "code"
        return "" if hello.get("v") == VERSION else "version"

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = (writer.get_extra_info("peername") or ("?",))[0]
        try:
            if not private_peer(peer):
                log.warning("Wissens-Abgleich: Verbindung von %s abgelehnt (nicht im Heimnetz)", peer)
                return
            hello = json.loads(await asyncio.wait_for(reader.readline(), 5) or b"{}")
            err = self._check(peer, hello)
            writer.write(json.dumps({"ok": not err, "error": err}).encode() + b"\n")
            await writer.drain()
            if err:
                log.warning("Wissens-Abgleich von %s abgelehnt (%s)", peer, err)
                return
            theirs = await _read_bundle(reader)
            lib = self._library()
            mine = export_bundle(lib, self._active_source())
            stats = merge_bundle(lib, theirs)
            await _send_bundle(writer, {**mine, "stats": stats})
            code = str(hello.get("my_code") or "")
            if re.fullmatch(r"[0-9]{6}", code):  # anderes Gerät merken: Knopf geht dann auch von hier
                self._save("host", peer)
                self._save("code", code)
            self._done(peer, stats, None)
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError):
            log.warning("Wissens-Abgleich mit %s abgebrochen (Verbindung verloren)", peer)
        except Exception as e:
            log.warning("Wissens-Abgleich mit %s fehlgeschlagen: %s", peer, e)
        finally:
            writer.close()

    # --------------------------------------------------------------- Knopf
    async def sync(self) -> dict:
        """Jetzt mit dem gekoppelten Gerät abgleichen. {'got': …neu hier, 'sent': …neu dort}"""
        if self.busy:
            raise SyncError("Der Abgleich läuft schon")
        if not self.paired:
            raise SyncError("Erst das andere Gerät eintragen (🔗 Sync → Gelerntes Wissen abgleichen)")
        self.busy = True
        try:
            return await self._sync(str(self.c("host")))
        except (OSError, asyncio.IncompleteReadError, asyncio.TimeoutError, ValueError) as e:
            log.warning("Wissens-Abgleich: %s", e or type(e).__name__)
            raise SyncError("Der Abgleich wurde unterbrochen. Es ist nichts verloren – einfach nochmal drücken.") from e
        finally:
            self.busy = False

    async def _sync(self, host: str) -> dict:
        if not private_peer(host):
            raise SyncError("Nur Adressen im Heimnetz (z. B. 192.168.178.40)")
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, self.port), 6)
        except (OSError, asyncio.TimeoutError) as e:
            raise SyncError(f"Das andere Gerät ({host}) ist nicht erreichbar. Ist es an, läuft Yvara AI dort, ist der "
                            "Abgleich dort eingeschaltet und stimmt die Adresse noch?") from e
        try:
            hello = {"hello": "yvara-wissen", "v": VERSION, "code": str(self.c("code"))}
            if self._server:
                hello["my_code"] = self.code
            writer.write(json.dumps(hello).encode() + b"\n")
            await writer.drain()
            answer = json.loads(await asyncio.wait_for(reader.readline(), 10) or b"{}")
            if not isinstance(answer, dict) or not answer.get("ok"):
                err = answer.get("error") if isinstance(answer, dict) else ""
                raise SyncError(ERRORS.get(str(err), "Das andere Gerät hat den Abgleich abgelehnt"))
            await _send_bundle(writer, export_bundle(self._library(), self._active_source()))
            theirs = await _read_bundle(reader)
            got = merge_bundle(self._library(), theirs)
            sent = theirs.get("stats")
            return self._done(host, got, sent if isinstance(sent, dict) else {})
        finally:
            writer.close()

    def _done(self, peer: str, got: dict, sent: dict | None) -> dict:
        self.last = {"ts": time.time(), "peer": peer, "got": got, "sent": sent}
        self._save("last_ts", self.last["ts"])
        log.info("🔄 Wissen abgeglichen mit %s: %s neue Lektionen, %s neue Taktiken hier", peer, got["lessons"], got["ideas"])
        return self.last
