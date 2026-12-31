import asyncio
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from coach.web.server import WebUI, _strip_md
from tests.test_core import _coach


class FakeTTS:
    async def synth(self, text, lang):
        p = Path("data/tts_cache/0123456789abcdef.wav")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"RIFF")
        return p


def test_web_api_flow(tmp_path, monkeypatch):
    coach = _coach(tmp_path, monkeypatch)
    monkeypatch.setattr("coach.web.server.save_user_value", lambda cfg, k, v: cfg.set_path(k, v))
    ui = WebUI(coach.cfg, coach, FakeTTS())

    async def go():
        async with TestClient(TestServer(ui.app)) as c:
            r = await c.get("/")
            assert r.status == 200 and "Yvara AI" in await r.text()
            st = await (await c.get("/api/state")).json()
            assert st["name"] == "Vyra" and st["team"]["name"] == "Yvara Main"
            assert st["coaching_mode"] == "talk" and st["llm"]["provider"] == "ollama"

            assert (await (await c.post("/api/mode", json={"mode": "observe", "announce": False})).json())["mode"] == "observe"
            assert (await c.post("/api/mode", json={"mode": "quatsch"})).status == 400
            les = await (await c.post("/api/lesson", json={"topic": "B-Retake"})).json()
            assert les["ok"] and (await (await c.get("/api/state")).json())["lesson"]["idx"] == 0
            await c.post("/api/lesson", json={"action": "next"})
            assert (await (await c.get("/api/state")).json())["lesson"]["idx"] == 1
            await c.post("/api/lesson", json={"action": "stop"})

            from coach.study.library import Library
            coach.library = Library(tmp_path / "lib.db")
            assert (await c.post("/api/callouts", json={"map": "Munition", "name": "Top Bridge", "zone": "C2",
                                                       "aliases": "Brücke oben, TB"})).status == 200
            co = await (await c.get("/api/callouts?map=Munition")).json()
            assert co["callouts"][0]["aliases"] == ["Brücke oben", "TB"] and "munition" in co["maps"]
            await c.delete(f"/api/callouts/{co['callouts'][0]['id']}")
            assert (await (await c.get("/api/callouts?map=Munition")).json())["callouts"] == []


            res = await (await c.post("/api/chat", json={"text": "Wie spielen wir B?", "speak": True})).json()
            assert res["reply"] and res["audio"] == "/audio/0123456789abcdef.wav"
            sessions = await (await c.get("/api/sessions")).json()
            assert sessions[0]["title"] == "Wie spielen wir B?"
            msgs = await (await c.get(f"/api/sessions/{res['session_id']}")).json()
            assert len(msgs) == 2

            mems = await (await c.get("/api/memories")).json()
            assert mems and mems[0]["text"].startswith("Player1")

            t = await (await c.post("/api/teams", json={"name": "Yvara Z8", "players": [{"ingame": "Z8One", "role": "SMG"}]})).json()
            assert t["slug"] == "yvara-z8"
            assert (await (await c.post("/api/teams/activate", json={"slug": "yvara-z8"})).json())["ok"]
            st = await (await c.get("/api/state")).json()
            assert st["team"]["name"] == "Yvara Z8" and st["team"]["players"][0]["ingame"] == "Z8One"
            assert await (await c.get("/api/memories")).json() == []  # eigenes Gedächtnis

            await c.post("/api/settings", json={"coach.name": "Kairo", "web.research": True})
            assert (await (await c.get("/api/state")).json())["name"] == "Kairo"
            assert not coach.cfg.get_path("web.research")  # Websuche gesperrt ohne privacy.allow_web_search

            await c.post("/api/match/start", json={"mode": "snd", "map": "MapA", "opponent": "TeamX"})
            st = await (await c.get("/api/state")).json()
            assert st["match"]["active"] and st["match"]["mode"] == "snd"
            r = await (await c.post("/api/teams/activate", json={"slug": "yvara-main"})).json()
            assert r["ok"] is False  # kein Wechsel während Match

            await c.post("/api/focus", json={"player": "Z8One"})
            assert (await (await c.get("/api/state")).json())["focus"] == "Z8One"
            assert (await c.get("/audio/../../etc/passwd")).status == 404

            await c.post("/api/settings", json={"llm.provider": "ollama", "llm.local_model": "gemma3:12b"})
            assert coach.llm.model == "gemma3:12b"

    asyncio.run(go())


def test_strip_md():
    assert "#" not in _strip_md("## Plan\n- **Rotiert** früh")


