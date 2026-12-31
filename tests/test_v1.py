"""Version 1.0: Selbstlernen, eigene Funktionen, Team-Werkzeuge, Sicherungen und ihre Oberfläche."""
import asyncio
import datetime as dt
import json
import sqlite3
import zipfile

import numpy as np
import pytest
from aiohttp.test_utils import TestClient, TestServer

from coach import backup, extras, learning
from coach.plugins import PluginManager, check_code
from coach.web.server import WebUI
from tests.test_core import _coach
from tests.test_web import FakeTTS


class ScriptLLM:
    """Antwortet je nach Schema mit vorbereiteten Daten."""

    def __init__(self, **by_key):
        self.by_key, self.calls = by_key, []

    async def ask(self, system, content, schema=None, **kw):
        self.calls.append((system, content))
        for key, val in self.by_key.items():
            if key in (schema or {}).get("properties", {}) or (schema is None and key == "text"):
                return val
        return None


def _learner(tmp_path, monkeypatch, **llm):
    coach = _coach(tmp_path, monkeypatch)
    coach.llm = ScriptLLM(**llm)
    coach.learner = learning.SelfLearner(coach.cfg, coach, tmp_path / "learning.db")
    return coach, coach.learner


# ------------------------------------------------------------------ Selbstlernen
def test_correction_is_kept_and_reaches_the_prompt(tmp_path, monkeypatch):
    assert learning.is_correction("Nein, das stimmt nicht, das ist der dritte Hill")
    assert not learning.is_correction("Wie spielen wir den dritten Hill?")
    coach, ln = _learner(tmp_path, monkeypatch, is_correction={"is_correction": True, "fact": "Auf Raid ist Laundry der dritte Hill."})
    assert asyncio.run(ln.learn_correction("Nein, Laundry ist der dritte Hill", "Der zweite", "de"))
    assert "Laundry" in coach.corrections()[0] and ln.status()["corrections"][0]["text"].startswith("Auf Raid")
    coach.llm = ScriptLLM(is_correction={"is_correction": False, "fact": ""})
    assert asyncio.run(ln.learn_correction("Nein danke", "", "de")) == ""
    assert ln.counts()["korrekturen"] == 1


def test_gaps_become_search_queries_once(tmp_path, monkeypatch):
    gap = {"topic": "SnD-Retakes", "why": "drei Fragen dazu", "query": "snd retake guide"}
    coach, ln = _learner(tmp_path, monkeypatch, gaps={"gaps": [gap, gap]})
    assert asyncio.run(ln.find_gaps()) == 0  # ohne Fragen und Ergebnisse nichts erfinden
    ln.note_question("Wie spielen wir den Retake auf B?")
    assert asyncio.run(ln.find_gaps()) == 1  # doppeltes Thema nur einmal
    assert ln.take_gap_queries() == ["snd retake guide"] and ln.take_gap_queries() == []


def test_tidy_archives_only_checked_ids_and_can_be_undone(tmp_path, monkeypatch):
    coach, ln = _learner(tmp_path, monkeypatch)
    db = coach.db
    good = "Max spielt am liebsten SMG auf kleinen Maps"
    db.add_memory(good, "chat")
    db.add_memory("Max spielt am liebsten SMG auf ganz kleinen Maps", "chat")
    db.add_memory("Max spielt am liebsten SMG auf kleinen Maps, von Hand", "manual")
    a, b = sorted(m["id"] for m in db.memories() if m["source"] == "chat")
    invented = {"merge": [{"ids": [a, b], "text": "Max hasst Sniper und wechselt 2027 zum AR"}], "outdated": [{"id": b, "newer_id": a}]}
    coach.llm = ScriptLLM(merge=invented)
    assert asyncio.run(ln.tidy_memory())["merged"] == 0 and len(db.memories()) == 3  # Erfundenes und „älter gewinnt“ verworfen
    ln.put("tidy_seen:" + coach.team.slug, [])
    coach.llm = ScriptLLM(merge={"merge": [{"ids": [a, b, 999], "text": good}], "outdated": []})
    assert asyncio.run(ln.tidy_memory())["merged"] == 2
    assert len(db.memories()) == 2 and any(m["source"] == "manual" for m in db.memories())
    assert len(db.archived_memories()) == 2 and db.restore_memory(db.archived_memories()[0]["id"])
    assert len(db.archived_memories()) == 1


def test_run_once_waits_for_match_but_button_forces(tmp_path, monkeypatch):
    coach, ln = _learner(tmp_path, monkeypatch, gaps={"gaps": []})
    coach.tracker.state.active = True
    assert asyncio.run(ln.run_once()) == {}
    assert set(asyncio.run(ln.run_once(force=True))) == {"gaps", "tidy"}
    assert ln.growth() and not ln.busy


# ------------------------------------------------------------------ Werkstatt
CODE = '''from coach.plugin_api import command, on, tool
NAME = "Test"
@command("hallo welt")
def hallo(ctx, text):
    ctx.store["n"] = ctx.store.get("n", 0) + 1
    ctx.store.save()
    return f"Hi {text} {ctx.store['n']}"
@on("match_end")
def ende(ctx, data):
    ctx.store["won"] = data["won"]
@tool("addiere", "zwei Zahlen", {"a": "Zahl", "b": "Zahl"})
def addiere(ctx, a, b):
    return int(a) + int(b)
@command("kaputt")
def kaputt(ctx, text):
    return 1 / 0
'''


