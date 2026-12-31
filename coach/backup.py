"""Sicherungen: alles, was Yvara AI gelernt hat, als ZIP in data/backups – automatisch einmal am Tag.

Drin: Teams (Gedächtnis, Chats, Statistik, Strats, Reports), Taktik-Bibliothek, Lern-Tagebuch, eigene Funktionen,
Caster-Wissen, eure Map-Infos (maps.yaml) und config.yaml.
Nicht drin: .env (Discord-Token), Stimmen, Clip-Bilder, KI-Modelle, Zwischenspeicher.
Zurückspielen passiert beim nächsten Start, bevor die Datenbanken offen sind. Vorher wird der jetzige Stand gesichert.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import tempfile
import time
import zipfile
from pathlib import Path

from .config import ROOT

log = logging.getLogger(__name__)
FOLDERS = ("data/teams", "data/library", "data/learning", "data/plugins", "data/caster", "data/studio/skills")
FILES = ("config.yaml", "data/active_team.txt", "data/knowledge/maps.yaml", "data/studio/regeln.json")
SKIP_DIRS = {"clips", "__pycache__"}
NAME_RE = re.compile(r"yvara_\d{4}-\d{2}-\d{2}_\d{6}(_\w+)?\.zip")
KEEP = 10


def folder(root: Path = ROOT) -> Path:
    return root / "data" / "backups"


def _sources(root: Path):
    for f in FILES:
        if (root / f).is_file():
            yield root / f
    for d in FOLDERS:
        for p in sorted((root / d).rglob("*")) if (root / d).is_dir() else []:
            if p.is_file() and not p.is_symlink() and not SKIP_DIRS & set(p.relative_to(root).parts) \
                    and not p.name.endswith(("-journal", "-wal", "-shm", ".tmp")):
                yield p


def create(kind: str = "auto", root: Path = ROOT) -> Path:
    out = folder(root)
    out.mkdir(parents=True, exist_ok=True)
    target = out / f"yvara_{time.strftime('%Y-%m-%d_%H%M%S')}_{kind}.zip"
    tmp = target.with_suffix(".part")
    try:
        with tempfile.TemporaryDirectory() as td, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
            for i, p in enumerate(_sources(root)):
                rel = p.relative_to(root).as_posix()
                if p.suffix == ".db":  # laufende Datenbank: sauberer Schnappschuss statt halb geschriebener Datei
                    snap = Path(td) / f"{i}.db"
                    src, dst = sqlite3.connect(str(p)), sqlite3.connect(str(snap))
                    try:
                        src.backup(dst)
                    finally:
                        src.close()
                        dst.close()
                    zf.write(snap, rel)
                else:
                    zf.write(p, rel)
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)
    autos = [b for b in listing(root) if b["name"].endswith("_auto.zip")]
    for old in autos[KEEP:]:  # nur automatische Sicherungen aufräumen, eigene bleiben
        (out / old["name"]).unlink(missing_ok=True)
    log.info("Sicherung angelegt: %s", target.name)
    return target


def listing(root: Path = ROOT) -> list[dict]:
    if not folder(root).is_dir():
        return []
    rows = [{"name": p.name, "ts": p.stat().st_mtime, "bytes": p.stat().st_size}
            for p in folder(root).glob("*.zip") if NAME_RE.fullmatch(p.name)]
    return sorted(rows, key=lambda r: r["name"], reverse=True)


def due(root: Path = ROOT, hours: float = 24) -> bool:
    rows = listing(root)
    return not rows or time.time() - max(r["ts"] for r in rows) > hours * 3600


def get(name: str, root: Path = ROOT) -> Path:
    p = folder(root) / name
    if not NAME_RE.fullmatch(name or "") or not p.is_file():
        raise ValueError("Sicherung nicht gefunden")
    return p


def request_restore(name: str, root: Path = ROOT) -> None:
    """Fürs Zurückspielen beim nächsten Start vormerken (vorher prüfen, ob die Datei heil ist)."""
    with zipfile.ZipFile(get(name, root)) as zf:
        if zf.testzip():
            raise ValueError("Diese Sicherung ist beschädigt")
    (root / "data" / "restore.json").write_text(json.dumps({"name": name}), encoding="utf-8")


def _allowed(rel: str) -> bool:
    parts = rel.split("/")
    return "\\" not in rel and ":" not in rel and ".." not in parts and "" not in parts \
        and (rel in FILES or any(rel.startswith(d + "/") for d in FOLDERS))


def apply_pending(root: Path = ROOT) -> str:
    """Beim Start, VOR dem Öffnen der Datenbanken: vorgemerkte Sicherung zurückspielen. Gibt ihren Namen zurück."""
    marker = root / "data" / "restore.json"
    if not marker.exists():
        return ""
    try:
        name = json.loads(marker.read_text(encoding="utf-8"))["name"]
        marker.unlink()  # zuerst weg: ein Fehler darf nicht jeden weiteren Start blockieren
        src = get(name, root)
        create("vorher", root)
        with zipfile.ZipFile(src) as zf:
            for info in zf.infolist():
                if info.is_dir() or not _allowed(info.filename):
                    continue
                dest = root / info.filename
                dest.parent.mkdir(parents=True, exist_ok=True)
                part = dest.with_name(dest.name + ".part")
                part.write_bytes(zf.read(info))
                part.replace(dest)
                if dest.suffix == ".db":
                    for ext in ("-journal", "-wal", "-shm"):
                        dest.with_name(dest.name + ext).unlink(missing_ok=True)
        log.info("Sicherung zurückgespielt: %s", name)
        return name
    except Exception as e:
        marker.unlink(missing_ok=True)
        log.error("Sicherung konnte nicht zurückgespielt werden: %s", e)
        return ""
