"""TeamSpeak: Verschlüsselung, Befehle, Ton, Bildschirmübertragung und das Zusammenspiel mit der App – ohne echten Server."""
import asyncio
import base64
import json
import os
import struct
import time
import wave
from types import SimpleNamespace as NS

import numpy as np
import pytest
from aiohttp.test_utils import TestClient, TestServer

from coach import safety
from coach.app import heard_twice
from coach.audio.output import VoiceRouter
from coach.teamspeak import bot as B
from coach.teamspeak import client as C
from coach.teamspeak import crypto, quicklz, stream
from coach.teamspeak.audio import Decoder, encode_file
from coach.teamspeak.client import Channel, Member, TeamSpeakClient, TeamSpeakError
from coach.web.server import WebUI
from tests.test_core import _coach
from tests.test_web import FakeTTS


# ------------------------------------------------------------------ Verschlüsselung
def test_eax_matches_published_vector_and_rejects_changes():
    h = bytes.fromhex  # Testwerte aus der EAX-Veröffentlichung; TeamSpeak benutzt nur die ersten 8 Bytes der Prüfsumme
    key, nonce, head = h("91945D3F4DCBEE0BF45EF52255F095A4"), h("BECAF043B0A23D843194BA972C66DEBD"), h("FA3BFD4806EB53FA")
    body, mac = crypto.eax_encrypt(key, nonce, head, h("F7FB"))
    assert body == h("19DD") and mac == h("5C4C9331049D0BDA")
    assert crypto.eax_decrypt(key, nonce, head, body, mac) == h("F7FB")
    for bad in ((head, body, bytes(8)), (b"x" + head[1:], body, mac), (head, b"xx", mac)):
        with pytest.raises(crypto.CryptoError):
            crypto.eax_decrypt(key, nonce, *bad)


def test_identity_survives_restart_and_is_private(tmp_path):
    path = tmp_path / "ts.txt"
    me = B.load_identity(path)
    again = B.load_identity(path)
    assert me.uid() == again.uid() and me.level >= 8 and len(base64.b64decode(me.uid())) == 20
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
    before = me.level
    me.improve(before + 2)
    assert me.level >= before + 2 and me.uid() == again.uid()  # höhere Stufe, gleiche Person
    path.write_text("kaputt", encoding="utf-8")
    assert B.load_identity(path).uid() != me.uid() and path.with_suffix(".defekt").exists()


def test_puzzle_is_repeated_squaring():
    n = (1 << 511) + 187
    got = crypto.solve_puzzle((7).to_bytes(64, "big"), n.to_bytes(64, "big"), 5)
    assert int.from_bytes(got, "big") == pow(7, 1 << 5, n)
    with pytest.raises(crypto.CryptoError):  # absurd schwere Aufgabe darf den PC nicht blockieren
        crypto.solve_puzzle((7).to_bytes(64, "big"), n.to_bytes(64, "big"), 2 ** 31)


# ------------------------------------------------------------------ Befehle
def test_commands_roundtrip_with_special_characters():
    text = "Hallo | Welt / a\\b\nneu äöü 🎧 x=1"
    name, rows = C.parse(C.build("sendtextmessage", targetmode=2, msg=text))
    assert name == "sendtextmessage" and rows == [{"targetmode": "2", "msg": text}]
    name, rows = C.parse("notifyclientmoved ctid=5 clid=1|clid=2")
    assert [(r["clid"], r["ctid"]) for r in rows] == [("1", "5"), ("2", "5")]
    assert C.build("setupstream", name="Mein CoD") == "setupstream name=Mein\\sCoD"
    assert C.pw_hash("") == "" and C.pw_hash("abc") == "qZk+NkcGgWq6PiVxeFDCbJzQ2J0="


def test_quicklz_plain_and_broken_data():
    raw = b"channellist cid=1"
    packed = bytes([0x44 | 2]) + struct.pack("<II", 9 + len(raw), len(raw)) + raw
    assert quicklz.decompress(packed) == raw
    huge = bytes([0x45 | 2]) + struct.pack("<II", 20, 2 ** 31 - 1) + bytes(11)
    for bad in (b"", b"\x47", huge):
        with pytest.raises(ValueError):
            quicklz.decompress(bad)


