"""Ollama nur, solange Yvara AI läuft.

Läuft beim Start von Yvara AI noch kein Ollama, startet Yvara AI selbst „ollama serve“ (unsichtbar, ohne
Tray-Symbol). Beim Beenden von Yvara AI wird genau dieser Prozess wieder gestoppt – samt der Modell-Prozesse
darunter, damit nichts im Hintergrund Grafikspeicher oder CPU belegt, während du zockst.

Lief Ollama schon vorher (eigene Ollama-App, Autostart, „brew services“ …), fasst Yvara AI es nicht an.

Einstellungen (config.yaml):
  llm.ollama_autostart: true      # Ollama bei Bedarf selbst starten
  llm.ollama_stop_on_exit: true   # beim Beenden wieder stoppen (nur wenn Yvara AI es gestartet hat)
"""
from __future__ import annotations

import asyncio
import atexit
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

import aiohttp

log = logging.getLogger(__name__)

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0", ""}

_enabled = False          # nur app.run schaltet das ein (Tests & Hilfsbefehle starten nie Ollama)
_stop_on_exit = True
_proc: subprocess.Popen | None = None
_job = None               # Windows: Job-Objekt -> Ollama stirbt mit Yvara AI, auch bei hartem Beenden
_lock: asyncio.Lock | None = None
_last_try = 0.0
_stop_lock = threading.Lock()


def configure(cfg) -> None:
    """Von app.run aufgerufen: Autostart für diese Sitzung erlauben (Standard: an)."""
    global _enabled, _stop_on_exit
    _enabled = bool(cfg.get_path("llm.ollama_autostart", True))
    _stop_on_exit = bool(cfg.get_path("llm.ollama_stop_on_exit", True))


def started_by_us() -> bool:
    return _proc is not None and _proc.poll() is None


def is_local(base_url: str) -> bool:
    host = (urllib.parse.urlsplit(base_url).hostname or "").lower()
    return host in _LOCAL_HOSTS or host.endswith(".localhost")


def root_url(base_url: str) -> str:
    u = base_url.rstrip("/")
    return u[:-3] if u.endswith("/v1") else u


def host_env(base_url: str) -> str:
    """Wert für OLLAMA_HOST passend zur eingestellten Adresse (z. B. 127.0.0.1:11434)."""
    parts = urllib.parse.urlsplit(base_url)
    host = parts.hostname or "127.0.0.1"
    if host in ("localhost", "0.0.0.0", ""):
        host = "127.0.0.1"
    if ":" in host:
        host = f"[{host}]"
    return f"{host}:{parts.port or 11434}"


def find_ollama() -> str | None:
    """ollama-Programm suchen: PATH und die üblichen Installationsorte (Windows/Mac)."""
    found = shutil.which("ollama")
    if found:
        return found
    cands: list[Path] = []
    if sys.platform == "win32":
        for env in ("LOCALAPPDATA", "PROGRAMFILES"):
            base = os.environ.get(env)
            if base:
                cands.append(Path(base) / "Programs" / "Ollama" / "ollama.exe")
                cands.append(Path(base) / "Ollama" / "ollama.exe")
    elif sys.platform == "darwin":
        cands += [Path("/opt/homebrew/bin/ollama"), Path("/usr/local/bin/ollama"),
                  Path("/Applications/Ollama.app/Contents/Resources/ollama"),
                  Path.home() / "Applications" / "Ollama.app" / "Contents" / "Resources" / "ollama"]
    else:
        cands += [Path("/usr/local/bin/ollama"), Path("/usr/bin/ollama")]
    for c in cands:
        if c.is_file():
            return str(c)
    return None