def test_team_create_rename_and_errors(tmp_path, monkeypatch):
    coach = _coach(tmp_path, monkeypatch)
    ui = WebUI(coach.cfg, coach, FakeTTS())

    async def go():
        async with TestClient(TestServer(ui.app)) as c:
            r = await c.post("/api/teams", json={"name": "Yvara Z8", "create": True})
            z8 = await r.json()
            assert r.status == 200 and z8["ok"] and z8["slug"] == "yvara-z8"
            r = await c.post("/api/teams", json={"name": "yvara z8", "create": True})
            assert r.status == 409 and "schon" in (await r.json())["error"]
            r = await c.post("/api/teams", json={"name": "  "})
            assert r.status == 400
            a = await (await c.post("/api/teams/activate", json={"slug": "yvara-z8"})).json()
            assert a["ok"] and a["team"]["name"] == "Yvara Z8" and coach.team.slug == "yvara-z8"
            assert (await c.post("/api/teams/activate", json={"slug": "gibtsnicht"})).status == 404
            # Umbenennen legt KEIN neues Team an
            r = await c.post("/api/teams", json={"slug": "yvara-z8", "name": "Yvara Academy", "players": [{"ingame": "A", "role": "AR"}]})
            assert r.status == 200
            names = [t["name"] for t in coach.teams.list()]
            assert "Yvara Academy" in names and "Yvara Z8" not in names and len(names) == 2
            r = await c.post("/api/teams", json={"slug": "yvara-z8", "name": "Yvara Main"})
            assert r.status == 409

    asyncio.run(go())


def test_desktop_icon_and_command(tmp_path, monkeypatch):
    from coach import desktop

    ico = desktop.make_icon(tmp_path / "v.ico")
    assert ico.exists() and ico.stat().st_size > 1000
    monkeypatch.setattr(desktop.sys, "platform", "linux")
    monkeypatch.setattr(desktop, "_linux_browsers", lambda: ["/usr/bin/chromium"])
    cmd = desktop.app_window_command("http://127.0.0.1:8765")
    assert cmd[0] == "/usr/bin/chromium" and "--app=http://127.0.0.1:8765" in cmd


def test_brain_status_blocks_autolearn(tmp_path, monkeypatch):
    coach = _coach(tmp_path, monkeypatch)

    async def bad():
        return False, "Ollama läuft nicht"
    coach.llm.check = bad
    coach.autolearn = type("AL", (), {"start": lambda *a, **k: None, "status": {}})()
    ui = WebUI(coach.cfg, coach, FakeTTS())

    async def go():
        async with TestClient(TestServer(ui.app)) as c:
            st = await (await c.get("/api/state")).json()
            assert st["brain"] == {"ok": False, "message": "Ollama läuft nicht"}
            r = await c.post("/api/autolearn", json={"topics": "x"})
            assert r.status == 409 and (await r.json())["error"] == "Ollama läuft nicht"

    asyncio.run(go())


def test_local_llm_check(tmp_path):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from coach.brain.local_llm import LocalLLM
    from tests.test_core import _cfg

    models = {"data": []}

    async def lst(_req):
        return web.json_response(models)

    async def go():
        app = web.Application()
        app.router.add_get("/v1/models", lst)
        async with TestServer(app) as srv:
            llm = LocalLLM(_cfg(llm={"provider": "ollama", "base_url": str(srv.make_url("/v1")), "local_model": "qwen3-vl:8b"}))
            ok, msg = await llm.check()
            assert not ok and "ollama pull qwen3-vl:8b" in msg
            models["data"] = [{"id": "qwen3-vl:8b"}]
            assert (await llm.check())[0]
        llm.base_url = "http://127.0.0.1:9/v1"
        ok, msg = await llm.check()
        assert not ok and "läuft nicht" in msg

    asyncio.run(go())


def test_desktop_prefers_chrome(tmp_path, monkeypatch):
    from coach import desktop

    monkeypatch.setattr(desktop, "WIN_PATHS", {k: v.replace("\\", "/") for k, v in desktop.WIN_PATHS.items()})
    pf = tmp_path / "pf"
    for k in ("chrome", "edge"):
        p = pf / desktop.WIN_PATHS[k]
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
    for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        monkeypatch.setenv(k, str(pf) if k == "PROGRAMFILES" else "")
    assert "chrome" in desktop._windows_browsers()[0].lower()
    assert "msedge" in desktop._windows_browsers("edge")[0].lower()