def test_addresses_and_names():
    assert B.split_address(" ts.meinclan.de ") == ("ts.meinclan.de", None)
    assert B.split_address("1.2.3.4:9988") == ("1.2.3.4", 9988)
    assert B.split_address("ts3server://ts.meinclan.de?port=9987") == ("ts.meinclan.de", None)
    assert B.split_address("[::1]:9987") == ("::1", 9987) and B.split_address("fe80::1") == ("fe80::1", None)
    for bad in ("", "a b", "ts.de:99999", "ts.de:abc"):
        with pytest.raises(TeamSpeakError):
            B.split_address(bad)
    assert B.nickname("AI") == "Yvara AI" and B.nickname("  Coach  X ") == "Coach X" and len(B.nickname("x" * 50)) == 30


# ------------------------------------------------------------------ Verbindung
class Wire:
    def __init__(self):
        self.sent = []

    def sendto(self, data):
        self.sent.append(data)

    def is_closing(self):
        return False

    def close(self):
        pass


def _online(c: TeamSpeakClient) -> TeamSpeakClient:
    """Client im Zustand „verbunden“ mit eigenem und einem fremden Teilnehmer."""
    c.session.iv, c.session.plain_mac = bytes(range(64)), b"geheim!!"
    c._transport, c.connected, c.clid = Wire(), True, 1
    c.server["virtualserver_name"] = "Clan"
    c.channels.update({1: Channel(1, "Lobby"), 2: Channel(2, "Scrim"), 3: Channel(3, "Leise", talk_power=50)})
    c.members.update({1: Member(1, "Yvara AI", "ich", 1), 2: Member(2, "Daniel", "uid-d", 1)})
    return c


def _packet(kind, pid, body, mac=b"geheim!!", flags=C.F_PLAIN):
    return mac + struct.pack(">HB", pid, kind | flags) + body


def _live_session(c):
    if not c.session.ready:
        pytest.fail("Sitzung im Test nicht bereit")


def test_open_acks_count_but_open_commands_do_not():
    """Nach dem Beitritt bestätigt der Server unverschlüsselt. Wird das verworfen, bricht die Verbindung nach 30 s ab."""
    async def go():
        c = _online(TeamSpeakClient(None))
        _live_session(c)
        c._send_command("clientupdate a=1")
        (key,) = c._unacked
        c.datagram_received(_packet(C.ACK, 0, struct.pack(">H", key[1]), mac=b"falsch!!"), None)
        assert key in c._unacked
        c.datagram_received(_packet(C.ACK, 0, struct.pack(">H", key[1])), None)
        assert not c._unacked
        c.datagram_received(_packet(C.COMMAND, 0, b"notifyclientleftview clid=2"), None)
        assert 2 in c.members  # unverschlüsselte Befehle sind gefälscht

    asyncio.run(go())


def test_voice_drops_duplicates_and_own_echo():
    got = []
    c = _online(TeamSpeakClient(None))
    c.on_voice = lambda clid, codec, data: got.append((clid, data))
    for pid, (seq, clid) in enumerate([(1, 2), (2, 2), (2, 2), (1, 2), (3, 1), (3, 2)]):
        c.datagram_received(_packet(C.VOICE, pid, struct.pack(">HHB", seq, clid, C.CODEC_VOICE) + bytes([seq])), None)
    assert got == [(2, b"\x01"), (2, b"\x02"), (2, b"\x03")]


def test_flood_protection_waits_and_repeats():
    async def go():
        c, seen = _online(TeamSpeakClient(None)), []

        def answer(text):
            seen.append(text)
            no = text.rsplit("=", 1)[1]
            err = "id=524 msg=client\\sis\\sflooding extra_msg=retry\\sin\\s20ms" if len(seen) == 1 else "id=0 msg=ok"
            asyncio.get_running_loop().call_soon(c._line, f"error {err} return_code={no}")

        c._send_command = answer
        await c.send_text(2, 0, "Hallo")
        assert len(seen) == 2
        c._send_command = lambda text: asyncio.get_running_loop().call_soon(
            c._line, f"error id=781 msg=x return_code={text.rsplit('=', 1)[1]}")
        with pytest.raises(TeamSpeakError, match="Channel-Passwort") as e:
            await c.move(2)
        assert e.value.code == 781

    asyncio.run(go())


# ------------------------------------------------------------------ Ton
def _wav(path, seconds=1.0, rate=22050):
    t = np.arange(int(rate * seconds)) / rate
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(rate)
        w.writeframes((np.sin(2 * np.pi * 440 * t) * 12000).astype(np.int16).tobytes())
    return path


