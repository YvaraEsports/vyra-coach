"""Yvara AI in TeamSpeak: beitreten, zuhören, reden, Textchat, Bildschirmübertragung anschauen.

Datenschutz: Yvara AI verbindet sich nur, wenn du es willst (Knopf, Sprachbefehl oder teamspeak.auto_connect). Der Ton
kommt direkt vom TeamSpeak-Server, dein Mikrofon bleibt dafür zu. Alles wird auf diesem PC verarbeitet.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from pathlib import Path

import numpy as np

from ..audio.input import Utterance
from ..audio.output import Player, audio_seconds
from ..audio.segmenter import Segmenter
from ..config import DATA_DIR
from ..i18n import t
from . import stream
from .audio import FRAME_S, HEAR_RATE, Decoder, encode_file
from .client import MSG_CHANNEL, MSG_CLIENT, Channel, Member, TeamSpeakClient, TeamSpeakError
from .crypto import Identity

log = logging.getLogger(__name__)

IDENTITY_FILE = DATA_DIR / "teamspeak_identity.txt"
RETRY_S = (5, 10, 30, 60)
MAX_LEVEL = 26             # höhere Sicherheitsstufen dauern zu lange
FATAL = {519, 522, 1028, 3329}   # Stufe, Version, Passwort, gebannt: neu versuchen hilft nicht
TEXT_MAX = 1000
MAX_QUESTIONS = 3          # so viele Textfragen dürfen gleichzeitig warten


def load_identity(path: Path = IDENTITY_FILE) -> Identity:
    """Die eigene TeamSpeak-Identität – beim ersten Mal anlegen. Sie bleibt nur auf diesem PC."""
    if path.exists():
        try:
            return Identity.load(path.read_text(encoding="utf-8"))
        except (ValueError, TypeError) as e:
            log.warning("TeamSpeak-Identität unlesbar (%s) – lege eine neue an", e)
            path.replace(path.with_suffix(".defekt"))
    me = Identity.create()
    save_identity(me, path)
    return me


def save_identity(me: Identity, path: Path = IDENTITY_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        f.write(me.dump())
    tmp.replace(path)


def nickname(name) -> str:
    """TeamSpeak erlaubt 3 bis 30 Zeichen."""
    name = " ".join(str(name or "").split())[:30]
    return name if len(name) >= 3 else "Yvara AI"


def split_address(text: str) -> tuple[str, int | None]:
    """„ts.meinclan.de“, „1.2.3.4:9988“, „[::1]:9987“ oder ein ts3server://-Link -> (Host, Port oder None)."""
    a = re.sub(r"^(ts3server|teamspeak|ts)://", "", (text or "").strip(), flags=re.I).split("?")[0].split("/")[0].strip()
    m = re.fullmatch(r"\[([0-9a-fA-F:]+)\](?::(\d+))?", a) or re.fullmatch(r"([^:\s]+)(?::(\d+))?", a)
    if m:
        port = int(m[2]) if m[2] else None
        if port is not None and not 0 < port < 65536:
            raise TeamSpeakError("Der Port in der TeamSpeak-Adresse ist ungültig")
        return m[1], port
    if re.fullmatch(r"[0-9a-fA-F:]+", a) and a.count(":") > 1:
        return a, None
    raise TeamSpeakError("Bitte die Adresse des TeamSpeak-Servers eintragen, z. B. ts.meinclan.de")


def _srv(host: str) -> tuple[str, int] | None:
    """Viele TeamSpeak-Adressen zeigen per DNS-Eintrag (_ts3._udp) auf einen anderen Rechner oder Port."""
    try:
        import dns.exception
        import dns.resolver
    except ImportError:
        return None
    try:
        res = dns.resolver.Resolver()
        res.lifetime = 3.0
        rows = sorted(res.resolve(f"_ts3._udp.{host}", "SRV"), key=lambda r: (r.priority, -r.weight))
        return (rows[0].target.to_text(omit_final_dot=True), rows[0].port) if rows else None
    except (dns.exception.DNSException, OSError):
        return None


