import asyncio
import json
import time

import pytest
from aiohttp.test_utils import TestClient, TestServer

from coach.config import Config
from coach.knowledge_sync import KnowledgeSync, SyncError
from coach.study.library import Library
from coach.study.merge import export_bundle, merge_bundle
from tests.test_sync import _free_port


@pytest.fixture(autouse=True)
def _no_config_file(monkeypatch):
    monkeypatch.setattr("coach.knowledge_sync.save_user_value", lambda c, k, v: c.set_path(k, v))


def _lib(tmp_path, name, *lessons, url="") -> Library:
    lib = Library(tmp_path / f"{name}.db")
    sid = lib.add_source("url", url or f"https://youtu.be/{name}", f"Video {name}")
    lib.add_lessons(sid, 5.0, [{"mode": "hardpoint", "map": "Hacienda", "lesson": x, "tags": ["rotation"]} for x in lessons])
    lib.update_source(sid, status="done", progress=1.0)
    return lib


def _both(a, b):
    """Ein Abgleich, wie ihn das Protokoll macht."""
    pa, pb = export_bundle(a), export_bundle(b)
    return merge_bundle(a, json.loads(json.dumps(pb))), merge_bundle(b, json.loads(json.dumps(pa)))


def _content(lib):
    b = export_bundle(lib)
    for rows in b.values():
        for r in rows:
            r.pop("id", None), r.pop("source_id", None)
    return {k: sorted(json.dumps(r, sort_keys=True) for r in v) for k, v in b.items()}


def test_merge_both_ways_without_loss_or_duplicates(tmp_path):
    mac, pc = _lib(tmp_path, "mac", "Früh rotieren", "Spawns halten"), _lib(tmp_path, "pc", "Trades spielen")
    mac.add_idea("Yvara Main", {"name": "Split", "mode": "snd", "map": "X", "concept": "…"})
    pc.add_player_notes(1, 3.0, [{"player": "Shotzzy", "observation": "slidet früh", "good": True}])
    got, sent = _both(mac, pc)
    assert (got["lessons"], got["player_notes"], sent["lessons"], sent["ideas"]) == (1, 1, 2, 1)
    assert mac.count() == pc.count() == 3 and _content(mac) == _content(pc)
    # Lektionen hängen am richtigen Video, obwohl beide Geräte dieselbe id 1 vergeben hatten
    for lib in (mac, pc):
        tops = {h["title"]: {x["lesson"] for x in h["top"]} for h in lib.history()}
        assert tops == {"Video mac": {"Früh rotieren", "Spawns halten"}, "Video pc": {"Trades spielen"}}
    assert not any(any(s.values()) for s in _both(mac, pc))  # nochmal: nichts Neues


def test_deleted_stays_deleted_on_both(tmp_path):
    mac, pc = _lib(tmp_path, "mac", "Gut", "Falsch"), _lib(tmp_path, "pc")
    pc.add_callout("Hacienda", "Bar", "A1")
    _both(mac, pc)
    mac.delete_lesson(next(x["id"] for x in mac.lessons() if x["lesson"] == "Falsch"))
    mac.delete_callout(mac.callouts()[0]["id"])
    got, sent = _both(mac, pc)
    assert sent["deleted"] == 2 and got["lessons"] == got["callouts"] == 0
    assert [x["lesson"] for x in pc.lessons()] == ["Gut"] and pc.callouts() == mac.callouts() == []
    time.sleep(0.01)
    pc.add_callout("Hacienda", "bar", "B2")  # neu angelegt -> gilt wieder
    _both(mac, pc)
    assert mac.callouts()[0]["zone"] == "B2"


def test_callouts_and_playbooks_converge(tmp_path):
    mac, pc = _lib(tmp_path, "mac"), _lib(tmp_path, "pc")
    mac.add_callout("Hacienda", "Bar", "A1", ["Theke"], source="manual")
    pc.add_callout("hacienda", "bar", "C9", ["Tresen"], note="oben", source="learned")
    mac.set_playbook("hardpoint", {"summary": "klein"}, 3)
    pc.set_playbook("hardpoint", {"summary": "groß"}, 40)
    _both(mac, pc)
    for lib in (mac, pc):
        c = lib.callouts("Hacienda")
        assert len(c) == 1 and c[0]["zone"] == "A1" and c[0]["note"] == "oben" and set(c[0]["aliases"]) == {"Theke", "Tresen"}
        assert lib.playbook("hardpoint")["summary"] == "groß"


def test_running_video_waits_and_watched_video_is_not_repeated(tmp_path):
    mac, pc = _lib(tmp_path, "mac", "Fertig"), _lib(tmp_path, "pc")
    live = mac.add_source("url", "https://youtu.be/live", "läuft noch")
    mac.add_lessons(live, 1.0, [{"mode": "snd", "lesson": "Halb"}])
    assert pc.enqueue("https://youtu.be/mac", "Video mac")
    merge_bundle(pc, export_bundle(mac, active_source=live))
    assert [x["lesson"] for x in pc.lessons()] == ["Fertig"] and pc.next_queued() is None
    mac.update_source(live, status="done")
    assert merge_bundle(pc, export_bundle(mac))["lessons"] == 1