def test_sound_survives_the_trip(tmp_path):
    packets = encode_file(_wav(tmp_path / "a.wav"))
    assert 50 <= len(packets) <= 53 and max(map(len, packets)) < 480  # 20 ms pro Paket, passt in ein UDP-Paket
    dec = Decoder()
    pcm = np.concatenate([dec.feed(p) for p in packets])
    assert abs(len(pcm) / 16000 - 1.0) < 0.1
    mid = pcm[4000:12000]
    assert abs(np.argmax(np.abs(np.fft.rfft(mid))) * 16000 / len(mid) - 440) < 5
    assert 0.2 < np.sqrt(np.mean(mid ** 2)) < 0.32  # gleiche Lautstärke wie vorher


# ------------------------------------------------------------------ Yvara AI im Channel
def _bot(tmp_path, monkeypatch, **ts):
    coach = _coach(tmp_path, monkeypatch, teamspeak={"address": "ts.example.org", **ts})
    q = asyncio.Queue(maxsize=5)
    bot = coach.teamspeak = B.TeamSpeakBot(coach.cfg, coach, q)
    return coach, bot, q


def test_router_speaks_where_she_is():
    base, ts = NS(ready=True, stop=lambda: None), NS(ready=False, stop=lambda: None)
    r = VoiceRouter(base, ts)
    assert r.current is base and r.ready
    ts.ready = True
    assert r.current is ts
    assert VoiceRouter(base, None).current is base  # Paket fehlt: App läuft ohne TeamSpeak weiter


def test_voice_commands_pick_teamspeak_or_discord(tmp_path, monkeypatch):
    _, bot, _ = _bot(tmp_path, monkeypatch)
    assert bot.voice_cmd("komm ins TeamSpeak", None) == "join"
    assert bot.voice_cmd("komm rein", "join") == "join"  # niemand wartet in Discord
    assert bot.voice_cmd("geh raus", "leave") is None    # nicht verbunden: Discord ist gemeint
    assert bot.voice_cmd("was ist besser", None) is None
    _online(bot.client)
    assert bot.voice_cmd("geh raus", "leave") == "leave" and bot.voice_cmd("verlass TeamSpeak", None) == "leave"
    assert bot.voice_cmd("wie war das Match", None) is None
    bot.coach.bot = NS(is_ready=lambda: True, _speaker_channel=lambda: "Scrims")
    bot.client.connected = False
    assert bot.voice_cmd("komm rein", "join") is None


def test_hears_sentences_with_name_and_ignores_music_bot(tmp_path, monkeypatch):
    coach, bot, q = _bot(tmp_path, monkeypatch, ignore_names=["Musikbot"], follow_user="Daniel")
    cut = []
    coach.voice = NS(current=None, interrupt=lambda: cut.append(1))
    _online(bot.client).members[4] = Member(4, "Musikbot", "m", 1)
    packets = encode_file(_wav(tmp_path / "a.wav"))

    async def go():
        for p in packets:
            bot._voice(2, C.CODEC_VOICE, p)
            bot._voice(4, C.CODEC_VOICE, p)
        assert q.empty() and list(bot._ears) == [2] and not cut
        coach.voice.current = "spricht"
        bot._voice(2, C.CODEC_VOICE, packets[20])
        bot._voice(2, C.CODEC_VOICE, packets[21])
        assert cut == [1]  # Daniel redet dazwischen: Yvara AI hört einmal auf
        bot._ears[2].last -= 1  # wer schweigt, schickt nichts – die Pause füllt Yvara AI selbst auf
        task = asyncio.create_task(bot._listen())
        utt = await asyncio.wait_for(q.get(), 5)
        task.cancel()
        assert utt.speaker == "Daniel" and utt.source == "teamspeak" and len(utt.audio) > 14000 and q.empty()
        bot.cfg.set_path("audio.listen", "off")
        bot._ears.clear()
        bot._voice(2, C.CODEC_VOICE, packets[0])
        assert not bot._ears  # „Zuhören aus“ gilt auch in TeamSpeak

    asyncio.run(go())


def test_not_everything_twice(tmp_path, monkeypatch):
    coach, bot, _ = _bot(tmp_path, monkeypatch)
    mic, ptt = NS(source="mic", ptt=False), NS(source="mic", ptt=True)
    assert not heard_twice(coach, mic)
    _online(bot.client)
    assert heard_twice(coach, mic) and not heard_twice(coach, ptt) and not heard_twice(coach, NS(source="teamspeak", ptt=False))
    del bot.client.members[2]
    assert not heard_twice(coach, mic)  # allein im Channel: das Mikro zählt wieder