def test_logs_endpoint_hides_access_lines(tmp_path, monkeypatch):
    coach = _coach(tmp_path, monkeypatch)
    monkeypatch.setattr("coach.config.DATA_DIR", tmp_path)
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "vyra.log").write_text("a INFO aiohttp.access GET /api/state\nb INFO coach: Vyra bereit\n", encoding="utf-8")
    ui = WebUI(coach.cfg, coach, FakeTTS())

    async def go():
        async with TestClient(TestServer(ui.app)) as c:
            r = await (await c.get("/api/logs")).json()
            assert r["lines"] == ["b INFO coach: Vyra bereit"]
            st = await (await c.get("/api/state")).json()
            assert st["discord"] == {"enabled": False, "ready": False, "voice": ""}
    asyncio.run(go())


def test_app_call_turn_returns_spoken_reply(tmp_path, monkeypatch):
    import io
    import wave as _wave

    import numpy as np

    from coach.audio.stt import Transcript
    coach = _coach(tmp_path, monkeypatch)

    class FakeSTT:
        async def transcribe(self, audio, forced=None):
            assert len(audio) == 16000
            return Transcript("Wie geht es dir heute", "de", 0.9)
    coach.stt = FakeSTT()

    async def fake_cmd(text, lang):
        coach.say("Mir geht's gut, danke!", lang=lang)
    coach.on_command = fake_cmd
    ui = WebUI(coach.cfg, coach, FakeTTS())
    buf = io.BytesIO()
    with _wave.open(buf, "wb") as wf:
        wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(16000)
        wf.writeframes((np.zeros(16000) * 0).astype("<i2").tobytes())

    async def go():
        async with TestClient(TestServer(ui.app)) as c:
            from aiohttp import FormData
            fd = FormData(); fd.add_field("audio", buf.getvalue(), filename="c.wav", content_type="audio/wav")
            r = await (await c.post("/api/call", data=fd)).json()
            assert r["text"] == "Wie geht es dir heute" and r["replies"][0]["text"] == "Mir geht's gut, danke!"
            assert r["replies"][0]["audio"]  # erster Satz kommt gleich mit Ton
            assert coach._say_capture is None
            s = await (await c.post("/api/speak", json={"text": "Noch ein Satz.", "lang": "de"})).json()
            assert s["audio"].startswith("/audio/")
    asyncio.run(go())


def test_app_call_only_captures_its_own_sentences(tmp_path, monkeypatch):
    """Antwortet der Coach parallel aufs Mikro/Discord, darf das nicht im App-Call landen."""
    coach = _coach(tmp_path, monkeypatch)
    spoken = []
    coach.voice.say = lambda text, lang, **kw: spoken.append(text)
    started = None

    async def fake_cmd(text, lang):
        started.set()
        await asyncio.sleep(0.05)
        coach.say("Antwort im Call", lang=lang)

    async def go():
        nonlocal started
        started = asyncio.Event()
        coach.on_command = fake_cmd
        task = asyncio.create_task(coach.call_turn("hallo", "de"))
        await started.wait()
        coach.say("Antwort im Discord", lang="de")  # anderer Task, z. B. Mikro-Erkennung
        out = await task
        assert out == [("Antwort im Call", "de")]
        assert spoken == ["Antwort im Discord"]
    asyncio.run(go())


def test_parakeet_language_guess():
    from coach.audio.stt_parakeet import guess_language
    assert guess_language("Wie geht es dir heute, Alter?") == "de"
    assert guess_language("How are you doing today bro?") == "en"
    assert guess_language("Hardpoint P2 rotate") in ("de", "en")
    assert guess_language("Schön") == "de"


def test_window_close_quits_but_reload_does_not(tmp_path, monkeypatch):
    coach = _coach(tmp_path, monkeypatch)
    ui = WebUI(coach.cfg, coach, FakeTTS())
    ui.close_grace_s = 0.2
    quits = []
    ui.begin_shutdown = lambda: quits.append(1)

    async def go():
        async with TestClient(TestServer(ui.app)) as c:
            post = lambda wid, st: c.post("/api/window", data=f'{{"id": "{wid}", "state": "{st}"}}')  # noqa: E731
            await post("a", "open")
            await post("a", "closed")          # Neuladen: alte Seite weg …
            await post("b", "open")            # … neue sofort wieder da
            await asyncio.sleep(0.4)
            assert quits == []
            await post("c", "open")            # zweites Fenster
            await post("b", "closed")
            await asyncio.sleep(0.4)
            assert quits == []                 # eins ist noch offen
            await post("c", "closed")
            await asyncio.sleep(0.4)
            assert quits == [1]                # letztes Fenster zu -> beenden

    asyncio.run(go())


