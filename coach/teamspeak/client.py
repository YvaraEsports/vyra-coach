"""Kleiner TeamSpeak-Client (TeamSpeak 3 ab Server 3.1 und TeamSpeak 6): verbinden, Befehle, Teilnehmer, Sprache.

Läuft komplett in asyncio, ohne TeamSpeak-Programm und ohne fremde Programme.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import re
import secrets
import socket
import struct
import time
from dataclasses import dataclass, field

from . import quicklz
from .crypto import CryptoError, Identity, Session, eax_decrypt, eax_encrypt, solve_puzzle, temp_key

log = logging.getLogger(__name__)

VOICE, WHISPER, COMMAND, COMMAND_LOW, PING, PONG, ACK, ACK_LOW, INIT1 = range(9)
F_FRAGMENT, F_NEWPROTO, F_COMPRESSED, F_PLAIN = 0x10, 0x20, 0x40, 0x80
MAX_DATA = 487
CODEC_VOICE, CODEC_MUSIC = 4, 5  # beide Opus
TIMEOUT_S = 30.0
MAX_WAITING = 1024  # höchstens so viele Pakete außer der Reihe merken

# TeamSpeak-Server lassen nur bekannte Client-Versionen herein. Diese Kennung nutzen auch andere freie TeamSpeak-Bots.
CLIENT_VERSION = ("3.?.? [Build: 5680278000]", "Windows",
                  "DX5NIYLvfJEUjuIbCidnoeozxIDRRkpq3I9vVMBmE9L2qnekOoBzSenkzsg2lC9CMv8K5hkEzhr2TYUYSwUXCg==")
INIT_VERSION = 1566914096
MSG_CLIENT, MSG_CHANNEL, MSG_SERVER = 1, 2, 3


ERRORS = {
    513: "Der Name ist auf dem Server schon vergeben", 519: "Der Server verlangt eine höhere Sicherheitsstufe",
    521: "Zu viele Verbindungen von diesem Anschluss", 522: "Der Server verlangt eine neuere TeamSpeak-Version",
    777: "Der Channel ist voll", 781: "Das Channel-Passwort ist falsch", 1027: "Der Server ist voll",
    1028: "Das Server-Passwort ist falsch", 1033: "Der Server ist gerade gestoppt",
    2568: "Yvara AI fehlt dafür auf dem Server die Berechtigung", 3329: "Yvara AI ist auf diesem Server gebannt",
    5635: "Die Übertragung gibt es nicht mehr",
}


class TeamSpeakError(Exception):
    def __init__(self, text: str, code: int = 0) -> None:
        super().__init__(text)
        self.code = code


# ---------------------------------------------------------------- Befehlstext
_ESC = {"\\": "\\\\", "/": "\\/", " ": "\\s", "|": "\\p", "\a": "\\a", "\b": "\\b", "\f": "\\f", "\n": "\\n",
        "\r": "\\r", "\t": "\\t", "\v": "\\v"}
_ESC_TABLE = str.maketrans(_ESC)
_UNESC = {v[1]: k for k, v in _ESC.items()}


def escape(text) -> str:
    return str(text).replace("\0", "").translate(_ESC_TABLE)


def unescape(text: str) -> str:
    return re.sub(r"\\(.)", lambda m: _UNESC.get(m[1], m[0]), text, flags=re.S)


def build(name: str, /, *rows: dict, **params) -> str:
    """build("clientmove", clid=1, cid=2) -> „clientmove clid=1 cid=2“. Mehrere dicts werden mit | getrennt."""
    parts = [" ".join(f"{k}={escape(v)}" for k, v in r.items()) for r in (rows or (params,))]
    return f"{name} {'|'.join(parts)}".strip()


def parse(line: str) -> tuple[str, list[dict]]:
    """„notify… a=1 b=2|b=3“ -> (Name, [{a:1,b:2},{a:1,b:3}]). Fehlende Felder gelten vom ersten Eintrag weiter."""
    head, _, rest = line.strip("\0\r\n ").partition(" ")
    if "=" in head or "|" in head:
        head, rest = "", line
    rows: list[dict] = []
    for part in rest.split("|"):
        row = dict(rows[0]) if rows else {}
        for word in part.split(" "):
            if word:
                k, _, v = word.partition("=")
                row[k] = unescape(v)
        rows.append(row)
    return head, rows


def pw_hash(password: str) -> str:
    return base64.b64encode(hashlib.sha1(password.encode()).digest()).decode() if password else ""


def _int(v, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


@dataclass
class Member:
    clid: int
    name: str = ""
    uid: str = ""
    cid: int = 0
    query: bool = False      # ServerQuery-Verbindung, kein echter Teilnehmer
    streaming: bool = False  # TeamSpeak 6: überträgt gerade Bildschirm/Kamera
    talker: bool = False     # darf trotz „Talk Power“-Sperre reden
    talk_power: int = 0


@dataclass
class Channel:
    cid: int
    name: str = ""
    parent: int = 0
    talk_power: int = 0


@dataclass
class _Sent:
    raw: bytes
    first: float
    last: float
    wait: float = 0.5


@dataclass
class _Lane:
    """Eingehende Befehle: der Server darf Pakete vertauscht oder doppelt schicken."""
    next: int = 0
    waiting: dict[int, tuple[int, bytes]] = field(default_factory=dict)
    parts: list[bytes] | None = None
    flags: int = 0


class TeamSpeakClient(asyncio.DatagramProtocol):
    def __init__(self, identity: Identity, nickname: str = "Yvara AI") -> None:
        self.identity, self.nickname = identity, nickname
        self.clid = 0
        self.server: dict = {}
        self.members: dict[int, Member] = {}
        self.channels: dict[int, Channel] = {}
        self.connected = False
        self.close_reason = ""
        # Rückrufe (werden in der asyncio-Schleife aufgerufen)
        self.on_voice = None    # (clid, codec, daten) – leere Daten = hat aufgehört zu reden
        self.on_text = None     # (art, member, text)
        self.on_change = None   # () – Teilnehmer/Channel haben sich geändert
        self.on_notify = None   # (name, zeilen) – alles Übrige (z. B. Streams)
        self.on_closed = None   # (grund)
        self._password = self._channel = self._channel_password = ""
        self._reset()

    def _reset(self) -> None:
        self.session = Session()
        self._transport = None
        self._out = [0] * 9
        self._out[COMMAND] = 1  # Befehl 0 steckt schon im Verbindungs-Rätsel
        self._in_last = [0] * 9
        self._lanes = {COMMAND: _Lane(), COMMAND_LOW: _Lane()}
        self._unacked: dict[tuple[int, int], _Sent] = {}
        self._init: _Sent | None = None
        self._init_step = 0
        self._alpha = b""
        self._heard = time.monotonic()
        self._calls: dict[int, tuple[asyncio.Future, list]] = {}
        self._call_no = 0
        self._rows: list[dict] = []
        self._ready: asyncio.Future | None = None
        self._timer: asyncio.Task | None = None
        self._voice_seq: dict[int, int] = {}
        self._tokens, self._token_ts = 5.0, time.monotonic()
        self.members.clear()
        self.channels.clear()
        self.clid, self.connected, self.close_reason = 0, False, ""

    # ------------------------------------------------------------ Verbindung
    async def connect(self, host: str, port: int = 9987, password: str = "", channel: str = "",
                      channel_password: str = "", timeout: float = 15.0) -> None:
        self._reset()
        self._password, self._channel, self._channel_password = password, channel, channel_password
        loop = asyncio.get_running_loop()
        self._ready = loop.create_future()
        try:
            info = await loop.getaddrinfo(host, port, type=socket.SOCK_DGRAM)
            await loop.create_datagram_endpoint(lambda: self, remote_addr=info[0][4][:2])
        except OSError as e:
            raise TeamSpeakError(f"Server „{host}“ nicht gefunden ({e})") from e
        self._send_init(struct.pack(">IBI", INIT_VERSION, 0, int(time.time())) + secrets.token_bytes(4) + bytes(8))
        self._timer = loop.create_task(self._tick())
        try:
            await asyncio.wait_for(asyncio.shield(self._ready), timeout)
        except asyncio.TimeoutError as e:
            self._shutdown("keine Antwort")
            raise TeamSpeakError("Der TeamSpeak-Server antwortet nicht (Adresse/Port falsch oder Server aus?)") from e
        except BaseException:
            self._shutdown(self.close_reason or "Verbindung fehlgeschlagen")
            raise

    async def disconnect(self, message: str = "") -> None:
        if self.connected:
            try:
                await self.command("clientdisconnect", reasonid=8, reasonmsg=message, timeout=1.0)
            except (TeamSpeakError, asyncio.TimeoutError):
                pass
        self._shutdown("getrennt")

    def _shutdown(self, reason: str) -> None:
        if self._transport is None and self._timer is None:
            return
        was = self.connected
        self.connected, self.close_reason = False, reason
        if self._timer:
            self._timer.cancel()
            self._timer = None
        if self._transport:
            self._transport.close()
            self._transport = None
        for fut, _ in self._calls.values():
            if not fut.done():
                fut.set_exception(TeamSpeakError(f"TeamSpeak-Verbindung beendet: {reason}"))
        self._calls.clear()
        if self._ready and not self._ready.done():
            self._ready.set_exception(TeamSpeakError(reason))
            self._ready.exception()  # gilt als abgeholt, falls niemand mehr wartet
        if was and self.on_closed:
            self.on_closed(reason)

    def connection_made(self, transport) -> None:
        self._transport = transport

    def error_received(self, exc) -> None:
        log.debug("TeamSpeak UDP: %s", exc)

    async def _tick(self) -> None:
        last_ping = 0.0
        while True:
            await asyncio.sleep(0.1)
            now = time.monotonic()
            if now - self._heard > TIMEOUT_S:
                return self._shutdown("Server antwortet nicht mehr")
            for s in ([self._init] if self._init else []) + list(self._unacked.values()):
                if now - s.first > TIMEOUT_S:
                    return self._shutdown("Server bestätigt keine Pakete mehr")
                if now - s.last >= s.wait:
                    s.last, s.wait = now, min(s.wait * 2, 2.0)
                    self._raw(s.raw)
            if self.session.ready and now - last_ping >= 1.0:
                last_ping = now
                self._send(PING, b"", F_PLAIN)

    # ------------------------------------------------------------ Pakete senden
    def _raw(self, data: bytes) -> None:
        if self._transport and not self._transport.is_closing():
            self._transport.sendto(data)

    def _send_init(self, data: bytes) -> None:
        raw = b"TS3INIT1" + struct.pack(">HHB", 101, 0, INIT1 | F_PLAIN) + data
        now = time.monotonic()
        self._init = _Sent(raw, now, now)
        self._raw(raw)

    def _send(self, kind: int, data: bytes, flags: int = 0, dummy: bool = False) -> None:
        n = self._out[kind]
        self._out[kind] += 1
        pid, gen = n & 0xFFFF, n >> 16
        head = struct.pack(">HHB", pid, self.clid, kind | flags)
        if flags & F_PLAIN:
            raw = self.session.plain_mac + head + data
        else:
            key, nonce = self.session.key(False, kind, pid, gen, dummy)
            body, mac = eax_encrypt(key, nonce, head, data)
            raw = mac + head + body
        if kind in (COMMAND, COMMAND_LOW):
            now = time.monotonic()
            self._unacked[(kind, pid)] = _Sent(raw, now, now)
        self._raw(raw)

    def _send_command(self, text: str) -> None:
        data = text.encode()
        parts = [data[i:i + MAX_DATA] for i in range(0, len(data), MAX_DATA)]
        for i, p in enumerate(parts):
            edge = len(parts) > 1 and i in (0, len(parts) - 1)
            self._send(COMMAND, p, F_NEWPROTO | (F_FRAGMENT if edge else 0))

    def send_voice(self, opus: bytes, codec: int = CODEC_VOICE) -> None:
        """Ein Opus-Paket (20 ms) in den eigenen Channel. Leere Daten beenden den Satz."""
        if not self.connected:
            return
        n = self._out[VOICE]
        # verschlüsselt, außer der Server verbietet es ausdrücklich
        plain = F_PLAIN if self.server.get("virtualserver_codec_encryption_mode") == "1" else 0
        self._send(VOICE, struct.pack(">HB", n & 0xFFFF, codec) + opus, plain)

    # ------------------------------------------------------------ Pakete empfangen
    def datagram_received(self, data: bytes, addr) -> None:
        try:
            self._receive(data)
        except (CryptoError, ValueError, IndexError, struct.error) as e:
            log.debug("TeamSpeak-Paket verworfen: %s", e)
            if self._ready and not self._ready.done() and isinstance(e, CryptoError) and self._init_step >= 5:
                self._shutdown(f"Verschlüsselung klappt nicht: {e}")
        except Exception:
            log.exception("TeamSpeak-Paket nicht verarbeitet")

    def _receive(self, raw: bytes) -> None:
        if len(raw) < 11:
            return
        mac, head, body = raw[:8], raw[8:11], raw[11:]
        pid, flagged = struct.unpack(">HB", head)
        kind, flags = flagged & 15, flagged & 0xF0
        if kind == INIT1:
            if mac == b"TS3INIT1":
                self._heard = time.monotonic()
                self._handshake(body)
            return
        if kind > INIT1:
            return
        last = self._in_last[kind]
        full = max(0, last + ((pid - last + 0x8000) & 0xFFFF) - 0x8000)
        dummy = not self.session.ready
        if flags & F_PLAIN:
            # Befehle sind immer verschlüsselt – alles andere wäre gefälscht. Bestätigungen kommen nach dem Beitritt offen.
            if kind in (COMMAND, COMMAND_LOW) or dummy or mac != self.session.plain_mac:
                return
        else:
            try:
                key, nonce = self.session.key(True, kind, pid, full >> 16)
                body = eax_decrypt(key, nonce, head, body, mac)
            except CryptoError:
                # Wiederholung aus der Zeit vor dem Schlüsselaustausch: nur noch bestätigen, nie auswerten
                if dummy or kind not in (COMMAND, ACK) or pid > 2 or full > 2:
                    raise
                key, nonce = self.session.key(True, kind, pid, 0, dummy=True)
                body = eax_decrypt(key, nonce, head, body, mac)
                if kind == COMMAND:
                    self._send(ACK, struct.pack(">H", pid), dummy=True)
                    return
        self._heard = time.monotonic()
        self._in_last[kind] = max(last, full)
        if kind == PING:
            self._send(PONG, struct.pack(">H", pid), F_PLAIN)
        elif kind in (ACK, ACK_LOW) and len(body) >= 2:
            self._unacked.pop((COMMAND if kind == ACK else COMMAND_LOW, struct.unpack(">H", body[:2])[0]), None)
        elif kind in (COMMAND, COMMAND_LOW):
            self._command_packet(kind, full, flags, body, dummy)
        elif kind in (VOICE, WHISPER) and len(body) >= 5:
            seq, clid, codec = struct.unpack(">HHB", body[:5])
            before = self._voice_seq.get(clid)
            if before is not None and 0 < ((before - seq) & 0xFFFF) < 100 or before == seq:
                return  # doppelt oder zu spät
            self._voice_seq[clid] = seq
            if self.on_voice and clid != self.clid and codec in (CODEC_VOICE, CODEC_MUSIC):
                self.on_voice(clid, codec, body[5:])

    def _command_packet(self, kind: int, full: int, flags: int, body: bytes, dummy: bool) -> None:
        lane = self._lanes[kind]
        if full - lane.next > MAX_WAITING:
            return
        self._send(ACK if kind == COMMAND else ACK_LOW, struct.pack(">H", full & 0xFFFF), dummy=dummy)
        if full < lane.next:
            return
        lane.waiting[full] = (flags, body)
        while lane.next in lane.waiting:
            fl, data = lane.waiting.pop(lane.next)
            lane.next += 1
            if lane.parts is None:
                lane.flags = fl
                if fl & F_FRAGMENT:
                    lane.parts = [data]
                    continue
            else:
                lane.parts.append(data)
                if not fl & F_FRAGMENT:
                    if len(lane.parts) > 4096:
                        return self._shutdown("Nachricht des Servers ist zu groß")
                    continue
                data, lane.parts = b"".join(lane.parts), None
            if lane.flags & F_COMPRESSED:
                try:
                    data = quicklz.decompress(data)
                except (ValueError, IndexError) as e:
                    log.warning("TeamSpeak-Nachricht nicht lesbar: %s", e)
                    continue
            for line in data.decode("utf-8", "replace").splitlines():
                if line.strip("\0 "):
                    self._line(line)

    # ------------------------------------------------------------ Verbindungsaufbau
    def _handshake(self, d: bytes) -> None:
        step = d[0] if d else -1
        if self.session.ready or self._init_step >= 5:
            return
        if step == 127:  # Server bittet um Neustart des Rätsels
            self._init_step = 0
            self._send_init(struct.pack(">IBI", INIT_VERSION, 0, int(time.time())) + secrets.token_bytes(4) + bytes(8))
        elif step == 1 and len(d) == 21 and self._init_step == 0:
            self._init_step = 2
            self._send_init(struct.pack(">IB", INIT_VERSION, 2) + d[1:21])
        elif step == 3 and len(d) == 233 and self._init_step == 2:
            self._init_step = 4
            level = struct.unpack(">I", d[129:133])[0]
            asyncio.get_running_loop().create_task(self._answer_puzzle(d, level))

    async def _answer_puzzle(self, d: bytes, level: int) -> None:
        try:
            y = await asyncio.to_thread(solve_puzzle, d[1:65], d[65:129], level)
        except CryptoError as e:
            return self._shutdown(str(e))
        if self._transport is None:
            return
        self._alpha = secrets.token_bytes(10)
        cmd = build("clientinitiv", alpha=base64.b64encode(self._alpha).decode(), omega=self.identity.public, ot=1, ip="")
        self._send_init(struct.pack(">IB", INIT_VERSION, 4) + d[1:233] + y + cmd.encode())

    def _exchange(self, p: dict) -> None:
        if self.session.ready or self._init_step != 4:
            return
        self._init_step = 5
        self._init = None
        beta = base64.b64decode(p["beta"])
        public, priv = temp_key()
        proof = base64.b64encode(self.identity.sign(public + beta)).decode()
        fresh = Session()
        fresh.agree(self._alpha, beta, base64.b64decode(p["l"]), base64.b64decode(p["proof"]), base64.b64decode(p["omega"]), priv)
        self._send_command(build("clientek", ek=base64.b64encode(public).decode(), proof=proof))  # noch mit Platzhalter
        self.session = fresh
        version, platform, sign = CLIENT_VERSION
        self._send_command(build(
            "clientinit", client_nickname=self.nickname, client_version=version, client_platform=platform,
            client_input_hardware=1, client_output_hardware=1, client_default_channel=self._channel,
            client_default_channel_password=pw_hash(self._channel_password), client_server_password=pw_hash(self._password),
            client_meta_data="", client_version_sign=sign, client_key_offset=self.identity.offset,
            client_nickname_phonetic="", client_default_token="",
            hwid=base64.b64encode(hashlib.sha1(self.identity.public.encode()).digest()).decode()))

    # ------------------------------------------------------------ Befehle
    async def command(self, name: str, /, *rows: dict, timeout: float = 10.0, **params) -> list[dict]:
        """Befehl schicken und auf die Antwort warten. Fehler des Servers kommen als TeamSpeakError."""
        for attempt in range(4):
            try:
                return await self._command(name, rows, timeout, params)
            except TeamSpeakError as e:
                if e.code != 524 or attempt == 3:
                    raise
                # „client is flooding (retry in 3277ms)“: der Befehl wurde nicht ausgeführt – kurz warten und noch einmal
                ms = re.search(r"(\d+)\s*ms", str(e))
                await asyncio.sleep(min(int(ms[1]) / 1000 if ms else 2.0, 10.0) + 0.1)
        raise AssertionError("unerreichbar")

    async def _command(self, name: str, rows: tuple, timeout: float, params: dict) -> list[dict]:
        if not self.connected:
            raise TeamSpeakError("Nicht mit TeamSpeak verbunden")
        # höchstens 4 Befehle pro Sekunde – sonst wirft der Flood-Schutz des Servers den Bot raus
        while True:
            now = time.monotonic()
            self._tokens = min(8.0, self._tokens + (now - self._token_ts) * 4)
            self._token_ts = now
            if self._tokens >= 1 or name == "clientdisconnect":
                self._tokens -= 1
                break
            await asyncio.sleep((1 - self._tokens) / 4 + 0.01)
        if not self.connected:
            raise TeamSpeakError("Nicht mit TeamSpeak verbunden")
        self._call_no += 1
        no = self._call_no
        fut = asyncio.get_running_loop().create_future()
        self._calls[no] = (fut, [])
        self._send_command(f"{build(name, *rows, **params)} return_code={no}")
        try:
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError as e:
            raise TeamSpeakError(f"TeamSpeak antwortet nicht auf {name}") from e
        finally:
            self._calls.pop(no, None)

    async def move(self, cid: int, password: str = "") -> None:
        if self.channel_id != cid:
            await self.command("clientmove", clid=self.clid, cid=cid, cpw=pw_hash(password))

    async def send_text(self, kind: int, target: int, text: str) -> None:
        await self.command("sendtextmessage", targetmode=kind, target=target, msg=text)

    # ------------------------------------------------------------ Teilnehmer
    @property
    def channel_id(self) -> int:
        me = self.members.get(self.clid)
        return me.cid if me else 0

    def people(self, cid: int | None = None) -> list[Member]:
        """Echte Teilnehmer (ohne mich und ohne ServerQuery) in einem Channel, sonst im eigenen."""
        cid = self.channel_id if cid is None else cid
        return [m for m in self.members.values() if m.cid == cid and m.clid != self.clid and not m.query]

    def _line(self, line: str) -> None:
        name, rows = parse(line)
        p = rows[0]
        if not self.connected:
            if name == "initivexpand2":
                try:
                    self._exchange(p)
                except KeyError as e:
                    raise CryptoError(f"Antwort des Servers unvollständig ({e})") from e
                return
            if name == "initivexpand":
                return self._shutdown("Der TeamSpeak-Server ist zu alt (mindestens Version 3.1 nötig)")
            if name == "error" and _int(p.get("id")):
                self._ready_error(p)
                return
            if name != "initserver" or not self.session.ready:
                return
            self.server = p
            self.clid = _int(p.get("aclid") or p.get("clid"))
            self.nickname = p.get("acn") or self.nickname
            self.connected = True
            if self._ready and not self._ready.done():
                self._ready.set_result(None)
            return
        if name == "error":
            return self._answer(p)
        if name in ("notifycliententerview", "notifyclientupdated", "notifyclientmoved", "notifyclientleftview"):
            for row in rows:
                self._member(name, row)
            self._changed()
        elif name in ("channellist", "notifychannelcreated", "notifychanneledited", "notifychannelmoved"):
            for row in rows:
                self._channel_row(row)
            self._changed()
        elif name == "notifychanneldeleted":
            for row in rows:
                self.channels.pop(_int(row.get("cid")), None)
            self._changed()
        elif name == "notifytextmessage":
            clid = _int(p.get("invokerid"))
            if clid != self.clid and self.on_text:
                who = self.members.get(clid) or Member(clid, p.get("invokername", ""), p.get("invokeruid", ""))
                self.on_text(_int(p.get("targetmode")), who, p.get("msg", ""))
        elif name == "":
            self._rows += rows
        if name.startswith("notify") and self.on_notify:
            self.on_notify(name, rows)

    def _ready_error(self, p: dict) -> None:
        code = _int(p.get("id"))
        if code == 3329 and "flood" in p.get("extra_msg", ""):
            code, text = 0, "Zu viele Verbindungen kurz hintereinander, der Server macht kurz zu. Gleich noch einmal versuchen"
            p = {}
        else:
            text = ERRORS.get(code) or f"TeamSpeak lehnt ab: {p.get('msg', '')} ({code})"
        if p.get("extra_msg") and code != 519:
            text += f" – {p['extra_msg']}"
        if self._ready and not self._ready.done():
            self._ready.set_exception(TeamSpeakError(text, code))
        self.close_reason = text
        self.needed_level = _int(p.get("extra_msg"))

    def _answer(self, p: dict) -> None:
        rows, self._rows = self._rows, []
        call = self._calls.get(_int(p.get("return_code"), -1))
        if not call or call[0].done():
            if _int(p.get("id")):
                log.debug("TeamSpeak meldet: %s (%s)", p.get("msg"), p.get("id"))
            return
        code = _int(p.get("id"))
        if code and code != 1281:  # 1281 = leeres Ergebnis
            extra = f" ({p['extra_msg']})" if p.get("extra_msg") else ""
            call[0].set_exception(TeamSpeakError(ERRORS.get(code) or f"{p.get('msg', 'Fehler')}{extra}", code))
        else:
            call[0].set_result(rows)

    def _member(self, name: str, p: dict) -> None:
        clid = _int(p.get("clid"))
        if not clid:
            return
        if name == "notifyclientleftview":
            if clid == self.clid:
                self._shutdown({"5": "vom Server gekickt", "6": "vom Server gebannt"}.get(p.get("reasonid", ""), "Verbindung beendet")
                               + (f": {p['reasonmsg']}" if p.get("reasonmsg") else ""))
                return
            to = _int(p.get("ctid"))
            if to and clid in self.members:
                self.members[clid].cid = to
            else:
                self.members.pop(clid, None)
                self._voice_seq.pop(clid, None)
            return
        m = self.members.get(clid)
        if m is None:
            if name != "notifycliententerview":
                return
            m = self.members[clid] = Member(clid)
        if name != "notifyclientupdated":
            m.cid = _int(p.get("ctid"), m.cid)
        m.name = p.get("client_nickname", m.name)
        m.uid = p.get("client_unique_identifier", m.uid)
        if "client_type" in p:
            m.query = p["client_type"] == "1"
        if "client_is_streaming" in p:
            m.streaming = p["client_is_streaming"] == "1"
        if "client_is_talker" in p:
            m.talker = p["client_is_talker"] == "1"
        m.talk_power = _int(p.get("client_talk_power"), m.talk_power)

    def _channel_row(self, p: dict) -> None:
        cid = _int(p.get("cid"))
        if not cid:
            return
        c = self.channels.setdefault(cid, Channel(cid))
        c.name = p.get("channel_name", c.name)
        c.parent = _int(p.get("cpid", p.get("pid")), c.parent)
        c.talk_power = _int(p.get("channel_needed_talk_power"), c.talk_power)

    def _changed(self) -> None:
        if self.on_change:
            self.on_change()
