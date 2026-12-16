"""Ollama nur mit Yvara AI: selbst starten, beim Beenden stoppen – fremdes Ollama nie anfassen."""
import asyncio
import socket
import sys
import textwrap
import time
from types import SimpleNamespace as NS

import pytest

from coach.brain import ollama_service as svc


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _cfg(**llm):
    return NS(get_path=lambda key, default=None: llm.get(key.split(".", 1)[1], default))


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    for k, v in {"_enabled": False, "_stop_on_exit": True, "_proc": None, "_job": None, "_lock": None, "_last_try": 0.0,
                 "_stop_any": False, "_foreign_seen": False}.items():
        monkeypatch.setattr(svc, k, v)
    monkeypatch.setattr(svc, "install_signal_handlers", lambda: None)
    yield
    svc.stop()


@pytest.fixture
def fake_ollama(tmp_path):
    """Kleines Ersatz-„ollama“, das bei „serve“ /api/version auf OLLAMA_HOST beantwortet."""
    script = tmp_path / "ollama"
    script.write_text(f"#!{sys.executable}\n" + textwrap.dedent("""
        import os, sys
        from http.server import BaseHTTPRequestHandler, HTTPServer
        assert sys.argv[1:] == ["serve"]
        host, port = os.environ["OLLAMA_HOST"].rsplit(":", 1)
        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200); self.end_headers(); self.wfile.write(b'{"version":"0"}')
            def log_message(self, *a): pass
        HTTPServer((host, int(port)), H).serve_forever()
    """))
    script.chmod(0o755)
    return str(script)


def test_helpers():
    assert svc.is_local("http://localhost:11434/v1") and svc.is_local("http://127.0.0.1:1/v1")
    assert not svc.is_local("http://192.168.1.20:11434/v1")
    assert svc.root_url("http://localhost:11434/v1") == "http://localhost:11434"
    assert svc.host_env("http://localhost:11500/v1") == "127.0.0.1:11500"
    assert svc.host_env("http://localhost/v1") == "127.0.0.1:11434"


def test_never_starts_unless_app_enabled_it(monkeypatch, fake_ollama):
    monkeypatch.setattr(svc, "find_ollama", lambda: fake_ollama)
    url = f"http://127.0.0.1:{_free_port()}/v1"
    assert not asyncio.run(svc.ensure_running(url, wait_s=2))  # Tests/Hilfsbefehle: nie Ollama starten
    assert not svc.started_by_us()
    svc.configure(_cfg(ollama_autostart=True))
    assert not asyncio.run(svc.ensure_running("http://192.168.1.20:11434/v1", wait_s=1))  # fremder PC: nie
    assert not svc.started_by_us()


@pytest.mark.skipif(sys.platform == "win32", reason="Ersatz-ollama ist ein Shell-Skript")
def test_starts_and_stops_own_ollama(monkeypatch, fake_ollama):
    monkeypatch.setattr(svc, "find_ollama", lambda: fake_ollama)
    svc.configure(_cfg())
    url = f"http://localhost:{_free_port()}/v1"
    assert asyncio.run(svc.ensure_running(url, wait_s=15))
    assert svc.started_by_us()
    proc = svc._proc
    assert asyncio.run(svc.ensure_running(url))  # läuft schon -> kein zweiter Prozess
    assert svc._proc is proc
    svc.stop()
    assert proc.poll() is not None and not svc.started_by_us()
    assert not asyncio.run(svc.is_running(url, timeout=1))


@pytest.mark.skipif(sys.platform == "win32", reason="Ersatz-ollama ist ein Shell-Skript")
def test_foreign_ollama_is_left_alone(monkeypatch, fake_ollama):
    import os
    import subprocess

    port = _free_port()
    other = subprocess.Popen([fake_ollama, "serve"], env=dict(os.environ, OLLAMA_HOST=f"127.0.0.1:{port}"))
    try:
        url = f"http://127.0.0.1:{port}/v1"
        for _ in range(100):
            if asyncio.run(svc.is_running(url, timeout=0.5)):
                break
            time.sleep(0.1)
        monkeypatch.setattr(svc, "find_ollama", lambda: pytest.fail("darf nicht starten"))
        svc.configure(_cfg(ollama_stop_any_on_exit=False))
        assert asyncio.run(svc.ensure_running(url))
        assert not svc.started_by_us()
        svc.stop()
        assert other.poll() is None  # das Ollama des Nutzers läuft weiter
    finally:
        other.kill()
        other.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="Ersatz-ollama ist ein Shell-Skript")
def test_stop_on_exit_can_be_turned_off(monkeypatch, fake_ollama):
    monkeypatch.setattr(svc, "find_ollama", lambda: fake_ollama)
    svc.configure(_cfg(ollama_stop_on_exit=False))
    assert asyncio.run(svc.ensure_running(f"http://127.0.0.1:{_free_port()}/v1", wait_s=15))
    proc = svc._proc
    svc.stop()
    try:
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait()


def test_missing_ollama_is_reported(monkeypatch, caplog):
    monkeypatch.setattr(svc, "find_ollama", lambda: None)
    svc.configure(_cfg())
    assert not asyncio.run(svc.ensure_running(f"http://127.0.0.1:{_free_port()}/v1", wait_s=1))
    assert "nicht installiert" in caplog.text


def test_foreign_ollama_is_stopped_on_exit_by_default(monkeypatch):
    """Standard: Ollama lief schon (Autostart/Ollama-App) -> beim Beenden von Yvara AI trotzdem stoppen."""
    killed = []
    monkeypatch.setattr(svc, "kill_all_ollama", lambda: killed.append(1))
    monkeypatch.setattr(svc, "block_autostart", lambda: [])

    async def up(*a, **k):
        return True

    monkeypatch.setattr(svc, "is_running", up)
    svc.configure(_cfg())
    assert asyncio.run(svc.ensure_running("http://127.0.0.1:11434/v1"))
    svc.stop()
    svc.stop()
    assert killed == [1]


def test_no_kill_when_ollama_never_seen(monkeypatch):
    killed = []
    monkeypatch.setattr(svc, "kill_all_ollama", lambda: killed.append(1))
    monkeypatch.setattr(svc, "block_autostart", lambda: [])
    svc.configure(_cfg())
    svc.stop()
    assert killed == []


def test_block_autostart_runs_on_configure(monkeypatch):
    calls = []
    monkeypatch.setattr(svc, "block_autostart", lambda: calls.append(1) or ["x"])
    svc.configure(_cfg(ollama_block_autostart=False))
    assert calls == []
    svc.configure(_cfg())
    assert calls == [1]


def test_windows_startup_entries(monkeypatch, tmp_path):
    d = tmp_path / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    d.mkdir(parents=True)
    (d / "Ollama.lnk").write_text("x")
    (d / "Discord.lnk").write_text("x")
    monkeypatch.setenv("APPDATA", str(tmp_path))
    assert [p.name for p in svc.windows_startup_entries()] == ["Ollama.lnk"]