def test_plugin_lifecycle(tmp_path, monkeypatch):
    coach = _coach(tmp_path, monkeypatch)

    async def go():
        pm = coach.plugins = PluginManager(coach.cfg, coach, tmp_path / "plugins")
        assert pm.save("test", CODE)["ok"]
        assert await pm.command("hallo welt Max") is None  # gespeichert heißt nicht eingeschaltet
        ask = pm.enable("test")
        assert ask["confirm"] and not pm.active
        assert not pm.enable("test", True, "falsch")["ok"]
        assert pm.enable("test", True, ask["sha"])["ok"]
        assert await pm.command("Hallo Welt, Max") == "Hi Max 1"
        assert await pm.call_tool("addiere", {"a": "2", "b": "3"}) == "5" and await pm.call_tool("fremd", {}) is None
        pm.emit("match_end", won=True)
        await asyncio.sleep(0.1)
        assert pm.active["test"].ctx.store["won"] is True
        assert "Fehler" in await pm.command("kaputt")
        assert "Zeile" in pm.problems["test"]
        # Neustart: läuft weiter, solange der Inhalt gleich ist
        pm2 = PluginManager(coach.cfg, coach, tmp_path / "plugins")
        pm2.load_all()
        assert await pm2.command("hallo welt Max") == "Hi Max 2"
        # Von außen geändert: bleibt aus, bis der Nutzer neu zustimmt
        pm2.path("test").write_text(CODE + "\n# neu\n", encoding="utf-8")
        pm3 = PluginManager(coach.cfg, coach, tmp_path / "plugins")
        pm3.load_all()
        assert not pm3.active and pm3.list()[0]["changed"]
        for bad in ("../x", "a/b", ""):
            with pytest.raises((ValueError, OSError)):
                pm3.read(bad)

    asyncio.run(go())


def test_plugin_check_finds_risks_and_errors():
    assert not check_code("def x(:\n")["ok"]
    risky = check_code("import os\nfrom coach.plugin_api import command\n@command('x')\ndef x(ctx, t):\n    os.remove('a')\n")
    assert risky["risks"]


def test_all_examples_load(tmp_path, monkeypatch):
    coach = _coach(tmp_path, monkeypatch)

    async def go():
        pm = PluginManager(coach.cfg, coach, tmp_path / "p")
        assert len(pm.examples()) == 5
        for ex in pm.examples():
            assert pm.save(ex["name"], ex["code"])["ok"], ex["name"]
            assert pm.enable(ex["name"], True, pm.enable(ex["name"])["sha"])["ok"], ex["name"]

    asyncio.run(go())


def test_ai_draft_is_not_saved_or_run(tmp_path, monkeypatch):
    coach = _coach(tmp_path, monkeypatch)
    coach.llm = ScriptLLM(text="Hier:\n```python\n" + CODE + "```")
    pm = PluginManager(coach.cfg, coach, tmp_path / "p")
    d = asyncio.run(pm.draft("Sag Hallo"))
    assert d["check"]["ok"] and d["name"] == "test" and pm.list() == [] and not pm.active


# ------------------------------------------------------------------ Team-Werkzeuge
def test_when_parsing():
    now = dt.datetime(2026, 12, 31, 18, 0)  # Donnerstag
    p = lambda s: extras.parse_when(s, now)  # noqa: E731
    assert p("Scrim gegen Atlas morgen um 20 Uhr") == (dt.datetime(2027, 1, 1, 20), "Scrim gegen Atlas")
    assert p("Training 20:30")[0] == dt.datetime(2026, 12, 31, 20, 30)
    assert p("Training um 17 Uhr")[0] == dt.datetime(2027, 1, 1, 17)
    assert p("Liga am 5.1. um 19 Uhr")[0] == dt.datetime(2027, 1, 5, 19)
    assert p("Liga am Samstag um 19 Uhr")[0] == dt.datetime(2027, 1, 2, 19)
    assert p("Liga am 31.2. um 19 Uhr") is None and p("Scrim morgen") is None


def test_voice_tools_and_guest_cannot_write(tmp_path, monkeypatch):
    coach = _coach(tmp_path, monkeypatch)
    run = lambda t, **k: asyncio.run(extras.handle(coach, t, "de", **k))  # noqa: E731
    assert "Player1" in run("Ziel für Player1: öfter traden")
    assert coach.db.goals()[0]["goal"] == "öfter traden"
    assert "Atlas" in run("Termin Scrim gegen Atlas morgen um 20 Uhr") and coach.db.upcoming()[0]["opponent"] == "Atlas"
    assert run("Ziel für Player1: Quatsch", write=False) is None and len(coach.db.goals()) == 1
    assert run("Veto gegen Atlas") and run("Wie geht es dir?") is None


