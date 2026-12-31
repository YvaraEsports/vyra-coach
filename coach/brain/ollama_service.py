"""Ollama nur, solange Yvara AI läuft.

Läuft beim Start von Yvara AI noch kein Ollama, startet Yvara AI selbst „ollama serve“ (unsichtbar, ohne
Tray-Symbol). Beim Beenden von Yvara AI wird genau dieser Prozess wieder gestoppt – samt der Modell-Prozesse
darunter, damit nichts im Hintergrund Grafikspeicher oder CPU belegt, während du zockst.

Zusätzlich (Standard): Der Ollama-Autostart von Windows/macOS wird abgeschaltet, und beim Beenden von Yvara AI
wird auch ein Ollama gestoppt, das schon vorher lief. So läuft Ollama nur noch, solange Yvara AI offen ist.

Einstellungen (config.yaml):
  llm.ollama_autostart: true          # Ollama bei Bedarf selbst starten
  llm.ollama_stop_on_exit: true       # beim Beenden wieder stoppen (wenn Yvara AI es gestartet hat)
  llm.ollama_stop_any_on_exit: true   # beim Beenden auch ein fremd gestartetes Ollama stoppen
  llm.ollama_block_autostart: true    # Ollama-Autostart (Windows-Autostart, macOS-Anmeldeobjekt, brew services) aus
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
_stop_any = False
_foreign_seen = False     # lief beim Start schon ein Ollama, das wir nicht gestartet haben?
_proc: subprocess.Popen | None = None
_job = None               # Windows: Job-Objekt -> Ollama stirbt mit Yvara AI, auch bei hartem Beenden
_lock: asyncio.Lock | None = None
_last_try = 0.0
_stop_lock = threading.Lock()


def configure(cfg) -> None:
    """Von app.run aufgerufen: Autostart für diese Sitzung erlauben (Standard: an)."""
    global _enabled, _stop_on_exit, _stop_any
    _enabled = bool(cfg.get_path("llm.ollama_autostart", True))
    _stop_on_exit = bool(cfg.get_path("llm.ollama_stop_on_exit", True))
    _stop_any = bool(cfg.get_path("llm.ollama_stop_any_on_exit", True))
    if _stop_any:
        atexit.register(stop)
        install_signal_handlers()
    if cfg.get_path("llm.ollama_block_autostart", True):
        try:
            done = block_autostart()
            if done:
                log.info("Ollama-Autostart abgeschaltet: %s", ", ".join(done))
        except Exception as e:
            log.debug("Ollama-Autostart nicht abschaltbar: %s", e)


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
    global _proc, _job, _lock, _last_try, _foreign_seen
    if await is_running(base_url):
        if not started_by_us():
            _foreign_seen = True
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
    global _proc, _job, _foreign_seen
    with _stop_lock:
        proc, _proc = _proc, None
        if proc is None and _stop_any and _foreign_seen:
            _foreign_seen = False
            kill_all_ollama()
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


# ------------------------------------------------------------------ Autostart aus / alles beenden
def _run_quiet(args: list[str], timeout: float = 15.0) -> int:
    kw: dict = {}
    if sys.platform == "win32":
        kw["creationflags"] = 0x08000000
    try:
        return subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=timeout, **kw).returncode
    except (OSError, subprocess.SubprocessError):
        return -1


def _mac_uid() -> str:
    return str(os.getuid()) if hasattr(os, "getuid") else "501"


MAC_AGENT_LABELS = ("com.ollama.ollama", "homebrew.mxcl.ollama")


def windows_startup_entries() -> list[Path]:
    """Ollama-Verknüpfungen im Windows-Autostart-Ordner."""
    out: list[Path] = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        d = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
        if d.is_dir():
            out += [p for p in d.iterdir() if "ollama" in p.name.lower()]
    return out


def block_autostart() -> list[str]:
    """Ollama startet nicht mehr von selbst beim Hochfahren/Anmelden. Ohne Admin-Rechte, ohne Nachfrage.
    Ollama selbst bleibt installiert – Yvara AI startet es bei Bedarf und beendet es wieder."""
    done: list[str] = []
    if sys.platform == "win32":
        for p in windows_startup_entries():
            try:
                p.unlink()
                done.append(f"Autostart-Verknüpfung {p.name}")
            except OSError:
                pass
        try:
            import winreg

            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0,
                                 winreg.KEY_READ | winreg.KEY_SET_VALUE)
            try:
                names, i = [], 0
                while True:
                    try:
                        n, v, _t = winreg.EnumValue(key, i)
                    except OSError:
                        break
                    if "ollama" in f"{n} {v}".lower():
                        names.append(n)
                    i += 1
                for n in names:
                    winreg.DeleteValue(key, n)
                    done.append(f"Autostart-Eintrag {n}")
            finally:
                winreg.CloseKey(key)
        except Exception:
            pass
    elif sys.platform == "darwin":
        uid = _mac_uid()
        plist = Path.home() / "Library" / "LaunchAgents" / "homebrew.mxcl.ollama.plist"
        if plist.exists() and shutil.which("brew"):
            _run_quiet(["brew", "services", "stop", "ollama"], 30)
            done.append("brew services")
        try:
            disabled = subprocess.run(["launchctl", "print-disabled", f"gui/{uid}"], capture_output=True, text=True,
                                      timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            disabled = ""
        for label in MAC_AGENT_LABELS:
            if f'"{label}" => disabled' in disabled or f'"{label}" => true' in disabled:
                continue
            # „disable“ merkt sich macOS dauerhaft (auch nach Neustart und Ollama-Updates) – ohne die App zu verändern
            if _run_quiet(["launchctl", "disable", f"gui/{uid}/{label}"]) == 0:
                done.append(f"Anmeldeobjekt {label}")
    return done



def kill_all_ollama() -> None:
    """Jedes laufende Ollama beenden (Ollama-App, Hintergrunddienst, Modell-Prozesse)."""
    log.info("Beende Ollama (damit nichts im Hintergrund Akku/Grafikspeicher kostet)")
    if sys.platform == "win32":
        for im in ("ollama app.exe", "ollama.exe", "ollama_llama_server.exe", "llama-server.exe"):
            _run_quiet(["taskkill", "/IM", im, "/T", "/F"])
    elif sys.platform == "darwin":
        uid = _mac_uid()
        for label in MAC_AGENT_LABELS:
            _run_quiet(["launchctl", "bootout", f"gui/{uid}/{label}"])
        _run_quiet(["osascript", "-e", 'if application "Ollama" is running then tell application "Ollama" to quit'], 5)
        _run_quiet(["pkill", "-x", "Ollama"])
        _run_quiet(["pkill", "-f", "ollama serve"])
        _run_quiet(["pkill", "-x", "ollama"])
    else:
        _run_quiet(["pkill", "-f", "ollama serve"])