def test_window_close_respects_setting(tmp_path, monkeypatch):
    coach = _coach(tmp_path, monkeypatch)
    coach.cfg.set_path("desktop.quit_on_close", False)
    ui = WebUI(coach.cfg, coach, FakeTTS())
    ui.close_grace_s = 0.1
    quits = []
    ui.begin_shutdown = lambda: quits.append(1)

    async def go():
        async with TestClient(TestServer(ui.app)) as c:
            await c.post("/api/window", data='{"id": "a", "state": "open"}')
            await c.post("/api/window", data='{"id": "a", "state": "closed"}')
            await asyncio.sleep(0.3)
            assert quits == []

    asyncio.run(go())


def test_learning_badge_and_speech_training(tmp_path, monkeypatch):
    """Anzeige „lernt gerade“, Sprechtraining (A/B-Stimme, Wortschatz, 👍/👎) und Sprech-Regeln im Prompt."""
    coach = _coach(tmp_path, monkeypatch)
    saved = {}
    monkeypatch.setattr("coach.web.server.save_user_value", lambda cfg, k, v: (cfg.set_path(k, v), saved.__setitem__(k, v)))
    orig_ask = coach.llm.ask

    async def ask(system, content, **kw):
        if "speaking coach" in system:
            return {"phrases": [{"phrase": "Läuft bei dir", "use": "wenn etwas gut klappt"}]}
        if "SPEAKING PRACTICE" in system:
            return {"line": "Na Jungs, heute wird entspannt gezockt."}
        if "speaking rule" in system:
            return {"rule": "Antworte kürzer, höchstens zwei Sätze."}
        return await orig_ask(system, content, **kw)
    coach.llm.ask = ask

    class TTS(FakeTTS):
        engine = "piper"

        def speed(self, opts=None):
            return float((opts or {}).get("piper_speed") or 1.0)

        async def synth(self, text, lang, opts=None):
            return await super().synth(text, lang)

    ui = WebUI(coach.cfg, coach, TTS())

    async def go():
        async with TestClient(TestServer(ui.app)) as c:
            st = await (await c.get("/api/state")).json()
            assert st["learning"]["on"] is False
            coach.autolearn = type("AL", (), {"status": {"running": True, "message": "schaut: CDL VOD"}})()
            st = await (await c.get("/api/state")).json()
            assert st["learning"] == {"on": True, "kind": "fortbildung", "text": "schaut: CDL VOD"}

            v = await (await c.post("/api/speech/vocab", json={"lang": "de"})).json()
            assert v["ok"] and "Läuft bei dir" in v["phrases"][0]
            p = await (await c.post("/api/speech/practice", json={"lang": "de"})).json()
            assert p["line"].startswith("Na Jungs") and p["a"]["params"]["piper_speed"] == 1.0
            assert p["b"]["params"]["piper_speed"] != 1.0
            ch = await (await c.post("/api/speech/choose", json={"pick": "b", "params": p["b"]["params"],
                                                                "note": "zu lang", "line": p["line"]})).json()
            assert saved["tts.piper_speed"] == p["b"]["params"]["piper_speed"] and ch["rule"].startswith("Antworte kürzer")
            assert (await (await c.post("/api/speech/feedback", json={"good": True, "reply": "Easy, läuft bei uns."})).json())["ok"]
            sp = await (await c.get("/api/speech")).json()
            assert len(sp["rules"]) == 2 and len(sp["vocab"]) == 1
            # Sprech-Regeln und Wortschatz landen im Prompt, aber nicht doppelt im normalen Gedächtnis
            sys = coach._sys("Hi {name}.")
            assert "HOW YOU SHOULD SPEAK" in sys and "Antworte kürzer" in sys and "Läuft bei dir" in sys
            assert not any("Antworte kürzer" in m for m in coach.db.relevant_memories("kürzer antworte"))

    asyncio.run(go())


def test_conversation_mode_is_general_assistant(tmp_path, monkeypatch):
    coach = _coach(tmp_path, monkeypatch)
    assert coach.mode == "talk"
    sid = coach.db.new_session()
    asyncio.run(coach.chat(sid, "Kannst du mir ein Rezept für Pfannkuchen geben?"))
    assert "CONVERSATION MODE" in coach.llm.calls[-1][1]
    asyncio.run(coach.chat(sid, "Wie spielen wir Hardpoint auf der Map?"))
    assert "CONVERSATION MODE" not in coach.llm.calls[-1][1]
    coach.set_mode("live", announce=False)
    asyncio.run(coach.chat(sid, "Erzähl mir einen Witz"))
    assert "CONVERSATION MODE" not in coach.llm.calls[-1][1]


