"""Routen für den Tab „Studio“. Wie die übrige Oberfläche nur auf diesem Computer erreichbar (_lan_guard, guard.py)."""
from __future__ import annotations

import asyncio
import mimetypes
import secrets
import subprocess
import sys
import urllib.parse
from pathlib import Path

from aiohttp import web

from ..skills import SkillError, files, media
from ..skills.studio import DO_MEDIA_RE, LEARN_RE, NOW_RE, OPEN, PC_RE, WEB_RE
from .v1_routes import _bad, _ok

MAX_UPLOAD = 20 * 1024**3
INLINE = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".mp4", ".mov", ".m4v", ".webm", ".mkv", ".mp3", ".wav", ".m4a", ".ogg", ".flac"}


def uploaded(studio, ids) -> list[Path]:
    """Hochgeladene Dateien anhand ihrer Kennung (kein Pfad vom Browser)."""
    out = []
    for i in ids or []:
        d = studio.uploads / str(i)
        if not str(i).isalnum() or not d.is_dir():
            raise SkillError("Eine angehängte Datei gibt es nicht mehr. Häng sie bitte neu an.")
        out += sorted(p for p in d.iterdir() if p.is_file())
    return out


def chat_job(coach, sid: int, text: str, web_flag: bool, file_ids=None):
    """Chat-Nachricht -> Studio-Auftrag, wenn sie einer ist. None = normales Gespräch."""
    st = getattr(coach, "studio", None)
    if st is None:
        return None
    pm = getattr(coach, "plugins", None)
    if pm is not None and pm._find(text):
        return None  # eigene Befehle aus der Werkstatt gehen vor
    kind = "neu" if file_ids else st.wants(text, sid)
    if not kind:
        return None
    if kind == "neu" and not file_ids and web_flag and coach._web_ok() and (WEB_RE.search(text) or NOW_RE.search(text)) \
            and not (PC_RE.search(text) or LEARN_RE.search(text) or DO_MEDIA_RE.search(text)):
        return None  # Recherche-Schalter ist an: Der Chat sucht selbst
    ups = uploaded(st, file_ids)
    history = coach.db.chat(sid, limit=8)
    if not history:
        coach.db.rename_session(sid, text[:60])
    try:
        if kind == "feedback":
            job = st.feedback(st.session_job(sid), text)
        else:
            talk = "\n".join(f"{m['role']}: {m['text'][:300]}" for m in history[-6:] if m["text"])
            job = st.submit(text, ups, session=sid, source="chat", context=f"CONVERSATION BEFORE:\n{talk}\n\n" if talk else "")
    finally:
        coach.db.add_chat(sid, "user", text, "de")
    return job