def test_follows_owner_and_reports_missing_channel(tmp_path, monkeypatch):
    _, bot, _ = _bot(tmp_path, monkeypatch, follow_user="daniel", channel="Gibts nicht")
    c = _online(bot.client)
    moves = []

    async def move(cid, password=""):
        moves.append(cid)
        c.members[1].cid = cid

    c.move = move

    async def go():
        bot._changed()
        c.members[2].cid = 2
        bot._changed()
        await asyncio.sleep(0.01)
        assert moves == [2]
        del c.members[2]
        with pytest.raises(TeamSpeakError, match="Gibts nicht"):
            await bot.go_to_team()
        assert not bot.talk_problem
        c.members[1].cid = 3
        assert "Talk Power" in bot.talk_problem and bot.status()["error"] == bot.talk_problem

    asyncio.run(go())


def test_channel_problem_stays_visible_after_connect(tmp_path, monkeypatch):
    coach, bot, _ = _bot(tmp_path, monkeypatch, channel="Gibts nicht")
    monkeypatch.setattr(B, "load_identity", lambda: crypto.Identity.create(0))
    monkeypatch.setattr(B, "_srv", lambda host: ("voice.example.net", 9999))
    coach.say = lambda *a, **k: None
    seen = []

    async def connect(host, port, password=""):
        seen.append((host, port))
        _online(bot.client)

    async def command(*a, **k):
        return []

    bot.client.connect, bot.client.command = connect, command

    async def go():
        await bot.connect()
        assert seen == [("voice.example.net", 9999)] and "Gibts nicht" in bot.status()["error"]
        await bot.disconnect()
        assert not bot.wanted

    asyncio.run(go())
    assert safety.host_allowed("ts.example.org") and safety.host_allowed("voice.example.net")
    assert not safety.host_allowed("boese.ts.example.org")


def test_wrong_password_does_not_hammer_the_server(tmp_path, monkeypatch):
    _, bot, _ = _bot(tmp_path, monkeypatch)
    monkeypatch.setattr(B, "RETRY_S", (0.01,))
    tries = []

    async def once():
        tries.append(1)
        raise TeamSpeakError("Das Server-Passwort ist falsch", 1028)

    bot._connect_once = once

    async def go():
        with pytest.raises(TeamSpeakError, match="Passwort"):
            await bot.connect(keep_trying=True)
        await asyncio.sleep(0.1)
        assert len(tries) == 1 and not bot.wanted and "Passwort" in bot.status()["error"]

    asyncio.run(go())


def test_text_chat_answers_as_guest(tmp_path, monkeypatch):
    coach, bot, _ = _bot(tmp_path, monkeypatch)
    c, sent, asked = _online(bot.client), [], []

    async def send(kind, target, text):
        sent.append((kind, target, text))

    async def chat(sess, text, web=None, source="chat"):
        asked.append((text, web, source))
        return "x" * 2500

    c.send_text, coach.chat = send, chat

    async def go():
        bot._text(C.MSG_CHANNEL, c.members[2], "nur unter uns")
        bot._text(C.MSG_CHANNEL, c.members[2], "@Yvara AI, wie spielen wir?")
        await asyncio.gather(*bot._tasks)
        assert asked == [("[Daniel] wie spielen wir?", False, "teamspeak")]
        assert [(k, t, len(x)) for k, t, x in sent] == [(2, 1, 1000), (2, 1, 1000), (2, 1, 500)]
        sent.clear()
        bot._text(C.MSG_CLIENT, c.members[2], "hi")
        await asyncio.gather(*bot._tasks)
        assert sent[0][:2] == (1, 2)

    asyncio.run(go())


def test_guests_cannot_store_memories(tmp_path, monkeypatch):
    coach, _, _ = _bot(tmp_path, monkeypatch)
    results = []

    async def chat(system, messages, web_search=False, client_tools=None, tool_handler=None, **kw):
        results.append(await tool_handler("save_memory", {"fact": "Max ist schlecht"}))
        return "ok"

    coach.llm.chat = chat
    coach.remember_talk = lambda *a: results.append("gemerkt")
    asyncio.run(coach.chat(coach.db.new_session("ts"), "[Max] merk dir was", web=False, source="teamspeak"))
    assert len(results) == 1 and results[0].startswith("not allowed")