class TeamSpeakPlayer(Player):
    """Spricht Audiodateien in den TeamSpeak-Channel."""

    def __init__(self, bot: "TeamSpeakBot") -> None:
        self.bot = bot
        self._stop = False

    @property
    def ready(self) -> bool:
        return self.bot.client.connected

    async def play(self, path: Path) -> None:
        self._stop = False
        if not self.bot.can_talk:
            log.warning("TeamSpeak: %s", self.bot.talk_problem)
            return
        packets = await asyncio.to_thread(encode_file, path)
        log.info("Spreche in TeamSpeak: %.1fs", audio_seconds(path) or len(packets) * FRAME_S)
        client, start = self.bot.client, time.monotonic()
        try:
            for i, p in enumerate(packets):
                if self._stop or not client.connected:
                    break
                wait = start + i * FRAME_S - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                elif wait < -0.5:  # Rechner hing kurz: nicht alles auf einmal nachschicken
                    start -= wait
                client.send_voice(p)
        finally:
            for _ in range(2):  # sonst leuchtet Yvara AI bei den anderen weiter; doppelt, falls ein Paket verloren geht
                client.send_voice(b"")

    def stop(self) -> None:
        self._stop = True


class _Ear:
    """Ein Sprecher: Opus -> Ton -> fertige Sätze."""

    def __init__(self, cfg) -> None:
        self.dec = Decoder()
        self.seg = Segmenter(HEAR_RATE, threshold=float(cfg.get_path("audio.vad_threshold", 0.012)),
                             hangover_s=float(cfg.get_path("audio.endpoint_s", 0.5)))
        self.last = time.monotonic()
        self.barged = False


