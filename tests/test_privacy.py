"""Datenschutz: Mikrofon nur bei Bedarf, Speicher freigeben / deinstallieren."""
import asyncio
import threading
import time
from types import SimpleNamespace as NS

import numpy as np

from coach import cleanup
from coach.app import listen_wanted
from coach.audio import input as ai


def _cfg(**vals):
    return NS(get_path=lambda k, d=None: vals.get(k, d))


def test_listen_wanted_modes():
    vc = NS(is_connected=lambda: True)
    in_voice = NS(bot=NS(voice_clients=[vc]), listen_manual=False)
    idle = NS(bot=NS(voice_clients=[]), listen_manual=False)
    manual = NS(bot=None, listen_manual=True)
    assert listen_wanted(_cfg(), in_voice) and not listen_wanted(_cfg(), idle) and listen_wanted(_cfg(), manual)
    assert listen_wanted(_cfg(**{"audio.listen": "always"}), idle)
    assert not listen_wanted(_cfg(**{"audio.listen": "off"}), in_voice)


def test_mic_is_not_opened_until_active_and_closes_again(monkeypatch):
    opened, closed = [], []

    class Rec:
        def __enter__(self):
            opened.append(1)
            return self

        def __exit__(self, *a):
            closed.append(1)
            return False

        def record(self, numframes):
            time.sleep(0.01)
            return np.zeros((numframes, 1), dtype="float32")

    class Dev:
        name = "Mic"

        def recorder(self, **kw):
            return Rec()

    monkeypatch.setattr(ai, "_pick_device", lambda kind, name: Dev())
    monkeypatch.setattr(ai.sys, "platform", "linux")
    inp = ai.AudioInput(_cfg(**{"audio.sources": [{"type": "mic"}]}), asyncio.new_event_loop(), asyncio.Queue())
    inp.start()
    time.sleep(0.3)
    assert opened == []  # Datenschutz: ohne Bedarf bleibt das Mikro zu
    inp.set_active(True)
    for _ in range(50):
        if opened:
            break
        time.sleep(0.05)
    assert opened == [1]
    inp.set_active(False)
    for _ in range(50):
        if closed:
            break
        time.sleep(0.05)
    assert closed == [1]  # Gerät wirklich geschlossen
    inp.set_active(True)
    for _ in range(50):
        if len(opened) == 2:
            break
        time.sleep(0.05)
    assert len(opened) == 2
    inp.stop()
    for th in inp._threads:
        th.join(2)
    assert not any(th.is_alive() for th in inp._threads)


def test_broken_device_retried_on_next_activation(monkeypatch):
    tries = []

    def pick(kind, name):
        tries.append(1)
        raise RuntimeError("kein Gerät")

    monkeypatch.setattr(ai, "_pick_device", pick)
    monkeypatch.setattr(ai.sys, "platform", "linux")
    inp = ai.AudioInput(_cfg(**{"audio.sources": [{"type": "loopback"}]}), asyncio.new_event_loop(), asyncio.Queue())
    inp.start()
    inp.set_active(True)
    for th in list(inp._threads):
        th.join(2)
    assert tries == [1]
    inp.set_active(False)
    inp.set_active(True)
    for th in list(inp._threads):
        th.join(2)
    assert tries == [1, 1]
    inp.stop()


def test_cleanup_scan_and_run(monkeypatch, tmp_path):
    root = tmp_path / "app"
    data = root / "data"
    (data / "tts_cache").mkdir(parents=True)
    (data / "tts_cache" / "a.wav").write_bytes(b"x" * 1000)
    (data / "voices" / "custom").mkdir(parents=True)
    (data / "voices" / "custom" / "me.wav").write_bytes(b"y" * 10)
    (data / "voices" / "de_DE-thorsten-high.onnx").write_bytes(b"z" * 500)
    (data / "teams").mkdir()
    hub = tmp_path / "hub"
    (hub / "models--istupakov--parakeet-tdt-0.6b-v3-onnx").mkdir(parents=True)
    (hub / "models--other--thing").mkdir()
    monkeypatch.setattr(cleanup, "ROOT", root)
    monkeypatch.setattr(cleanup, "DATA_DIR", data)
    monkeypatch.setattr(cleanup, "REPORTS_DIR", root / "reports")
    monkeypatch.setenv("HF_HUB_CACHE", str(hub))
    monkeypatch.setattr(cleanup.Path, "home", staticmethod(lambda: tmp_path / "home"))

    caches = {p.name for p in cleanup.cache_paths()}
    assert {"tts_cache", "de_DE-thorsten-high.onnx", "models--istupakov--parakeet-tdt-0.6b-v3-onnx"} <= caches
    assert "custom" not in caches and "models--other--thing" not in caches  # eigene Stimmen / fremde Modelle bleiben

    res = cleanup.run(["caches"])
    assert res["ok"] and res["freed_bytes"] >= 1500 and not res["quit"]
    assert not (data / "tts_cache").exists() and (data / "voices" / "custom" / "me.wav").exists()
    assert (hub / "models--other--thing").exists()

    res = cleanup.run(["data"])
    assert not (data / "teams").exists() and not (data / "voices" / "custom").exists()


def test_cleanup_app_is_removed_after_exit(monkeypatch, tmp_path):
    called = []
    monkeypatch.setattr(cleanup, "ROOT", tmp_path)
    monkeypatch.setattr(cleanup, "schedule_app_removal", lambda pid=None: called.append(1))
    monkeypatch.setattr(cleanup, "cache_paths", lambda: [])
    res = cleanup.run(["app"])
    assert res["quit"] and called == [1]
    assert tmp_path.exists()  # erst nach dem Beenden


def test_schedule_app_removal_waits_for_process(tmp_path):
    import subprocess
    import sys

    target = tmp_path / "yvara"
    target.mkdir()
    (target / "f.txt").write_text("x")
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1.5)"])
    monkey_root = cleanup.ROOT
    cleanup.ROOT = target
    try:
        cleanup.schedule_app_removal(proc.pid)
    finally:
        cleanup.ROOT = monkey_root
    time.sleep(0.5)
    assert target.exists()  # Prozess läuft noch
    proc.wait()
    for _ in range(50):
        if not target.exists():
            break
        time.sleep(0.1)
    assert not target.exists()