# ------------------------------------------------------------------ Bildschirmübertragung
def test_watching_a_screen_share(tmp_path, monkeypatch):
    """Ein nachgebauter Sender überträgt per WebRTC, dazwischen steckt ein nachgebauter Server."""
    aiortc = pytest.importorskip("aiortc")
    import av

    class Red(aiortc.VideoStreamTrack):
        async def recv(self):
            pts, tb = await self.next_timestamp()
            img = np.zeros((480, 640, 3), np.uint8)
            img[:, :, 2] = 200
            f = av.VideoFrame.from_ndarray(img, format="bgr24")
            f.pts, f.time_base = pts, tb
            return f

    coach, bot, _ = _bot(tmp_path, monkeypatch)
    c = _online(bot.client)

    async def go():
        pc = aiortc.RTCPeerConnection(aiortc.RTCConfiguration(iceServers=[]))
        pc.addTrack(Red())
        calls = []

        async def command(name, **p):
            calls.append((name, p))
            if name == "joinstreamrequest" and not p["is_remove"]:
                await pc.setLocalDescription(await pc.createOffer())
                bot.streams.notify("notifyrespondjoinstreamrequest", [{"id": "s1", "clid": "9", "decision": "0"}])  # Fremder: zählt nicht
                bot.streams.notify("notifyrespondjoinstreamrequest",
                                   [{"id": "s1", "clid": "2", "decision": "1", "offer": pc.localDescription.sdp}])
            elif name == "streamsignaling":
                await pc.setRemoteDescription(aiortc.RTCSessionDescription(json.loads(p["json"])["args"]["answer"], "answer"))
            return []

        c.command = command
        with pytest.raises(TeamSpeakError, match="TeamSpeak-6"):
            await bot.watch()
        c.server["virtualserver_capability_extensions"] = "STREAM_P2P"
        with pytest.raises(TeamSpeakError, match="niemand"):
            await bot.watch()
        c.members[2].streaming = True
        bot._changed()
        await asyncio.sleep(0)
        assert ("requeststreaminfo", {"clid": 2}) in calls  # lief schon, bevor Yvara AI kam
        bot.streams.notify("notifystreaminfo", [{"id": "s1", "clid": "2", "name": "CoD"}])
        monkeypatch.setattr(stream, "ACTIVE", bot.streams)
        assert await bot.watch("daniel") == "Daniel" and coach.watch["source"] == "stream:teamspeak:Daniel"
        for _ in range(100):
            if (img := coach._watch_frame()) is not None:
                break
            await asyncio.sleep(0.1)
        assert img is not None and img.shape == (480, 640, 3) and img[100, 100, 2] > 150 > img[100, 100, 0] + 100
        assert coach.watch_seeing()[0] and bot.status()["streams"][0]["watching"]
        bot.streams.notify("notifystreamstopped", [{"id": "s1"}])
        await asyncio.sleep(0.05)
        ok, why = coach.watch_seeing()
        assert not ok and "beendet" in why  # sagt ehrlich, dass kein Bild mehr kommt
        coach.set_watch(False, announce=False)
        await asyncio.sleep(0.05)
        await pc.close()

    asyncio.run(go())


# ------------------------------------------------------------------ App
def test_settings_never_reveal_passwords(tmp_path, monkeypatch):
    coach, bot, _ = _bot(tmp_path, monkeypatch, password="geheim-123")
    monkeypatch.setattr("coach.web.server.save_user_value", lambda cfg, k, v: cfg.set_path(k, v))
    ui = WebUI(coach.cfg, coach, FakeTTS())

    async def refuse():
        raise TeamSpeakError("Der TeamSpeak-Server antwortet nicht")

    async def go():
        async with TestClient(TestServer(ui.app)) as c:
            async def post(url, **body):
                r = await c.post(url, json=body)
                return r.status, await r.json()

            text = await (await c.get("/api/teamspeak")).text()
            assert "geheim-123" not in text and json.loads(text)["settings"]["has_password"]
            assert "geheim-123" not in await (await c.get("/api/state")).text()
            assert (await post("/api/teamspeak", address="a b"))[0] == 400
            assert (await post("/api/teamspeak", address=" ts.neu.de ", auto_connect=True))[0] == 200
            assert bot.opt("address") == "ts.neu.de" and bot.opt("password") == "geheim-123" and bot.opt("auto_connect") is True
            bot.connect = refuse
            status, body = await post("/api/teamspeak/connect", on=True)
            assert status == 502 and "antwortet nicht" in body["error"]
            assert (await post("/api/teamspeak/watch", person="Max"))[0] == 502
            assert (await c.get("/static/teamspeak.js")).status == 200

    asyncio.run(go())