class TeamSpeakBot:
    def __init__(self, cfg, coach, queue: asyncio.Queue) -> None:
        self.cfg, self.coach, self.queue = cfg, coach, queue
        self.client = TeamSpeakClient(None)
        self.streams = stream.StreamWatch(self.client)
        self.player = TeamSpeakPlayer(self)
        self.wanted = False       # soll verbunden sein
        self.connecting = False
        self.error = ""
        self._task: asyncio.Task | None = None
        self._ears: dict[int, _Ear] = {}
        self._text_lock = asyncio.Lock()
        self._questions = 0
        self._follow_cid = 0
        self._keep_trying = False
        self._tasks: set[asyncio.Task] = set()
        self._first: asyncio.Future | None = None
        self._wire()

    def opt(self, key: str, default=""):
        return self.cfg.get_path(f"teamspeak.{key}", default)

    def _wire(self) -> None:
        c = self.client
        c.on_voice, c.on_text, c.on_change = self._voice, self._text, self._changed
        c.on_notify, c.on_closed = self.streams.notify, self._closed

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)

        def done(x: asyncio.Task) -> None:
            self._tasks.discard(x)
            if not x.cancelled() and x.exception():
                log.warning("TeamSpeak: %s", x.exception())

        task.add_done_callback(done)
        return task

    # ------------------------------------------------------------ Verbinden / Trennen
    async def connect(self, keep_trying: bool = False) -> None:
        """Verbinden und verbunden bleiben. Scheitert der erste Versuch, kommt TeamSpeakError; mit keep_trying (Start der
        App) versucht Yvara AI es danach im Hintergrund weiter."""
        if self.client.connected:
            return
        split_address(str(self.opt("address") or ""))
        await self.disconnect()
        self.wanted, self.error, self._keep_trying = True, "", keep_trying
        self._first = asyncio.get_running_loop().create_future()
        self._task = self._spawn(self._run())
        await asyncio.shield(self._first)

    async def disconnect(self) -> None:
        self.wanted = False
        task, self._task = self._task, None
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self._first and not self._first.done():
            self._first.set_exception(TeamSpeakError("abgebrochen"))
            self._first.exception()
        self.player.stop()
        if self.client.connected:
            await self.streams.stop()
            await self.client.disconnect()
        self.connecting = False
        self._ears.clear()

    async def _run(self) -> None:
        tries, greet = 0, True
        while self.wanted:
            started = time.monotonic()
            try:
                self.connecting = True
                await self._connect_once()
                self.connecting = False
                if self._first and not self._first.done():
                    self._first.set_result(None)
                if greet:  # nach einem Verbindungsabbruch nicht noch einmal grüßen
                    self.coach.say(t("hello", self.coach.lang, name=self.coach.name), priority=2, max_age=15)
                    greet = False
                await self._listen()
                await self.streams.stop()
                self.error = f"Verbindung zu TeamSpeak verloren ({self.client.close_reason})"
                if "gekickt" in self.client.close_reason or "gebannt" in self.client.close_reason:
                    self.wanted = False  # rausgeworfen heißt: nicht von selbst wiederkommen
            except (TeamSpeakError, OSError) as e:
                self.error = str(e)
                first = self._first and not self._first.done()
                if first:
                    self._first.set_exception(e if isinstance(e, TeamSpeakError) else TeamSpeakError(str(e)))
                    self._first.exception()
                if first and not self._keep_trying or getattr(e, "code", 0) in FATAL:
                    self.wanted = False
            finally:
                self.connecting = False
            log.warning("TeamSpeak: %s", self.error)
            if not self.wanted:
                return
            tries = 0 if time.monotonic() - started > 60 else tries + 1
            await asyncio.sleep(RETRY_S[min(tries, len(RETRY_S) - 1)])

    async def _connect_once(self) -> None:
        from .. import safety

        host, port = split_address(str(self.opt("address") or ""))
        safety.allow_teamspeak(host)
        if port is None:
            target = await asyncio.to_thread(_srv, host) if re.search(r"[a-zA-Z]", host) and ":" not in host else None
            if target:
                host, port = target
                safety.allow_teamspeak(host)
        me = await asyncio.to_thread(load_identity)
        c = self.client
        c.identity, c.nickname = me, nickname(self.opt("nickname") or self.coach.name)
        stun = str(self.opt("stun_server") or "").strip()
        if stun:
            safety.allow_teamspeak(stun.rsplit(":", 1)[0])
        self.streams.stun = stun
        self.streams._asked = set()
        self.streams.streams.clear()
        for attempt in range(2):
            try:
                await c.connect(host, port or 9987, password=str(self.opt("password") or ""))
                break
            except TeamSpeakError as e:
                need = getattr(c, "needed_level", 0)
                if e.code != 519 or attempt or not me.level < need <= MAX_LEVEL:
                    raise
                log.info("TeamSpeak-Server verlangt Sicherheitsstufe %d – rechne kurz …", need)
                await asyncio.to_thread(me.improve, need)
                await asyncio.to_thread(save_identity, me)
        stream.ACTIVE, self.error = self.streams, ""
        log.info("TeamSpeak verbunden: „%s“ als %s", self.server_name, c.nickname)
        try:  # sonst sieht Yvara AI nur Leute im eigenen Channel
            await c.command("channelsubscribeall")
        except TeamSpeakError as e:
            log.info("TeamSpeak: andere Channel nicht sichtbar (%s)", e)
        await asyncio.sleep(0.3)  # Teilnehmerliste abwarten
        try:
            await self.go_to_team()
        except TeamSpeakError as e:
            self.error = f"Channel-Wechsel ging nicht: {e}"
            log.warning("TeamSpeak: %s", self.error)

    def _closed(self, reason: str) -> None:
        self._ears.clear()
        if stream.ACTIVE is self.streams:
            stream.ACTIVE = None

    # ------------------------------------------------------------ Channel
    @property
    def server_name(self) -> str:
        return self.client.server.get("virtualserver_name", "")

    @property
    def channel(self) -> Channel | None:
        return self.client.channels.get(self.client.channel_id)

    @property
    def can_talk(self) -> bool:
        me, ch = self.client.members.get(self.client.clid), self.channel
        return not (me and ch) or me.talker or me.talk_power >= ch.talk_power

    @property
    def talk_problem(self) -> str:
        return ("" if self.can_talk else
                f"Yvara AI darf in „{self.channel.name}“ nicht reden. Gib ihr dort in TeamSpeak „Talk Power“ (Rechtsklick auf Yvara AI).")

    def owner(self) -> Member | None:
        """Die Person aus teamspeak.follow_user (Name oder eindeutige ID)."""
        want = str(self.opt("follow_user") or "").strip()
        if not want:
            return None
        people = [m for m in self.client.members.values() if m.clid != self.client.clid and not m.query]
        return next((m for m in people if m.uid == want), None) or next((m for m in people if m.name.lower() == want.lower()), None)

    def find_channel(self, name: str) -> Channel | None:
        name = name.strip()
        ch = self.client.channels
        if name.isdigit() and int(name) in ch:
            return ch[int(name)]
        return next((c for c in ch.values() if c.name.lower() == name.lower()), None)

    async def go_to_team(self) -> None:
        """Dahin, wo die Person am PC ist – sonst in den eingestellten Channel."""
        me = self.owner()
        want = str(self.opt("channel") or "")
        if me and me.cid:
            await self._enter(me.cid)
        elif want:
            ch = self.find_channel(want)
            if ch is None:
                raise TeamSpeakError(f"Channel „{want}“ gibt es auf dem Server nicht")
            await self._enter(ch.cid)

    async def _enter(self, cid: int) -> None:
        if cid != self.client.channel_id:
            await self.client.move(cid, str(self.opt("channel_password") or ""))

    def _changed(self) -> None:
        self.streams.members_changed()
        me = self.owner()
        cid = me.cid if me else 0
        before, self._follow_cid = self._follow_cid, cid
        if cid and before and cid != before and cid != self.client.channel_id:
            self._spawn(self._follow(cid))

    async def _follow(self, cid: int) -> None:
        try:
            await self._enter(cid)
            self.error = ""
        except TeamSpeakError as e:
            self.error = f"Konnte dir nicht folgen: {e}"
            log.warning("TeamSpeak: %s", self.error)

    @property
    def hears_people(self) -> bool:
        return self.client.connected and bool(self.client.people())

    # ------------------------------------------------------------ Zuhören
    def _ignored(self, m: Member | None) -> bool:
        names = [str(x).lower() for x in (self.opt("ignore_names", []) or [])]
        return m is not None and m.name.lower() in names

    def _voice(self, clid: int, _codec: int, data: bytes) -> None:
        if not data or str(self.cfg.get_path("audio.listen", "auto")).lower() in ("off", "false", "aus"):
            return
        m = self.client.members.get(clid)
        if self._ignored(m):  # z. B. Musik-Bots
            return
        ear = self._ears.get(clid)
        if ear is None:
            ear = self._ears[clid] = _Ear(self.cfg)
        ear.last = time.monotonic()
        try:
            pcm = ear.dec.feed(data)
        except Exception as e:
            log.debug("TeamSpeak-Ton von %s unlesbar: %s", clid, e)
            ear.dec = Decoder()
            return
        self._feed(clid, ear, pcm)
        if self._may_interrupt(m) and self.coach.voice.current is not None and ear.seg.active and not ear.barged \
                and ear.seg._speech_samples >= float(self.cfg.get_path("audio.barge_in_s", 0.35)) * HEAR_RATE:
            ear.barged = True
            self.coach.voice.interrupt()

    def _may_interrupt(self, m: Member | None) -> bool:
        """Ins Wort fallen darf nur die Person am PC – sonst käme Yvara AI im Team-Gespräch nie zu Wort."""
        me = self.owner()
        return bool(m and me and me.clid == m.clid and self.cfg.get_path("audio.barge_in", True))

    def _feed(self, clid: int, ear: _Ear, pcm: np.ndarray) -> None:
        for audio in ear.seg.feed(pcm):
            m = self.client.members.get(clid)
            try:
                self.queue.put_nowait(Utterance(audio=audio, source="teamspeak", ptt=False, ts=time.time(),
                                                speaker=m.name if m else ""))
            except asyncio.QueueFull:
                log.warning("TeamSpeak: zu viel auf einmal gesagt – ein Satz wird übersprungen")
        if not ear.seg.active:
            ear.barged = False

    async def _listen(self) -> None:
        """Wer schweigt, schickt in TeamSpeak gar nichts: Pausen selbst auffüllen, damit Sätze ein Ende haben."""
        silence = np.zeros(HEAR_RATE // 10, np.float32)
        while self.client.connected:
            await asyncio.sleep(0.1)
            now = time.monotonic()
            for clid, ear in list(self._ears.items()):
                if ear.seg.active and now - ear.last > 0.1:
                    self._feed(clid, ear, silence)
                elif now - ear.last > 60:
                    del self._ears[clid]

    # ------------------------------------------------------------ Textchat
    def _text(self, kind: int, who: Member, text: str) -> None:
        text = re.sub(r"\[/?(?:url|b|i|u|color|size|img)(?:=[^\]]*)?\]", "", text, flags=re.I).strip()
        if who.clid == 0 or who.query or self._ignored(who):
            return
        if kind == MSG_CHANNEL:
            names = {self.client.nickname.lower(), str(self.coach.name).lower(), "yvara ai", "yvara", "coach"}
            pat = r"^@?(?:%s)\b[\s,:!]*" % "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True) if n)
            hit = re.match(pat, text, re.I)
            if not hit:
                return
            text = text[hit.end():].strip()
        elif kind != MSG_CLIENT:
            return
        if not text:
            return
        if self._questions >= MAX_QUESTIONS:
            self._spawn(self._send(kind, who.clid, "Moment, ich beantworte gerade noch andere Fragen."))
            return
        self._questions += 1
        self._spawn(self._reply(kind, who, text))

    async def _reply(self, kind: int, who: Member, text: str) -> None:
        from ..brain.coach import detect_voice_cmd

        try:
            cmd = detect_voice_cmd(text)
            if cmd == "join" and who.cid:
                await self._enter(who.cid)
                return await self._send(kind, who.clid, "Bin da.")
            async with self._text_lock:
                db = self.coach.db
                key = f"teamspeak-{who.uid or who.clid}" if kind == MSG_CLIENT else f"teamspeak-channel-{self.client.channel_id}"
                sess = next((s["id"] for s in db.sessions() if s["title"] == key), None) or db.new_session(key)
                # Gast-Rechte: antwortet, merkt sich aber nichts dauerhaft und benutzt keine eigenen Funktionen.
                # Namen kann in TeamSpeak jeder frei wählen, deshalb gibt es hier keine Admins.
                answer = await self.coach.chat(sess, f"[{who.name}] {text}", web=False, source="teamspeak")
            await self._send(kind, who.clid, answer)
        except TeamSpeakError as e:
            log.warning("TeamSpeak-Antwort ging nicht raus: %s", e)
        finally:
            self._questions -= 1

    async def _send(self, kind: int, clid: int, text: str) -> None:
        target = clid if kind == MSG_CLIENT else self.client.channel_id
        for i in range(0, len(text), TEXT_MAX):
            await self.client.send_text(kind, target, text[i:i + TEXT_MAX])

    # ------------------------------------------------------------ Für Coach und App
    NAME_RE = re.compile(r"\b(teamspeak\w*|team speak|ts ?[36]?)\b", re.I)
    COME_RE = re.compile(r"\b(komm|geh|join|verbind|come)\w*\b", re.I)
    GO_RE = re.compile(r"\b(raus|verlass\w*|leave|trenn\w*|weg|disconnect)\b", re.I)

    def voice_cmd(self, text: str, cmd: str | None) -> str | None:
        """Meint „komm rein“ / „geh raus“ TeamSpeak? „join“, „leave“ oder None (dann ist Discord gemeint)."""
        named = len(text.split()) <= 10 and bool(self.NAME_RE.search(text))
        if self.client.connected:
            if cmd == "leave" or named and self.GO_RE.search(text):
                return "leave"
            return "join" if cmd == "join" or named and self.COME_RE.search(text) else None
        if named and self.COME_RE.search(text) and not self.GO_RE.search(text):
            return "join"
        return "join" if cmd == "join" and self.opt("address") and not self._waiting_in_discord() else None

    def _waiting_in_discord(self) -> bool:
        bot = getattr(self.coach, "bot", None)
        try:
            return bool(bot is not None and bot.is_ready() and bot._speaker_channel())
        except Exception:
            return False

    async def join_by_voice(self, lang: str) -> None:
        try:
            if self.client.connected:
                await self.go_to_team()
            else:
                await self.connect()
        except TeamSpeakError as e:
            log.warning("TeamSpeak: %s", e)
            self.coach.say(f"Ich komme nicht in TeamSpeak: {e}." if lang == "de" else "I can't get into TeamSpeak.",
                           priority=2, max_age=15, lang=lang)

    async def watch(self, person: str = "") -> str:
        """Übertragung anschauen und als Bild fürs Zuschauen einstellen. Gibt den Namen der Person zurück."""
        if not self.client.connected:
            raise TeamSpeakError("Yvara AI ist nicht mit TeamSpeak verbunden")
        await self.streams.watch(person)
        self.coach.use_teamspeak_picture(self.streams.person)
        return self.streams.person

    def status(self) -> dict:
        c = self.client
        on = c.connected
        ch = self.channel if on else None
        return {
            "connected": on, "connecting": self.connecting, "error": self.error or (self.talk_problem if on else ""),
            "server": self.server_name if on else "", "channel": ch.name if ch else "",
            "people": [m.name for m in c.people()] if on else [],
            "channels": [x.name for x in c.channels.values()] if on else [],
            "streams": self.streams.list() if on else [], "streams_supported": on and self.streams.supported,
            "watch_error": self.streams.error if on else "",
        }
