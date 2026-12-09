"""Einzel-Coaching: Spieler-Beobachtungen aus Videos, Profile, Pro-Vorbilder, Start-VODs."""
import asyncio

import numpy as np

from coach.brain.coach import OWN_VOD_RE
from coach.study.library import Library, norm_role
from tests.test_core import _coach


def test_norm_role():
    assert norm_role("Main AR") == "ar"
    assert norm_role("SMG/Entry") == "smg"
    assert norm_role("flex") == "flex"
    assert norm_role("Sniper") == "sniper"
    assert norm_role("") == "unknown"
    assert norm_role("Kapitän") == "unknown"


def test_library_player_notes_and_role_models(tmp_path):
    lib = Library(tmp_path / "lib.db")
    n = lib.add_player_notes(1, 65, [
        {"player": "Player1", "role": "AR", "ours": True, "good": False, "observation": "zu weit vorne", "tip": "näher am Team"},
        {"player": "ProAR", "team": "OpTic", "role": "AR", "good": True, "observation": "hält Lane", "tip": "Lane halten", "confidence": 0.9},
        {"player": "ProSMG", "team": "FaZe", "role": "SMG", "good": True, "observation": "flankt", "tip": "früh flanken"},
        {"player": "", "observation": "ohne Namen"},
    ])
    assert n == 3
    assert lib.player_notes("player1")[0]["observation"] == "zu weit vorne"
    assert [r["player"] for r in lib.role_models("Main AR")] == ["ProAR"]
    assert {r["player"] for r in lib.role_models("Kapitän")} == {"ProAR", "ProSMG"}
    assert {r["player"] for r in lib.players_seen()} == {"Player1", "ProAR", "ProSMG"}


def test_enqueue_own_team_flag(tmp_path):
    lib = Library(tmp_path / "lib.db")
    assert lib.enqueue("https://www.twitch.tv/videos/1")
    assert not lib.enqueue("https://www.twitch.tv/videos/1", own_team=True)  # schon drin -> nur markieren
    assert lib.next_queued()["own_team"] == 1


def test_own_vod_phrases():
    assert OWN_VOD_RE.search("schau mal, das ist unser team https://twitch.tv/videos/1")
    assert OWN_VOD_RE.search("das bin ich im stream")
    assert OWN_VOD_RE.search("that's us playing")
    assert not OWN_VOD_RE.search("schau dir das turnier an")


def test_study_updates_player_profile_and_coaching(tmp_path, monkeypatch):
    from coach.study.study import Studier

    coach = _coach(tmp_path, monkeypatch)
    lib = Library(tmp_path / "lib.db")
    coach.library = lib
    base_ask = coach.llm.ask

    async def ask(system, content, **kw):
        res = await base_ask(system, content, **kw)
        if "players" in (kw.get("schema") or {}).get("properties", {}) and "lessons" in kw["schema"]["properties"]:
            res = {**res, "players": [
                {"player": "[YV] player1", "team": "Yvara", "role": "unknown", "good": False,
                 "observation": "peekt allein", "tip": "auf Trade warten", "confidence": 0.8},
                {"player": "ProAR", "team": "OpTic", "role": "ar", "good": True,
                 "observation": "hält die Lane", "tip": "Lane halten", "confidence": 0.9},
                {"player": "Unsicher", "role": "smg", "good": True, "observation": "?", "tip": "?", "confidence": 0.1},
            ]}
        return res if res is not None else None

    coach.llm.ask = ask

    class Cap:
        def grab(self):
            return np.zeros((72, 128, 3), np.uint8)

    coach.cfg.set_path("study.window_s", 0.2)
    coach.cfg.set_path("study.frames_per_window", 2)
    st = Studier(coach.cfg, coach.llm, lib, capture=Cap(), coach=coach)

    async def go():
        st.start("screen", "Turnier-VOD", "hardpoint")
        await asyncio.sleep(0.3)
        st.stop()
        await st.task

    asyncio.run(go())
    notes = lib.player_notes("Player1")
    assert notes and notes[0]["ours"] == 1 and notes[0]["role"] == "ar"  # Rolle aus dem Team übernommen
    assert not lib.player_notes("Unsicher")
    prof = coach.db.get_profile("player", "Player1")
    assert prof.get("vods_seen") == 1 and prof.get("matches_seen") == 0
    upd = [c for c in coach.llm.calls if c[0] == "ask" and isinstance(c[2], str) and "VOD / STREAM REVIEW" in c[2]]
    assert upd and "peekt allein" in upd[-1][2]

    plan = asyncio.run(coach.player_coaching("player1"))
    assert plan
    content = coach.llm.calls[-1][2]
    assert "peekt allein" in content and "ProAR" in content
    assert list(coach.team.reports.glob("einzelcoaching_Player1_*.md"))
    assert asyncio.run(coach.player_coaching("Niemand")) is None


def test_twitch_vod_cdn_allowed_only_from_twitch():
    from coach import safety

    host = "d3fi1amfgojobc.cloudfront.net"
    assert not safety.host_allowed(host)
    assert safety.allow_video_cdn({"extractor_key": "Generic", "formats": [{"url": f"https://{host}/x/index.m3u8"}]}) == []
    assert not safety.host_allowed(host)
    info = {"extractor_key": "TwitchVod", "formats": [{"url": f"https://{host}/abc/720p30/index-dvr.m3u8"},
                                                      {"url": "https://evil.example.com/x.m3u8"},
                                                      {"url": "https://xyz.cloudfront.net.evil.io/a"}]}
    assert safety.allow_video_cdn(info) == [host]
    assert safety.host_allowed(host)
    assert not safety.host_allowed("evil.example.com") and not safety.host_allowed("dother12345.cloudfront.net")
    safety._video_cdn.discard(host)


def test_retry_failed_start_link(tmp_path):
    lib = Library(tmp_path / "lib.db")
    url = "https://www.twitch.tv/videos/2951188892"
    lib.enqueue(url)
    q = lib.next_queued()
    lib.set_queue_status(q["id"], "error")
    assert lib.next_queued() is None
    assert lib.retry(url) and lib.next_queued()["url"] == url
    assert not lib.retry("https://www.twitch.tv/videos/unbekannt")