class StudioRoutes:
    def __init__(self, ui) -> None:
        self.ui, self.coach, self.cfg = ui, ui.coach, ui.cfg
        r = ui.app.router
        for method, path, fn in (
                ("GET", "", self.state), ("POST", "/upload", self.upload), ("POST", "/jobs", self.submit), ("POST", "/direct", self.direct),
                ("GET", "/jobs/{id}", self.job), ("POST", "/jobs/{id}/answer", self.answer), ("POST", "/jobs/{id}/stop", self.stop),
                ("POST", "/jobs/{id}/feedback", self.feedback), ("GET", "/jobs/{id}/file/{n}", self.file),
                ("DELETE", "/jobs/{id}", self.delete), ("POST", "/open", self.open_folder), ("POST", "/access", self.access),
                ("POST", "/install", self.install), ("POST", "/rules", self.rules), ("POST", "/skills", self.skill_save),
                ("POST", "/skills/{id}/{what}", self.skill_do), ("DELETE", "/skills/{id}", self.skill_delete)):
            r.add_route(method, "/api/studio" + path, self._safe(fn))

    def _safe(self, fn):
        async def handler(req):
            if self.st is None:
                return _bad("Das Studio ist nicht geladen", 503)
            try:
                return await fn(req)
            except SkillError as e:
                return _bad(str(e))
        return handler

    @property
    def st(self):
        return getattr(self.coach, "studio", None)

    def _job(self, req):
        j = self.st.jobs.get(req.match_info["id"])
        if not j:
            raise SkillError("Diesen Auftrag gibt es nicht mehr.")
        return j

    async def state(self, _req):
        st = self.st
        common = await asyncio.to_thread(files.common_folders)
        folders = [str(x) for x in self.cfg.get_path("studio.folders", []) or []]
        return web.json_response({
            "jobs": [j.public() for j in sorted(st.jobs.values(), key=lambda j: -j.ts)[:30]], "genai": await st.genai.status(),
            "pc_access": st.pc_access, "folders": folders, "common": {k: str(v) for k, v in common.items()},
            "guest_images": bool(self.cfg.get_path("studio.guest_images", False)), "rules": st.rules(), "skills": st.skills.list()})

    async def upload(self, req):
        """Dateien Stück für Stück speichern (auch große Videos, ohne den Arbeitsspeicher zu füllen)."""
        import shutil

        out = []
        async for part in await req.multipart():
            if not part.filename:
                continue
            uid = secrets.token_hex(8)
            d = self.st.uploads / uid
            d.mkdir(parents=True, exist_ok=True)
            name = Path(part.filename.replace("\\", "/")).name
            p = d / files.safe_name(Path(name).stem, "".join(c for c in Path(name).suffix[:10] if c.isalnum() or c == "."))
            size, room = 0, shutil.disk_usage(d).free - 2 * 1024**3
            try:
                with open(p, "wb") as f:
                    while chunk := await part.read_chunk(1024 * 1024):
                        size += len(chunk)
                        if size > min(MAX_UPLOAD, room):
                            raise SkillError("Dafür ist nicht genug Platz frei.")
                        await asyncio.to_thread(f.write, chunk)
            except BaseException:
                shutil.rmtree(d, ignore_errors=True)
                raise
            out.append({"id": uid, "name": p.name, "kind": media.kind(p)})
        return _ok(files=out)

    async def submit(self, req):
        d = await req.json()
        text = str(d.get("text") or "").strip()
        if not text:
            return _bad("Schreib kurz dazu, was ich machen soll.")
        return _ok(job=self.st.submit(text, uploaded(self.st, d.get("files"))).public())

    async def direct(self, req):
        d = await req.json()
        ups = uploaded(self.st, d.get("files"))
        if not ups:
            return _bad("Häng zuerst eine Datei an.")
        return _ok(job=self.st.direct(str(d.get("action")), dict(d.get("args") or {}), ups).public())

    async def job(self, req):
        return web.json_response(self._job(req).public())

    async def answer(self, req):
        d = await req.json()
        self.st.answer(self._job(req), str(d.get("token")), d.get("ok") is True)
        return _ok()

    async def stop(self, req):
        self.st.stop(self._job(req))
        return _ok()

    async def feedback(self, req):
        d, j = await req.json(), self._job(req)
        if d.get("good"):
            self.st.like(j)
            return _ok(skill=len([s for s in j.steps if s["ok"]]) >= 2 and not j.skills)
        text = str(d.get("text") or "").strip()
        if not text:
            return _bad("Schreib kurz, was anders sein soll.")
        return _ok(job=self.st.feedback(j, text).public())

    async def file(self, req):
        """Ergebnis anzeigen oder herunterladen. Nur Dateien, die dieser Auftrag selbst erzeugt hat."""
        j, n = self._job(req), int(req.match_info["n"]) if req.match_info["n"].isdigit() else -1
        if not 0 <= n < len(j.outputs) or not j.outputs[n].is_file():
            raise web.HTTPNotFound(text="Die Datei gibt es nicht mehr")
        p = j.outputs[n]
        inline = p.suffix.lower() in INLINE and "download" not in req.query
        return web.FileResponse(p, headers={
            "Content-Type": mimetypes.guess_type(p.name)[0] or "application/octet-stream", "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{urllib.parse.quote(p.name)}"})

    async def delete(self, req):
        j = self._job(req)
        if j.state in OPEN:
            return _bad("Der Auftrag läuft noch.")
        self.st.jobs.pop(j.id)
        self.st._save()
        return _ok()

    async def open_folder(self, _req):
        d = self.st.files_dir
        d.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            subprocess.Popen(["explorer", str(d)])
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(d)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return _ok()

    async def access(self, req):
        """PC-Zugriff, freigegebene Ordner und Discord-Bilder."""
        from .server import save_user_value

        d = await req.json()
        if "folders" in d:
            ok = [str(await asyncio.to_thread(files.check_root, str(f))) for f in list(d["folders"])[:20]]
            save_user_value(self.cfg, "studio.folders", list(dict.fromkeys(ok)))
        for k in ("pc_access", "guest_images"):
            if k in d:
                save_user_value(self.cfg, f"studio.{k}", d[k] is True)
        return _ok(folders=self.cfg.get_path("studio.folders", []))

    async def install(self, req):
        d = await req.json()
        if d.get("stop"):
            self.st.genai.stop_install()
        elif d.get("part") in ("image", "video"):
            await asyncio.to_thread(self.st.genai.hw)
            self.st.genai.install(d["part"])
        else:
            return _bad("Unbekannter Teil")
        return _ok()

    async def rules(self, req):
        d = await req.json()
        self.st.set_rules([str(x).strip()[:240] for x in d.get("rules") or [] if str(x).strip()])
        return _ok()

    async def skill_save(self, req):
        d = await req.json()
        return _ok(skill=self.st.skills.save(d, d.get("id") or None, "" if d.get("id") else "von dir geschrieben"))

    async def skill_do(self, req):
        sid, what = req.match_info["id"], req.match_info["what"]
        if what == "practice":
            return _ok(job=(await self.st.practice(sid)).public())
        if what == "undo":
            return _ok(skill=self.st.skills.undo(sid))
        return _bad("Unbekannt", 404)

    async def skill_delete(self, req):
        self.st.skills.delete(req.match_info["id"])
        return _ok()