async def is_running(base_url: str, timeout: float = 2.0) -> bool:
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(f"{root_url(base_url)}/api/version", timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                return r.status < 500
    except Exception:
        return False


def _win_job_for(proc: subprocess.Popen):
    """Windows: Prozess in ein Job-Objekt mit „beim Schließen alles beenden“ stecken.
    Endet Yvara AI (auch per Task-Manager oder Absturz), beendet Windows Ollama + Modell-Prozesse mit."""
    import ctypes
    from ctypes import wintypes

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [(n, ctypes.c_ulonglong) for n in ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                                                      "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class BASIC(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

    class EXTENDED(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", BASIC), ("IoInfo", IO_COUNTERS), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.OpenProcess.restype = wintypes.HANDLE
    job = k32.CreateJobObjectW(None, None)
    if not job:
        return None
    info = EXTENDED()
    info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not k32.SetInformationJobObject(wintypes.HANDLE(job), 9, ctypes.byref(info), ctypes.sizeof(info)):
        return None
    h = k32.OpenProcess(0x0001 | 0x0100, False, proc.pid)  # PROCESS_TERMINATE | PROCESS_SET_QUOTA
    if not h:
        return None
    try:
        if not k32.AssignProcessToJobObject(wintypes.HANDLE(job), wintypes.HANDLE(h)):
            return None
    finally:
        k32.CloseHandle(wintypes.HANDLE(h))
    return job  # Handle offen lassen, solange Yvara AI läuft


def _spawn(exe: str, base_url: str) -> subprocess.Popen:
    from ..config import DATA_DIR

    env = dict(os.environ, OLLAMA_HOST=host_env(base_url))
    out = subprocess.DEVNULL
    try:
        (DATA_DIR / "logs").mkdir(parents=True, exist_ok=True)
        out = open(DATA_DIR / "logs" / "ollama.log", "ab")
    except OSError:
        pass
    kw: dict = {}
    if sys.platform == "win32":
        kw["creationflags"] = 0x08000000 | 0x00000200  # NO_WINDOW | NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True  # eigene Prozessgruppe -> beim Stoppen alles auf einmal beenden
    return subprocess.Popen([exe, "serve"], env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, **kw)


async def ensure_running(base_url: str, wait_s: float = 30.0) -> bool:
    """Läuft Ollama? Wenn nicht (und erlaubt): selbst starten und warten, bis es antwortet. True = erreichbar."""
    global _proc, _job, _lock, _last_try
    if await is_running(base_url):
        return True
    if not _enabled or not is_local(base_url):
        return False
    if _lock is None:
        _lock = asyncio.Lock()
    async with _lock:
        if await is_running(base_url):
            return True
        if not started_by_us():
            if time.time() - _last_try < 20:  # nicht ständig neu versuchen, wenn es gerade nicht klappt
                return False
            _last_try = time.time()
            exe = find_ollama()
            if not exe:
                log.warning("Ollama ist nicht installiert (ollama.com) – lokale KI nicht verfügbar")
                return False
            try:
                _proc = _spawn(exe, base_url)
            except OSError as e:
                log.warning("Ollama konnte nicht gestartet werden: %s", e)
                return False
            if sys.platform == "win32":
                try:
                    _job = _win_job_for(_proc)
                except Exception as e:
                    log.debug("Job-Objekt für Ollama nicht möglich: %s", e)
            atexit.register(stop)
            install_signal_handlers()
            log.info("Ollama gestartet (nur solange Yvara AI läuft)")
        t_end = time.time() + wait_s
        while time.time() < t_end:
            if _proc is not None and _proc.poll() is not None:
                log.warning("Ollama hat sich sofort beendet (Details: data/logs/ollama.log)")
                _proc = None
                return False
            if await is_running(base_url, timeout=1.0):
                return True
            await asyncio.sleep(0.5)
        log.warning("Ollama antwortet nach %.0f s noch nicht", wait_s)
        return False


def stop(timeout: float = 5.0) -> None:
    """Von Yvara AI gestartetes Ollama beenden (inkl. Modell-Prozesse). Fremdes Ollama bleibt unberührt."""
    global _proc, _job
    with _stop_lock:
        proc, _proc = _proc, None
        if proc is None or not _stop_on_exit:
            return
        if proc.poll() is None:
            log.info("Beende Ollama (wurde von Yvara AI gestartet)")
            try:
                if sys.platform == "win32":
                    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, timeout=timeout, creationflags=0x08000000)
                else:
                    import signal

                    try:
                        os.killpg(proc.pid, signal.SIGTERM)  # Ollama räumt seine Modell-Prozesse selbst auf
                    except ProcessLookupError:
                        pass
                proc.wait(timeout)
            except Exception:
                try:
                    if sys.platform != "win32":
                        import signal

                        os.killpg(proc.pid, signal.SIGKILL)
                    else:
                        proc.kill()
                except Exception:
                    pass
        if _job is not None:
            try:
                import ctypes
                from ctypes import wintypes

                ctypes.WinDLL("kernel32").CloseHandle(wintypes.HANDLE(_job))  # Job zu -> evtl. Reste beendet Windows
            except Exception:
                pass
            _job = None


def install_signal_handlers() -> None:
    """Mac/Linux: Terminal-Fenster zu (SIGHUP) oder SIGTERM -> Ollama trotzdem mit beenden."""
    if sys.platform == "win32":
        return
    import signal

    def handler(signum, _frame):
        stop()
        os._exit(128 + signum)

    for sig in (signal.SIGTERM, signal.SIGHUP):
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            pass