def test_speech_feedback_detected_in_talk(tmp_path, monkeypatch):
    from coach.brain.coach import SPEECH_FB_RE, _norm

    for t in ("Sag lieber Digga statt Kumpel", "du redest zu lang", "das klingt wie ein Roboter", "don't say mate", "too formal"):
        assert SPEECH_FB_RE.search(_norm(t)), t
    for t in ("Wie spät ist es?", "Wir spielen heute Hardpoint"):
        assert not SPEECH_FB_RE.search(_norm(t)), t


def test_browser_guard_blocks_foreign_sites():
    from coach.web.guard import browser_request_ok as ok
    from coach.web.server import LAN_PATHS

    host = "127.0.0.1:8765"
    assert ok("POST", "/api/settings", host, "http://127.0.0.1:8765", "same-origin")
    assert ok("POST", "/api/settings", host, None, None)  # z. B. Start-Skript / Tests ohne Browser
    assert ok("GET", "/api/memories", "localhost:8765", None, None)
    # CSRF: fremde Webseite schickt POST an den lokalen Server
    assert not ok("POST", "/api/settings", host, "https://evil.example", "cross-site")
    assert not ok("POST", "/api/settings", host, None, "cross-site")
    assert not ok("POST", "/api/settings", host, "null", None)
    assert not ok("POST", "/api/quit", host, "http://127.0.0.1:3000", "same-site")  # anderer Dienst auf localhost
    # DNS-Rebinding: fremder Hostname zeigt auf 127.0.0.1
    assert not ok("GET", "/api/memories", "evil.example:8765", None, None)
    assert not ok("POST", "/api/settings", "evil.example:8765", "http://evil.example:8765", "same-origin")
    # Overlay im Heimnetz bleibt per LAN-IP erreichbar
    assert ok("GET", "/overlay", "192.168.178.20:8765", None, None, LAN_PATHS)
    assert not ok("GET", "/api/memories", "192.168.178.20:8765", None, None, LAN_PATHS)


def test_web_rejects_csrf_and_remote_llm_url(tmp_path, monkeypatch):
    coach = _coach(tmp_path, monkeypatch)
    monkeypatch.setattr("coach.web.server.save_user_value", lambda cfg, k, v: cfg.set_path(k, v))
    ui = WebUI(coach.cfg, coach, FakeTTS())
    ui.swap_llm = lambda: None

    async def go():
        async with TestClient(TestServer(ui.app)) as c:
            r = await c.post("/api/settings", data='{"coach.name": "Hacked"}',
                             headers={"Origin": "https://evil.example", "Content-Type": "text/plain"})
            assert r.status == 403 and coach.cfg.get_path("coach.name") != "Hacked"
            r = await c.get("/api/state", headers={"Host": "evil.example:8765"})
            assert r.status == 403
            r = await c.post("/api/settings", json={"llm.base_url": "http://8.8.8.8/v1"})
            assert r.status == 400 and coach.cfg.get_path("llm.base_url") != "http://8.8.8.8/v1"
            r = await c.post("/api/settings", json={"llm.base_url": "http://192.168.178.30:11434/v1"})
            assert r.status == 200 and coach.cfg.get_path("llm.base_url") == "http://192.168.178.30:11434/v1"

    asyncio.run(go())


def test_local_llm_url():
    from coach.web.server import local_llm_url

    assert local_llm_url("http://localhost:11434/v1") and local_llm_url("http://127.0.0.1:1234/v1")
    assert local_llm_url("http://10.0.0.5:11434/v1") and local_llm_url("http://gaming-pc.local:11434/v1")
    assert not local_llm_url("http://8.8.8.8/v1") and not local_llm_url("https://evil.example/v1")
    assert not local_llm_url("file:///etc/passwd") and not local_llm_url("")


def test_updater_skips_zip_slip(tmp_path):
    import io
    import zipfile

    from coach.updater import apply_zip

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("repo-abc/coach/ok.py", "x = 1")
        zf.writestr("repo-abc/../../evil.py", "boom")
    target = tmp_path / "install"
    target.mkdir()
    res = apply_zip(buf.getvalue(), target)
    assert (target / "coach" / "ok.py").exists() and res["changed_files"] == 1
    assert not (tmp_path / "evil.py").exists() and not (tmp_path.parent / "evil.py").exists()


