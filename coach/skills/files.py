"""Zugriff auf diesen Computer – nur in Ordnern, die du im Studio freigibst.

Lesen und Suchen geht in freigegebenen Ordnern ohne Rückfrage. Verschieben, Umbenennen, Löschen und Öffnen fragt jedes Mal.
Gelöscht wird nur in den Papierkorb. Überschrieben wird nie. Versteckte Dateien, Programme und Systemordner sind tabu.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

from ..config import ROOT
from . import SkillError
from .media import kind

# Diese Endungen darf die KI auch nach Rückfrage nicht öffnen: Es sind Programme oder Skripte
PROGRAMS = {".exe", ".bat", ".cmd", ".com", ".msi", ".ps1", ".vbs", ".js", ".jse", ".wsf", ".scr", ".lnk", ".reg", ".hta", ".jar",
            ".app", ".command", ".sh", ".py", ".pyw", ".scpt", ".workflow", ".pkg", ".dmg", ".url", ".webloc", ".desktop", ".pif",
            ".cpl", ".inf", ".chm", ".terminal", ".tool", ".html", ".htm", ".svg", ".action", ".msc", ".appref-ms"}
TEXT = {".txt", ".md", ".csv", ".json", ".srt", ".vtt", ".log", ".yaml", ".yml", ".ini", ".xml", ".tsv"}
COMMON = {"Videos": ("Videos", "Movies"), "Bilder": ("Pictures",), "Downloads": ("Downloads",), "Desktop": ("Desktop",),
          "Dokumente": ("Documents",), "Musik": ("Music",)}


def common_folders() -> dict[str, Path]:
    home = Path.home()
    out = {}
    for name, dirs in COMMON.items():
        for d in dirs:
            for base in (home, home / "OneDrive"):
                if (base / d).is_dir() and name not in out:
                    out[name] = base / d
    return out


def check_root(path: str) -> Path:
    """Darf dieser Ordner freigegeben werden?"""
    p = Path(path).expanduser()
    if not p.is_absolute() or not p.is_dir():
        raise SkillError("Diesen Ordner gibt es nicht. Gib den ganzen Pfad an, z. B. D:\\Clips.")
    p, home = p.resolve(), Path.home().resolve()
    system = [Path(x).resolve() for x in ("/System", "/Library", "/usr", "/etc", "/bin", "/sbin", "/var", "/private/etc", "/Applications",
                                          os.environ.get("SystemRoot", ""), os.environ.get("ProgramFiles", ""),
                                          os.environ.get("ProgramFiles(x86)", ""), os.environ.get("ProgramData", "")) if x]
    system += [home / "Library", home / "AppData"]
    if p == Path(p.anchor) or p == home or p in home.parents:
        raise SkillError("Das ist zu viel auf einmal. Gib bitte nur einzelne Ordner frei, z. B. „Videos“.")
    if any(p == s or s in p.parents for s in system) or _hidden(p):
        raise SkillError("System- und versteckte Ordner lassen sich nicht freigeben.")
    r = ROOT.resolve()
    if p == r or r in p.parents or p in r.parents:
        raise SkillError("In diesem Ordner liegt Yvara AI selbst. Den gebe ich nicht frei.")
    return p


def _hidden(p: Path) -> bool:
    return any(x.startswith(".") for x in p.parts[1:])


class Scope:
    """Freigegebene Ordner. Jeder Pfad wird aufgelöst (auch Verknüpfungen) und muss darin liegen."""

    def __init__(self, folders: list[str], studio: Path) -> None:
        self.studio = studio.resolve()
        self.roots: dict[str, Path] = {}
        for f in folders:
            try:
                p = check_root(str(f))
            except SkillError:
                continue
            name = p.name
            while name in self.roots:
                name += " 2"
            self.roots[name] = p

    def allowed(self, p: Path) -> bool:
        try:
            r = Path(p).resolve()
        except (OSError, RuntimeError):
            return False
        if self.studio in r.parents:
            return True
        for root in self.roots.values():
            if root in r.parents:
                return not any(x.startswith(".") for x in r.relative_to(root).parts)
        return False

    def need(self, p: Path) -> Path:
        if not self.allowed(p):
            raise SkillError("Diese Datei liegt nicht in einem freigegebenen Ordner.")
        if not Path(p).is_file():
            raise SkillError(f"„{Path(p).name}“ gibt es nicht mehr.")
        return Path(p).resolve()

    def folder(self, name: str, create: bool = False) -> Path:
        """„Videos“ oder „Videos/Scrims“ -> Pfad."""
        parts = [x for x in re.split(r"[\\/]+", (name or "").strip()) if x]
        root = next((v for k, v in self.roots.items() if parts and k.lower() == parts[0].lower()), None)
        if root is None:
            alias = common_folders().get(parts[0].capitalize()) if parts else None
            root = next((v for v in self.roots.values() if alias and v == alias.resolve()), None)
        if root is None and parts and len(self.roots) == 1 and not re.match(r"[/\\~]|\w:", name.strip()):
            root, parts = next(iter(self.roots.values())), ["", *parts]  # nur ein Ordner freigegeben: „Scrims“ meint „Downloads/Scrims“
        if root is None:
            raise SkillError(f"Der Ordner „{name}“ ist nicht freigegeben. Freigegeben: {', '.join(self.roots) or 'keiner'}.")
        p = root
        for x in parts[1:]:
            if x.startswith(".") or re.search(r'[<>:"|?*\x00-\x1f]', x) or x.rstrip(". ") != x:
                raise SkillError(f"„{x}“ ist kein erlaubter Ordnername.")
            p = p / x
        if p.exists() and (not p.is_dir() or (p.resolve() != root and root not in p.resolve().parents)):
            raise SkillError("Dieser Ordner liegt außerhalb der Freigabe.")
        if create:
            near = next(q for q in (p, *p.parents) if q.exists()).resolve()
            if near != root and root not in near.parents:
                raise SkillError("Dieser Ordner liegt außerhalb der Freigabe.")
            p.mkdir(parents=True, exist_ok=True)
        elif not p.is_dir():
            raise SkillError(f"Den Ordner „{name}“ gibt es nicht.")
        return p

    def find(self, name: str = "", what: str = "", folder: str = "", limit: int = 25) -> list[Path]:
        """Neueste zuerst. what: video | audio | bild | datei"""
        roots = [self.folder(folder)] if folder.strip() else list(self.roots.values())
        words = [w for w in re.split(r"[\s_*]+", name.lower()) if w]
        hits, seen, end = [], 0, time.time() + 15
        for root in roots:
            for d, dirs, files in os.walk(root):
                dirs[:] = [x for x in dirs if not x.startswith(".") and x not in ("node_modules", "$RECYCLE.BIN")
                           and not x.endswith((".app", ".photoslibrary"))]
                for f in files:
                    seen += 1
                    if f.startswith(".") or (what and what != "datei" and kind(f) != what) or not all(w in f.lower() for w in words):
                        continue
                    p = Path(d) / f
                    try:
                        if self.allowed(p):
                            hits.append((p.stat().st_mtime, p))
                    except OSError:
                        continue
                if seen > 200_000 or time.time() > end:
                    break
        return [p for _, p in sorted(hits, key=lambda x: -x[0])[:limit]]


def free_name(p: Path) -> Path:
    n, q = 2, p
    while q.exists():
        q = p.with_name(f"{p.stem} ({n}){p.suffix}")
        n += 1
    return q


def safe_name(name: str, ext: str = "") -> str:
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", name or "").strip(" .")
    s = re.sub(r"\s+", " ", s)[:80] or "Datei"
    if s.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(10)), *(f"LPT{i}" for i in range(10))}:
        s = "_" + s
    return s + ext


def move(p: Path, folder: Path) -> Path:
    return Path(shutil.move(str(p), str(free_name(folder / p.name))))


def copy(p: Path, folder: Path) -> Path:
    return Path(shutil.copy2(p, free_name(folder / p.name)))


def rename(p: Path, name: str) -> Path:
    stem = name[: -len(p.suffix)] if p.suffix and name.lower().endswith(p.suffix.lower()) else name
    return p.rename(free_name(p.with_name(safe_name(stem, p.suffix))))  # Endung bleibt immer gleich


def trash(p: Path) -> None:
    try:
        from send2trash import send2trash
    except ImportError as e:
        raise SkillError("Das Paket für den Papierkorb fehlt noch. Starte Yvara AI einmal neu, dann wird es installiert.") from e
    send2trash(str(p))


def open_file(p: Path) -> None:
    if p.is_file() and p.suffix.lower() in PROGRAMS:
        raise SkillError("Programme und Skripte öffne ich nicht, das musst du selbst machen.")
    if sys.platform == "win32":
        os.startfile(str(p))  # noqa: S606
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(p)], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)


def apps() -> dict[str, Path]:
    """Installierte Programme (Startmenü bzw. Programme-Ordner)."""
    out: dict[str, Path] = {}
    if sys.platform == "win32":
        for env in ("ProgramData", "APPDATA"):
            d = Path(os.environ.get(env, "")) / "Microsoft/Windows/Start Menu/Programs"
            if os.environ.get(env) and d.is_dir():
                for p in d.rglob("*.lnk"):
                    if not re.search(r"uninstall|deinstall", p.stem, re.I):
                        out.setdefault(p.stem, p)
    elif sys.platform == "darwin":
        for d in (Path("/Applications"), Path("/System/Applications"), Path.home() / "Applications"):
            for p in list(d.glob("*.app")) + list(d.glob("*/*.app")) if d.is_dir() else []:
                out.setdefault(p.stem, p)
    return out


NO_APPS = re.compile(r"terminal|powershell|cmd|command prompt|eingabeaufforderung|registr|regedit|script|automator|iterm|bash|python|"
                     r"konsole|console|festplatten|disk utility", re.I)


def find_app(name: str) -> tuple[str, Path]:
    q = name.strip().lower()
    if not q or NO_APPS.search(q):
        raise SkillError("Dieses Programm öffne ich nicht, damit nichts am System kaputtgeht.")
    found = apps()
    best = next((k for k in found if k.lower() == q), None) or min(
        (k for k in found if q in k.lower() and not NO_APPS.search(k)), key=len, default=None)
    if not best:
        raise SkillError(f"Das Programm „{name}“ finde ich nicht.")
    return best, found[best]


def open_app(path: Path) -> None:
    if sys.platform == "win32":
        os.startfile(str(path))  # noqa: S606
    else:
        subprocess.Popen(["open", "-a", str(path)])


def read_text(p: Path, limit: int = 12000) -> str:
    """Textdateien, Word und PDF lesen."""
    ext = p.suffix.lower()
    if p.stat().st_size > 30_000_000:
        raise SkillError("Die Datei ist zu groß zum Lesen.")
    if ext in TEXT:
        return p.read_text(encoding="utf-8", errors="replace")[:limit]
    if ext == ".docx":
        import html

        try:
            with zipfile.ZipFile(p) as z:
                if z.getinfo("word/document.xml").file_size > 50_000_000:
                    raise SkillError("Die Datei ist zu groß zum Lesen.")
                x = z.read("word/document.xml").decode("utf-8", "replace")
        except (KeyError, zipfile.BadZipFile) as e:
            raise SkillError("Diese Word-Datei lässt sich nicht lesen.") from e
        return html.unescape(re.sub(r"<[^>]+>", "", re.sub(r"</w:p>|<w:br/>", "\n", x)))[:limit]
    if ext == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError as e:
            raise SkillError("Das Paket für PDFs fehlt noch. Starte Yvara AI einmal neu, dann wird es installiert.") from e
        try:
            text, n = "", 0
            for page in PdfReader(p).pages:
                text += (page.extract_text() or "") + "\n"
                n += 1
                if len(text) > limit or n > 200:
                    break
        except Exception as e:
            raise SkillError("Dieses PDF lässt sich nicht lesen.") from e
        if not text.strip():
            raise SkillError("In diesem PDF steckt kein lesbarer Text (vermutlich eingescannt).")
        return text[:limit]
    raise SkillError("Lesen kann ich Text, Word und PDF.")