def test_scoreboard_saved_once_per_match(tmp_path, monkeypatch):
    coach = _coach(tmp_path, monkeypatch)
    row = {"name": "PIayer1", "ours": True, "kills": 20, "deaths": 10, "objective": 60}
    coach.llm = ScriptLLM(is_scoreboard={"is_scoreboard": True, "players": [row]})
    img = np.zeros((90, 160, 3), np.uint8)
    for _ in range(2):
        assert asyncio.run(extras.read_scoreboard(coach, img, 7))
    kd = coach.db.player_kd()
    assert kd[0]["kd"] == 2.0 and kd[0]["maps"] == 1


# ------------------------------------------------------------------ Sicherungen
def test_backup_roundtrip_and_traversal(tmp_path):
    db = tmp_path / "data/teams/a/coach.db"
    db.parent.mkdir(parents=True)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE t (x)"), con.execute("INSERT INTO t VALUES (1)"), con.commit()
    (tmp_path / ".env").write_text("DISCORD_TOKEN=geheim")
    b = backup.create("manuell", tmp_path)
    assert ".env" not in zipfile.ZipFile(b).namelist()
    con.execute("UPDATE t SET x=2"), con.commit(), con.close()
    with zipfile.ZipFile(b, "a") as z:
        z.writestr("../boese.txt", "x")
        z.writestr("coach/app.py", "x")
    backup.request_restore(b.name, tmp_path)
    assert backup.apply_pending(tmp_path) == b.name and backup.apply_pending(tmp_path) == ""
    con = sqlite3.connect(db)
    assert con.execute("SELECT x FROM t").fetchone()[0] == 1
    con.close()
    assert not (tmp_path.parent / "boese.txt").exists() and not (tmp_path / "coach").exists()
    assert any("_vorher" in x["name"] for x in backup.listing(tmp_path))
    with pytest.raises(ValueError):
        backup.get("../../etc/passwd", tmp_path)


# ------------------------------------------------------------------ Oberfläche
def test_v1_web_api(tmp_path, monkeypatch):
    coach, _ = _learner(tmp_path, monkeypatch, gaps={"gaps": []})
    coach.plugins = PluginManager(coach.cfg, coach, tmp_path / "plugins")
    monkeypatch.setattr("coach.web.server.save_user_value", lambda cfg, k, v: cfg.set_path(k, v))
    made = []
    monkeypatch.setattr(backup, "create", lambda kind: made.append(kind) or tmp_path / "yvara_x.zip")
    ui = WebUI(coach.cfg, coach, FakeTTS())

    async def go():
        async with TestClient(TestServer(ui.app)) as c:
            async def call(method, url, body=None):
                r = await c.request(method, url, json=body)
                return r.status, await r.json()

            page = await (await c.get("/")).text()
            assert "/static/v1.js" in page and (await c.get("/static/v1.js")).status == 200
            assert (await call("GET", "/api/learning"))[1]["enabled"] is True
            await call("POST", "/api/learning/enabled", {"on": False})
            assert (await call("GET", "/api/learning"))[1]["enabled"] is False
            assert (await call("POST", "/api/learning/restore", {"id": 99}))[0] == 404

            assert (await call("POST", "/api/plugins", {"name": "Hallo Test", "code": CODE, "new": True}))[1]["name"] == "hallo_test"
            assert (await call("POST", "/api/plugins", {"name": "Hallo Test", "code": CODE, "new": True}))[0] == 409
            _, ask = await call("POST", "/api/plugins/hallo_test/enable", {})
            assert ask["confirm"] and not ask["ok"]
            assert (await call("POST", "/api/plugins/hallo_test/enable", {"confirmed": True, "sha": ask["sha"]}))[1]["ok"]
            assert (await call("GET", "/api/plugins"))[1]["plugins"][0]["on"]
            assert (await call("DELETE", "/api/plugins/hallo_test"))[1]["ok"] and not coach.plugins.active
            assert (await call("GET", "/api/plugins/..%2Fconfig"))[0] == 404

            await call("POST", "/api/goals", {"player": "Player1", "goal": "traden"})
            gid = (await call("GET", "/api/goals"))[1][0]["id"]
            await call("POST", "/api/goals", {"id": gid, "status": "geschafft"})
            assert (await call("GET", "/api/goals"))[1][0]["status"] == "geschafft"
            soon = (dt.datetime.now() + dt.timedelta(days=1)).isoformat(timespec="minutes")
            assert (await call("POST", "/api/schedule", {"title": "Scrim", "at": soon}))[1]["ok"]
            assert (await call("POST", "/api/schedule", {"title": "Alt", "at": "2020-01-01T10:00"}))[0] == 400
            assert len((await call("GET", "/api/schedule"))[1]) == 1
            assert (await call("GET", "/api/veto?opponent=Atlas"))[1]["text"]
            assert (await call("POST", "/api/scoreboard", {}))[0] == 409  # kein Bild
            assert (await call("POST", "/api/backups", {}))[1]["ok"] and made == ["manuell"]
            assert (await call("POST", "/api/backups/restore", {"name": "x"}))[0] == 400

    asyncio.run(go())
    json.dumps(coach.learner.status())