def test_broken_bundle_changes_nothing_or_is_cleaned(tmp_path):
    lib = _lib(tmp_path, "mac", "Gut")
    with pytest.raises(ValueError):
        merge_bundle(lib, ["kaputt"])
    stats = merge_bundle(lib, {"lessons": [{"ts": "x", "lesson": {"a": 1}, "tags": "kein json", "confidence": None}, 7],
                               "ideas": [{"name": "x", "data": "[]"}], "playbooks": "nein", "sources": None})
    assert stats["lessons"] == 1 and stats["ideas"] == 0
    assert all(isinstance(x["lesson"], str) and isinstance(x["confidence"], float) for x in lib.lessons())


def _node(lib, port, own_code, **cfg):
    return KnowledgeSync(Config({"knowledge_sync": {"enabled": True, "port": port, **cfg}}), lambda: lib, code=own_code)


def test_button_over_network_pairs_both_devices(tmp_path):
    port = _free_port()
    a, b = _lib(tmp_path, "mac", *[f"Lektion {i} äöü" for i in range(3000)]), _lib(tmp_path, "pc", "Trades spielen")
    pc = _node(b, port, "654321")
    mac = _node(a, port, "123456", host="127.0.0.1", code="000000")

    async def go():
        await pc.start()
        with pytest.raises(SyncError, match="Kopplungs-Code"):
            await mac.sync()
        assert a.count() == 3000 and b.count() == 1 and not pc.paired  # falscher Code: nichts passiert
        await mac.configure(code="654321")
        mac._server = object()  # MacBook wartet auch selbst (auf einem Testrechner ist der Port schon belegt)
        res = await mac.sync()
        assert res["got"]["lessons"] == 1 and res["sent"]["lessons"] == 3000
        assert a.count() == b.count() == 3001 and _content(a) == _content(b)
        assert pc.paired and pc.c("code") == "123456" and pc.last["got"]["lessons"] == 3000
        await pc.stop()
        with pytest.raises(SyncError, match="nicht erreichbar"):
            await mac.sync()
        assert not mac.busy

    asyncio.run(go())


def test_wrong_codes_lock_and_internet_is_refused(tmp_path):
    ks = _node(_lib(tmp_path, "x"), 1, "123456")
    bad = {"hello": "yvara-wissen", "v": 1, "code": "000000"}
    assert [ks._check("192.168.1.9", bad) for _ in range(6)] == ["code"] * 5 + ["locked"]
    good = {**bad, "code": "123456"}
    assert ks._check("192.168.1.9", good) == "locked" and ks._check("192.168.1.8", good) == ""
    assert ks._check("192.168.1.8", {**good, "v": 2}) == "version" and ks._check("192.168.1.8", []) == "code"
    with pytest.raises(SyncError, match="Heimnetz"):
        asyncio.run(ks.configure(host="8.8.8.8"))


def test_listens_only_when_enabled(tmp_path):
    ks = _node(_lib(tmp_path, "x"), _free_port(), "123456", enabled=False)

    async def go():
        await ks.start()
        assert not ks.status()["listening"] and ks.status()["code"] == ""
        await ks.configure(enabled=True)
        assert ks.status()["listening"] and ks.status()["code"] == "123456"
        await ks.configure(enabled=False)
        assert not ks.status()["listening"]

    asyncio.run(go())


def test_web_button(tmp_path, monkeypatch):
    from coach.web.server import WebUI
    from tests.test_core import _coach
    from tests.test_web import FakeTTS

    coach = _coach(tmp_path, monkeypatch)
    port = _free_port()
    coach.library, other = _lib(tmp_path, "mac", "A"), _lib(tmp_path, "pc", "B")
    coach.cfg["knowledge_sync"] = {"enabled": False, "port": port}
    coach.knowledge_sync = KnowledgeSync(coach.cfg, lambda: coach.library, code="123456")
    ui = WebUI(coach.cfg, coach, FakeTTS())

    async def go():
        pc = _node(other, port, "654321")
        await pc.start()
        async with TestClient(TestServer(ui.app)) as c:
            assert not (await (await c.get("/api/knowledge")).json())["paired"]
            assert (await c.post("/api/knowledge/sync", json={})).status == 409
            assert (await c.post("/api/knowledge", json={"code": "12ab"})).status == 400
            r = await (await c.post("/api/knowledge", json={"host": " 127.0.0.1 ", "code": "654321"})).json()
            assert r["ok"] and r["paired"]
            r = await (await c.post("/api/knowledge/sync", json={})).json()
            assert r["ok"] and r["got"]["lessons"] == r["sent"]["lessons"] == 1
            assert (await (await c.get("/api/library")).json())["count"] == 2
        await pc.stop()

    asyncio.run(go())