def test_study_rejects_foreign_sources():
    import pytest

    from coach.study.study import VIDEO_URL_RE

    assert VIDEO_URL_RE.match("https://www.youtube.com/watch?v=abc") and VIDEO_URL_RE.match("https://twitch.tv/videos/1")
    assert not VIDEO_URL_RE.match("http://192.168.0.1/admin") and not VIDEO_URL_RE.match("https://evil.example/youtube.com/")
    _ = pytest


def test_discord_admin_check():
    from types import SimpleNamespace as NS

    from coach.config import Config
    from coach.discord_bot import ADMIN_COMMANDS, is_coach_admin

    cfg = Config({"discord": {"admin_role": "Coach-Admin"}})
    guild = NS(owner_id=1)
    perms = lambda admin=False, manage=False: NS(administrator=admin, manage_guild=manage)  # noqa: E731
    owner = NS(id=1, name="boss", guild=guild, guild_permissions=perms(), roles=[])
    mod = NS(id=2, name="mod", guild=guild, guild_permissions=perms(manage=True), roles=[])
    coachrole = NS(id=3, name="cap", guild=guild, guild_permissions=perms(), roles=[NS(name="Coach-Admin", id=9)])
    guest = NS(id=4, name="guest", guild=guild, guild_permissions=perms(), roles=[NS(name="Spieler", id=8)])
    assert all(is_coach_admin(cfg, m) for m in (owner, mod, coachrole))
    assert not is_coach_admin(cfg, guest) and not is_coach_admin(cfg, None)
    assert {"coach update", "coach say", "learn video"} <= ADMIN_COMMANDS


def test_listen_toggle_and_cleanup_needs_confirmation(tmp_path, monkeypatch):
    coach = _coach(tmp_path, monkeypatch)
    ui = WebUI(coach.cfg, coach, FakeTTS())
    shut, ran = [], []
    monkeypatch.setattr(ui, "begin_shutdown", lambda: shut.append(1))
    monkeypatch.setattr("coach.cleanup.run", lambda parts: ran.append(parts) or {"ok": True, "freed": "1 GB", "errors": [],
                                                                             "quit": False, "freed_bytes": 1})

    async def go():
        async with TestClient(TestServer(ui.app)) as c:
            st = await (await c.get("/api/state")).json()
            assert st["listen"]["mode"] == "auto" and not st["listen"]["active"]
            r = await (await c.post("/api/listen", json={"on": True})).json()
            assert r["listen"]["manual"] is True
            assert (await c.post("/api/cleanup", json={"parts": ["caches"], "confirm": "ja"})).status == 400
            assert ran == [] and shut == []
            r = await (await c.post("/api/cleanup", json={"parts": ["caches", "ollama"], "confirm": "löschen"})).json()
            assert r["quit"] and ran == [["caches", "ollama"]] and shut == [1]

    asyncio.run(go())


def test_api_errors_come_back_as_json_reason(tmp_path, monkeypatch):
    """Die App zeigt bei jeder fehlgeschlagenen Aktion den Grund – dafür muss die API ihn als JSON liefern."""
    coach = _coach(tmp_path, monkeypatch)
    ui = WebUI(coach.cfg, coach, FakeTTS())

    async def boom(request):
        raise RuntimeError("Datenbank gesperrt")
    ui.app.router.add_get("/api/_boom", boom)

    async def go():
        async with TestClient(TestServer(ui.app)) as c:
            r = await c.post("/api/mode", json={"mode": "quatsch"})
            assert r.status == 400
            assert (await r.json()) == {"ok": False, "error": "mode: talk | live | observe | teach | cast"}
            r = await c.get("/api/_boom")
            assert r.status == 500
            assert (await r.json())["error"] == "RuntimeError: Datenbank gesperrt"
            r = await c.get("/")  # normale Seiten bleiben unverändert
            assert r.status == 200 and "Yvara AI" in await r.text()
    asyncio.run(go())


def test_health_endpoint(tmp_path, monkeypatch):
    coach = _coach(tmp_path, monkeypatch)
    coach.discord_error = "Discord-Token ungültig"
    ui = WebUI(coach.cfg, coach, FakeTTS())

    async def go():
        async with TestClient(TestServer(ui.app)) as c:
            r = await (await c.get("/api/health?force=1")).json()
            assert any(p["key"] == "discord" for p in r["problems"])
    asyncio.run(go())
