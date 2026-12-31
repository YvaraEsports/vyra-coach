"""Bildschirmübertragungen aus TeamSpeak 6 anschauen.

Der Server vermittelt nur (Befehle joinstreamrequest / streamsignaling); das Bild kommt per WebRTC direkt vom PC der
Person, die überträgt. TeamSpeak hat dieses Verfahren nicht veröffentlicht – ändert TeamSpeak es, sagt Yvara AI
ehrlich, dass kein Bild kommt. TeamSpeak-3-Server kennen keine Übertragungen.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass

import numpy as np

from .client import TeamSpeakError, _int

log = logging.getLogger(__name__)

WIDTH = 1280
EVERY_S = 0.5     # höchstens 2 Bilder pro Sekunde umrechnen, mehr braucht die Analyse nicht
MAX_LINE = 9150   # längere Befehle verwirft der Server ohne Meldung

ACTIVE: "StreamWatch | None" = None  # für vision.feeds: die laufende Verbindung


@dataclass
class StreamInfo:
    id: str
    clid: int
    name: str = ""


def available() -> bool:
    try:
        import aiortc  # noqa: F401

        return True
    except ImportError:
        return False


class StreamWatch:
    def __init__(self, client, stun: str = "") -> None:
        self.client = client
        self.stun = stun
        self.streams: dict[str, StreamInfo] = {}
        self.watching: StreamInfo | None = None
        self.error = ""
        self.person = ""          # wem zugeschaut wird (auch, wenn die Übertragung neu startet)
        self._asked: set[int] = set()
        self._pc = None
        self._answer: asyncio.Future | None = None
        self._early: list[dict] = []
        self._tasks: set[asyncio.Task] = set()
        self._frame: np.ndarray | None = None
        self._ts = 0.0

    @property
    def supported(self) -> bool:
        return "STREAM_P2P" in str(self.client.server.get("virtualserver_capability_extensions", ""))

    # ------------------------------------------------------------ Wer überträgt gerade?
    def _spawn(self, coro) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._done)

    def _done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception():
            log.warning("TeamSpeak-Übertragung: %s", task.exception())

    def members_changed(self) -> None:
        """Wer schon vor Yvara AI übertragen hat, wird nicht angekündigt – deshalb einmal nachfragen."""
        if not self.supported:
            return
        live = {m.clid for m in self.client.members.values() if m.streaming}
        for clid in live - self._asked:
            self._spawn(self._ask(clid))
        self._asked = live
        for sid, s in list(self.streams.items()):
            if s.clid not in self.client.members:
                self._gone(sid)

    async def _ask(self, clid: int) -> None:
        try:
            await self.client.command("requeststreaminfo", clid=clid)
        except TeamSpeakError as e:
            log.debug("Übertragung von %s nicht abfragbar: %s", clid, e)

    def notify(self, name: str, rows: list[dict]) -> None:
        p = rows[0]
        sid = p.get("id", "")
        if name in ("notifystreamstarted", "notifystreaminfo"):
            for r in rows:
                if r.get("id") and _int(r.get("clid")) != self.client.clid:
                    s = self.streams[r["id"]] = StreamInfo(r["id"], _int(r.get("clid")), r.get("name", ""))
                    if name == "notifystreamstarted" and self.person and self._pc is None and self._who(s) == self.person:
                        self._spawn(self.watch(self.person))
        elif name == "notifystreamstopped":
            self._gone(sid)
        elif self.watching is None or sid != self.watching.id or _int(p.get("clid")) != self.watching.clid:
            return  # nur Nachrichten der Person, deren Übertragung angefragt ist
        elif name == "notifyrespondjoinstreamrequest" and self._answer and not self._answer.done():
            self._answer.set_result(p)
        elif name == "notifystreamsignaling":
            try:
                msg = json.loads(p.get("json", ""))
            except ValueError:
                return
            if isinstance(msg, dict) and msg.get("cmd") == "iceCandidate" and isinstance(msg.get("args"), dict):
                if self._pc is None:
                    if len(self._early) < 64:
                        self._early.append(msg["args"])
                else:
                    self._spawn(self._candidate(msg["args"]))

    def _who(self, s: StreamInfo) -> str:
        m = self.client.members.get(s.clid)
        return m.name if m else ""

    def list(self) -> list[dict]:
        return [{"person": self._who(s), "name": s.name, "watching": bool(self._pc and self.watching and self.watching.id == s.id)}
                for s in self.streams.values() if self._who(s)]

    def _gone(self, sid: str) -> None:
        self.streams.pop(sid, None)
        if self.watching and self.watching.id == sid:
            self.error = "die Übertragung wurde beendet"
            self._spawn(self._close(tell=False))

    # ------------------------------------------------------------ Zuschauen
    async def watch(self, person: str = "") -> StreamInfo:
        """Übertragung einer Person anschauen (leer = die einzige bzw. neueste)."""
        if not self.supported:
            raise TeamSpeakError("Dieser Server kann keine Bildschirmübertragung (das geht nur auf TeamSpeak-6-Servern)")
        if not available():
            raise TeamSpeakError("Das Zusatzpaket „aiortc“ fehlt – Yvara AI einmal neu starten bzw. install_windows.bat ausführen")
        await self._close()
        found = [s for s in self.streams.values() if not person or self._who(s).lower() == person.lower()]
        if not found:
            raise TeamSpeakError(f"{person or 'Hier'} überträgt gerade {'nichts' if person else 'niemand'} in TeamSpeak")
        s = found[-1]
        self.watching, self.error, self.person = s, "", self._who(s)
        self._early = []
        self._answer = asyncio.get_running_loop().create_future()
        try:
            await self.client.command("joinstreamrequest", id=s.id, clid=s.clid, msg="", is_remove=0)
            log.info("Bitte %s um die Bildschirmübertragung …", self.person)
            got = await asyncio.wait_for(self._answer, 60)  # die Person muss evtl. erst auf „Erlauben“ klicken
            if got.get("decision") != "1":
                raise TeamSpeakError(f"{self.person} hat das Zuschauen abgelehnt")
            await self._connect(s, got.get("offer", ""))
        except BaseException as e:
            self.error = "keine Antwort auf die Anfrage" if isinstance(e, asyncio.TimeoutError) else str(e)
            if self.watching is s:
                await self._close()
            if isinstance(e, asyncio.TimeoutError):
                raise TeamSpeakError(f"{self.person or person} hat auf die Anfrage nicht geantwortet") from e
            raise
        return s

    async def _connect(self, s: StreamInfo, offer: str) -> None:
        from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription

        # ohne Angabe würde aiortc ungefragt einen Google-Server benutzen
        servers = [RTCIceServer(urls=f"stun:{self.stun}")] if self.stun else []
        pc = RTCPeerConnection(RTCConfiguration(iceServers=servers))

        @pc.on("track")
        def on_track(track) -> None:
            self._spawn(self._pictures(track) if track.kind == "video" else self._drain(track))

        @pc.on("connectionstatechange")
        async def on_state() -> None:
            log.info("TeamSpeak-Übertragung: %s", pc.connectionState)
            if pc.connectionState == "failed" and self._pc is pc:
                self.error = ("keine direkte Verbindung zum PC der Person" + ("" if self.stun else
                              " (in den TeamSpeak-Einstellungen einen STUN-Server eintragen hilft oft)"))
                await self._close()

        self._pc = pc
        try:
            await pc.setRemoteDescription(RTCSessionDescription(sdp=offer, type="offer"))
            await pc.setLocalDescription(await pc.createAnswer())
        except Exception as e:
            raise TeamSpeakError(f"Bildformat der Übertragung wird nicht unterstützt ({e})") from e
        if self.watching is not s:
            return
        for c in self._early:
            await self._candidate(c)
        text = json.dumps({"cmd": "answer", "args": {"answer": pc.localDescription.sdp}}, separators=(",", ":"))
        await self.client.command("streamsignaling", id=s.id, clid=s.clid, json=text)

    async def _candidate(self, c: dict) -> None:
        from aiortc.sdp import candidate_from_sdp

        line = str(c.get("sdp") or "")
        if not line or self._pc is None:
            return
        try:
            cand = candidate_from_sdp(line.removeprefix("a=").removeprefix("candidate:"))
            cand.sdpMid, cand.sdpMLineIndex = c.get("mid"), c.get("mLine")
            await self._pc.addIceCandidate(cand)
        except Exception as e:  # z. B. TCP-Kandidaten, die aiortc nicht kennt
            log.debug("Verbindungsweg übersprungen: %s", e)

    async def _drain(self, track) -> None:
        from aiortc.mediastreams import MediaStreamError

        try:
            while True:
                await track.recv()
        except MediaStreamError:
            pass

    async def _pictures(self, track) -> None:
        from aiortc.mediastreams import MediaStreamError

        try:
            while True:
                frame = await track.recv()
                if time.time() - self._ts < EVERY_S:
                    continue
                if self._frame is None:
                    log.info("TeamSpeak-Übertragung: Bild kommt an (%dx%d)", frame.width, frame.height)
                self._frame, self._ts = await asyncio.to_thread(_to_bgr, frame), time.time()
        except MediaStreamError:
            pass

    def latest(self) -> np.ndarray | None:
        # Ein stehendes Bild schickt TeamSpeak evtl. nur selten neu, deshalb großzügig
        return self._frame if self._pc is not None and time.time() - self._ts < 30 else None

    async def stop(self) -> None:
        self.person = ""
        await self._close()

    async def _close(self, tell: bool = True) -> None:
        s, pc, self.watching, self._pc, self._frame, self._ts = self.watching, self._pc, None, None, None, 0.0
        if self._answer and not self._answer.done():
            self._answer.cancel()
        self._answer = None
        if pc is not None:
            await pc.close()
        if s is not None and tell and self.client.connected:
            try:
                await self.client.command("joinstreamrequest", id=s.id, clid=s.clid, msg="", is_remove=1)
            except TeamSpeakError:
                pass


def _to_bgr(frame) -> np.ndarray:
    w = min(WIDTH, frame.width)
    return frame.reformat(width=w, height=max(2, round(frame.height * w / frame.width) // 2 * 2)).to_ndarray(format="bgr24")


class TeamSpeakFeed:
    """Bildquelle für vision.feeds: die Übertragung, der Yvara AI in TeamSpeak gerade zuschaut."""

    def __init__(self, spec) -> None:
        self.spec = spec

    @property
    def error(self) -> str:
        return ACTIVE.error if ACTIVE else "nicht mit TeamSpeak verbunden"

    def latest(self) -> np.ndarray | None:
        return ACTIVE.latest() if ACTIVE else None

    def close(self) -> None:
        pass
