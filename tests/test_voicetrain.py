import asyncio
import io
import wave

import numpy as np
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

from coach.audio import voicetrain as VT
from coach.web.server import WebUI
from tests.test_core import _coach


def _speech(seconds, rate=VT.SR, pauses=(), seed=0):
    """Künstliche „Sprache“: lauter Ton mit stillen Pausen an den angegebenen Stellen."""
    rng = np.random.default_rng(seed)
    t = np.arange(int(seconds * rate)) / rate
    a = (0.4 * np.sin(2 * np.pi * 180 * t) * (0.6 + 0.4 * rng.random(len(t)))).astype(np.float32)
    for p in pauses:
        a[int(p * rate): int((p + 0.5) * rate)] = 0
    return a


def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(VT, "TRAIN_DIR", tmp_path / "training")
    monkeypatch.setattr(VT, "TRAINED_DIR", tmp_path / "trained")
    monkeypatch.setattr(VT, "CUSTOM_DIR", tmp_path / "custom")
    monkeypatch.setattr("coach.audio.tts.CUSTOM_DIR", tmp_path / "custom")


def test_texts_are_long_enough():
    de = " ".join(VT.paragraphs("de"))
    en = " ".join(VT.paragraphs("en"))
    assert len(de.split()) > 1000 and len(en.split()) > 250  # ~10 Min Deutsch vorlesen, ein paar Min Englisch
    assert VT.free_prompts("de") and VT.free_prompts("en")


def test_split_segments_respects_pauses_and_max_length():
    segs = VT.split_segments(_speech(30, pauses=(4, 9, 15)))
    assert segs and all(len(s) <= (VT.MAX_SEG_S + 0.6) * VT.SR for s in segs)
    assert sum(len(s) for s in segs) > 20 * VT.SR
    long = VT.split_segments(_speech(25))  # ohne Pausen: trotzdem in Stücke <= 11 s
    assert len(long) >= 2 and all(len(s) <= (VT.MAX_SEG_S + 0.6) * VT.SR for s in long)


def test_voice_data_flow_and_delete(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    vd = VT.VoiceData("Daniel")
    vd.add("de-read-0", _speech(20, pauses=(6, 12)), "de", "read", "Hey, schön dass du da bist.")
    vd.add("de-free-0", _speech(15, pauses=(5,), seed=1), "de", "free")
    vd.add("up-1", _speech(12, seed=2), "auto", "upload")
    s = vd.summary()
    assert s["slug"] == "daniel" and len(s["clips"]) == 3 and s["seconds"] > 30
    refs = vd.reference_files()
    assert [p.stem for p in refs][:3] == ["de-free-0", "up-1", "de-read-0"]  # abwechselnd: frei, Upload, vorgelesen
    assert (tmp_path / "custom" / "daniel.wav").exists()  # daraus gebaute Stimmprobe

    calls = []

    def transcribe(audio16k, lang):
        calls.append(lang)
        return "Das ist ein ganz normaler Satz.", lang or "en"
    counts = vd.prepare_dataset(transcribe)
    assert counts["de"] >= 3 and counts.get("en", 0) >= 1 and None in calls
    meta = (vd.dir / "dataset" / "metadata_de.csv").read_text(encoding="utf-8").splitlines()
    sid, text, norm = meta[0].split("|")
    assert (vd.dir / "dataset" / "wavs" / f"{sid}.wav").exists() and text == norm

    vd.remove("up-1")
    assert len(vd.clips()) == 2
    vd.delete_all()
    assert not vd.dir.exists() and not (tmp_path / "custom" / "daniel.wav").exists()


def test_voicetrain_api(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    coach = _coach(tmp_path, monkeypatch)

    class TTS:
        engine = "xtts"
        forgot, unloaded = [], 0

        def forget_voice(self, v):
            self.forgot.append(v)

        def unload_xtts(self):
            TTS.unloaded += 1
    ui = WebUI(coach.cfg, coach, TTS())
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(VT.SR)
        wf.writeframes((_speech(8, pauses=(3,)) * 32767).astype("<i2").tobytes())

    async def go():
        async with TestClient(TestServer(ui.app)) as c:
            st = await (await c.get("/api/voicetrain")).json()
            assert st["texts"]["de"]["read"] and st["texts"]["en"]["free"]
            fd = FormData(); fd.add_field("name", "Shotzy"); fd.add_field("lang", "de"); fd.add_field("source", "read")
            fd.add_field("audio", buf.getvalue(), filename="a.wav")
            assert (await c.post("/api/voicetrain/clip", data=fd)).status == 400  # ohne Zustimmung nichts speichern
            fd = FormData(); fd.add_field("name", "Shotzy"); fd.add_field("consent", "true"); fd.add_field("lang", "de")
            fd.add_field("source", "read"); fd.add_field("cid", "de-read-0"); fd.add_field("audio", buf.getvalue(), filename="a.wav")
            r = await (await c.post("/api/voicetrain/clip", data=fd)).json()
            assert r["ok"] and r["voice"]["clips"][0]["id"] == "de-read-0" and "custom:shotzy" in ui.tts.forgot
            st = await (await c.get("/api/voicetrain?name=Shotzy")).json()
            assert st["voice"]["seconds"] > 5 and any(v["name"] == "shotzy" for v in st["voices"])
            tr = await c.post("/api/voicetrain/train", json={"name": "Shotzy"})
            assert tr.status == 400 and "Minuten" in (await tr.json())["error"]  # zu wenig Aufnahmen
            assert (await (await c.post("/api/voicetrain/delete", json={"name": "Shotzy"})).json())["ok"]
            assert not (VT.TRAIN_DIR / "shotzy").exists()

    asyncio.run(go())


def test_tts_cache_key_changes_with_training(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    from coach.audio.tts import _voicetrain_mark

    assert _voicetrain_mark("custom:alluka") == ""
    VT.VoiceData("Alluka").add("x", _speech(6), "de", "read")
    assert _voicetrain_mark("custom:alluka") == "|r1|t0"
    assert VT.trained_model_dir("custom:alluka") is None
    d = VT.TRAINED_DIR / "alluka"
    d.mkdir(parents=True)
    (d / "model.pth").write_bytes(b"x"); (d / "config.json").write_text("{}")
    assert VT.trained_model_dir("custom:alluka") == d and _voicetrain_mark("custom:alluka").startswith("|r1|t")
