"""Speicher freigeben / Yvara AI deinstallieren – mit einem Knopf in der App.

Teile, die man einzeln auswählen kann:
  caches  = KI-Modelle und Zwischenspeicher von Yvara AI (Stimmen, Spracherkennung, Bild-KI, Lern-Videos, Logs).
            Wird beim nächsten Start bei Bedarf neu geladen.
  ollama  = Ollama komplett: Programm, Autostart und ALLE Ollama-Modelle (auch die anderer Programme).
  data    = deine Daten: Teams, Gedächtnis, Statistiken, Bibliothek, Lern-Tagebuch, eigene Funktionen, Sicherungen,
            eigene Stimmen, Caster-Clips.
  app     = Yvara AI selbst (Programmordner inkl. Python-Umgebung und Verknüpfungen) – wird nach dem Beenden gelöscht.

Programme wie Python, ffmpeg, Deno oder Homebrew bleiben, weil andere Programme sie auch nutzen können.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from .config import DATA_DIR, REPORTS_DIR, ROOT

log = logging.getLogger(__name__)

PARTS = ("caches", "ollama", "data", "app")
# Ordnernamen im Hugging-Face-Cache, die Yvara AI lädt (Stimmen + Spracherkennung)
HF_KEYWORDS = ("xtts", "parakeet", "faster-whisper", "whisper", "supertonic", "supertone")
USER_VOICE_DIRS = ("custom", "trained", "training")


# ------------------------------------------------------------------ Größen
def size_of(p: Path) -> int:
    try:
        if p.is_symlink() or p.is_file():
            return p.lstat().st_size
        total = 0
        for root, _dirs, files in os.walk(p, onerror=lambda e: None):
            for f in files:
                try:
                    total += os.lstat(os.path.join(root, f)).st_size
                except OSError:
                    pass
        return total
    except OSError:
        return 0


def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


# ------------------------------------------------------------------ Was gehört wozu?
def _hf_dirs() -> list[Path]:
    dirs = [Path(os.environ[k]) for k in ("HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE") if os.environ.get(k)]
    if os.environ.get("HF_HOME"):
        dirs.append(Path(os.environ["HF_HOME"]) / "hub")
    dirs.append(Path.home() / ".cache" / "huggingface" / "hub")
    out = []
    for d in dirs:
        if d not in out:
            out.append(d)
    return out


def cache_paths() -> list[Path]:
    out = [DATA_DIR / n for n in ("studio/env", "studio/models", "studio/worker.log", "studio/bereit_pakete", "studio/bereit_image", "studio/bereit_video", "studio/bereit_cutout", "tts_cache", "study_videos", "logs", "app_window", "app_webview")]
    out += [ROOT / "models", ROOT / "snapshots"]
    voices = DATA_DIR / "voices"
    if voices.is_dir():
        out += [p for p in voices.iterdir() if p.name not in USER_VOICE_DIRS]
    for hub in _hf_dirs():
        if hub.is_dir():
            out += [p for p in hub.iterdir() if p.name.startswith("models--")
                    and any(k in p.name.lower() for k in HF_KEYWORDS)]
    share = [Path.home() / ".local" / "share" / "tts"]
    if os.environ.get("LOCALAPPDATA"):
        share.append(Path(os.environ["LOCALAPPDATA"]) / "tts")
    for d in share:
        if d.is_dir():
            out += [p for p in d.iterdir() if "xtts" in p.name.lower()]
    out += [Path.home() / ".cache" / "supertonic", Path.home() / ".cache" / "onnx-asr"]
    return [p for p in out if p.exists()]


def ollama_models_dir() -> Path:
    env = os.environ.get("OLLAMA_MODELS")
    return Path(env) if env else Path.home() / ".ollama"


def ollama_paths() -> list[Path]:
    """Ollama-Dateien, die ohne Admin-Rechte gelöscht werden können."""
    home = Path.home()
    out = [ollama_models_dir(), home / ".ollama"]
    if sys.platform == "darwin":
        lib = home / "Library"
        out += [Path("/Applications/Ollama.app"), home / "Applications" / "Ollama.app",
                lib / "Application Support" / "Ollama", lib / "Caches" / "ollama", lib / "Caches" / "com.electron.ollama",
                lib / "Saved Application State" / "com.electron.ollama.savedState", lib / "WebKit" / "com.electron.ollama",
                lib / "LaunchAgents" / "homebrew.mxcl.ollama.plist"]
    elif sys.platform == "win32":
        for env in ("LOCALAPPDATA",):
            if os.environ.get(env):
                out += [Path(os.environ[env]) / "Ollama", Path(os.environ[env]) / "Programs" / "Ollama"]
        from .brain.ollama_service import windows_startup_entries

        out += windows_startup_entries()
    seen, res = set(), []
    for p in out:
        if p.exists() and p not in seen:
            seen.add(p)
            res.append(p)
    return res


def data_paths() -> list[Path]:
    out = [DATA_DIR / n for n in ("teams", "library", "learning", "studio/dateien", "studio/uploads", "studio/skills", "studio/regeln.json", "studio/auftraege.json", "plugins", "backups", "restore.json", "caster", "coach.db", "active_team.txt", "sync_code.txt")]
    out += [DATA_DIR / "voices" / n for n in USER_VOICE_DIRS]
    out.append(REPORTS_DIR)
    return [p for p in out if p.exists()]


def app_paths() -> list[Path]:
    return [ROOT]


def scan() -> dict:
    """Was würde gelöscht – und wie viel Platz wird frei?"""
    from .brain.ollama_service import find_ollama

    parts = {"caches": cache_paths(), "ollama": ollama_paths(), "data": data_paths(), "app": app_paths()}
    res = {}
    for k, paths in parts.items():
        res[k] = {"bytes": sum(size_of(p) for p in paths), "paths": [str(p) for p in paths]}
        res[k]["size"] = human(res[k]["bytes"])
    res["ollama"]["installed"] = bool(find_ollama() or res["ollama"]["paths"])
    return res


# ------------------------------------------------------------------ Löschen
def _rm(p: Path, errors: list[str]) -> int:
    n = size_of(p)
    try:
        if p.is_symlink() or p.is_file():
            p.unlink()
        elif p.is_dir():
            shutil.rmtree(p, ignore_errors=False, onerror=lambda f, path, e: _rm_ro(f, path))
        return n
    except OSError as e:
        rest = size_of(p) if p.exists() else 0
        if rest and (DATA_DIR / "logs") not in (p, *p.parents):  # offene Log-Datei: egal
            errors.append(f"{p}: {e.strerror or e}")
        return n - rest


def _rm_ro(func, path) -> None:
    """Windows: schreibgeschützte Dateien trotzdem löschen; Dateien in Benutzung überspringen."""
    try:
        os.chmod(path, 0o700)
        func(path)
    except OSError:
        pass


def _quiet(args: list[str], timeout: float = 120) -> int:
    kw: dict = {"creationflags": 0x08000000} if sys.platform == "win32" else {}
    try:
        return subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=timeout, **kw).returncode
    except (OSError, subprocess.SubprocessError):
        return -1


def uninstall_ollama(errors: list[str]) -> int:
    """Ollama beenden, Autostart weg, Programm deinstallieren, alle Modelle löschen."""
    from .brain import ollama_service

    ollama_service.stop()
    ollama_service.kill_all_ollama()
    try:
        ollama_service.block_autostart()
    except Exception:
        pass
    freed = 0
    if sys.platform == "darwin" and shutil.which("brew"):
        _quiet(["brew", "services", "stop", "ollama"], 60)
        _quiet(["brew", "uninstall", "--formula", "ollama"], 300)
        for cask in ("ollama", "ollama-app"):
            _quiet(["brew", "uninstall", "--cask", cask], 300)
    elif sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama"
        unins = sorted(base.glob("unins*.exe")) if base.is_dir() else []
        if unins:
            _quiet([str(unins[0]), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"], 300)
        elif shutil.which("winget"):
            _quiet(["winget", "uninstall", "-e", "--id", "Ollama.Ollama", "--silent",
                    "--accept-source-agreements"], 300)
    for p in ollama_paths():
        freed += _rm(p, errors)
    # macOS: /usr/local/bin/ollama ist ein Link in die (jetzt gelöschte) App – nur ohne Admin-Rechte versuchen
    link = Path("/usr/local/bin/ollama")
    if sys.platform == "darwin" and link.is_symlink() and not link.exists():
        try:
            link.unlink()
        except OSError:
            errors.append("/usr/local/bin/ollama (Link) – harmlos, ohne Funktion; löschen mit: sudo rm /usr/local/bin/ollama")
    return freed


def remove_shortcuts() -> None:
    if sys.platform != "win32":
        return
    for env, sub in (("USERPROFILE", "Desktop"), ("APPDATA", r"Microsoft\Windows\Start Menu\Programs")):
        base = os.environ.get(env)
        if not base:
            continue
        d = Path(base) / sub
        for name in ("Yvara AI.lnk", "Yvara AI (ohne Discord).lnk", "Vyra Coach.lnk", "Vyra Coach (ohne Discord).lnk"):
            try:
                (d / name).unlink()
            except OSError:
                pass
    try:  # Desktop kann woanders liegen (z. B. OneDrive)
        desk = subprocess.run(["powershell", "-NoProfile", "-Command", "[Environment]::GetFolderPath('Desktop')"],
                              capture_output=True, text=True, timeout=20, creationflags=0x08000000).stdout.strip()
        if desk:
            for name in ("Yvara AI.lnk", "Yvara AI (ohne Discord).lnk"):
                try:
                    (Path(desk) / name).unlink()
                except OSError:
                    pass
    except Exception:
        pass


def schedule_app_removal(pid: int | None = None) -> None:
    """Programmordner löschen, sobald Yvara AI beendet ist (ein laufendes Programm kann sich nicht selbst löschen)."""
    pid = pid or os.getpid()
    root = str(ROOT)
    if sys.platform == "win32":
        script = Path(tempfile.gettempdir()) / "yvara_ai_entfernen.bat"
        script.write_text(
            "@echo off\r\n"
            ":warte\r\n"
            f'tasklist /FI "PID eq {pid}" 2>nul | find "{pid}" >nul && (timeout /t 1 /nobreak >nul & goto warte)\r\n'
            "timeout /t 2 /nobreak >nul\r\n"
            f'rmdir /s /q "{root}"\r\n'
            f'if exist "{root}" (timeout /t 3 /nobreak >nul & rmdir /s /q "{root}")\r\n'
            '(goto) 2>nul & del "%~f0"\r\n', encoding="utf-8")
        subprocess.Popen(["cmd", "/c", str(script)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True,
                         creationflags=0x08000000 | 0x00000200 | 0x00000008)  # NO_WINDOW | NEW_GROUP | DETACHED
    else:
        script = (f'while kill -0 {pid} 2>/dev/null; do sleep 1; done; sleep 1; rm -rf "{root}"')
        subprocess.Popen(["/bin/sh", "-c", script], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)


def run(parts: list[str]) -> dict:
    """Ausgewählte Teile löschen. „app“ wird erst nach dem Beenden gelöscht (Rückgabe: quit=True)."""
    parts = [p for p in parts if p in PARTS]
    errors: list[str] = []
    freed = 0
    if "ollama" in parts:
        log.info("Deinstalliere Ollama und lösche alle Ollama-Modelle")
        freed += uninstall_ollama(errors)
    if "caches" in parts and "app" not in parts:
        log.info("Lösche KI-Modelle und Zwischenspeicher von Yvara AI")
        for p in cache_paths():
            freed += _rm(p, errors)
    elif "caches" in parts:  # Hugging-Face-/Stimmen-Modelle liegen außerhalb des Programmordners
        for p in cache_paths():
            if ROOT not in p.parents:
                freed += _rm(p, errors)
    if "data" in parts and "app" not in parts:
        log.info("Lösche deine Yvara-AI-Daten (Teams, Gedächtnis, eigene Stimmen)")
        for p in data_paths():
            freed += _rm(p, errors)
    quit_after = False
    if "app" in parts:
        log.info("Yvara AI wird deinstalliert: Programmordner wird nach dem Beenden gelöscht (%s)", ROOT)
        freed += size_of(ROOT)
        remove_shortcuts()
        schedule_app_removal()
        quit_after = True
    return {"ok": not errors, "freed": human(freed), "freed_bytes": freed, "errors": errors[:20], "quit": quit_after}
