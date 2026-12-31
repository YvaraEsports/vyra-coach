"""Routen für Selbstlernen, Werkstatt (eigene Funktionen), Team-Werkzeuge und Sicherungen.

Wie die übrige Oberfläche nur auf diesem PC erreichbar (siehe _lan_guard und guard.py).
"""
from __future__ import annotations

import asyncio
import datetime as dt

from aiohttp import web

from .. import backup, extras


def _bad(text: str, status: int = 400):
    return web.json_response({"ok": False, "error": text}, status=status)


def _ok(**kw):
    return web.json_response({"ok": True, **kw})


class V1Routes:
    def __init__(self, ui) -> None:
        self.ui, self.coach, self.cfg = ui, ui.coach, ui.cfg
        r = ui.app.router
        r.add_get("/api/learning", self.learning)
        r.add_post("/api/learning/run", self.learning_run)
        r.add_post("/api/learning/enabled", self.learning_enabled)
        r.add_post("/api/learning/restore", self.learning_restore)
        r.add_post("/api/ideas/{iid}/rate", self.idea_rate)
        r.add_get("/api/plugins", self.plugins)
        r.add_post("/api/plugins", self.plugin_save)
        r.add_post("/api/plugins/draft", self.plugin_draft)
        r.add_get("/api/plugins/{name}", self.plugin_read)
        r.add_delete("/api/plugins/{name}", self.plugin_delete)
        r.add_post("/api/plugins/{name}/enable", self.plugin_enable)
        r.add_post("/api/plugins/{name}/disable", self.plugin_disable)
        r.add_get("/api/teamspeak", self.teamspeak)
        r.add_post("/api/teamspeak", self.teamspeak_save)
        r.add_post("/api/teamspeak/connect", self.teamspeak_connect)
        r.add_post("/api/teamspeak/watch", self.teamspeak_watch)
        r.add_get("/api/goals", self.goals)
        r.add_post("/api/goals", self.goal_save)
        r.add_delete("/api/goals/{gid}", self.goal_delete)
        r.add_get("/api/schedule", self.schedule)
        r.add_post("/api/schedule", self.schedule_add)
        r.add_delete("/api/schedule/{sid}", self.schedule_delete)
        r.add_get("/api/veto", self.veto)
        r.add_post("/api/scoreboard", self.scoreboard)
        r.add_get("/api/backups", self.backups)
        r.add_post("/api/backups", self.backup_now)
        r.add_post("/api/backups/restore", self.backup_restore)

    # -------------------------------------------------------- Selbstlernen
    async def learning(self, _req):
        ln = self.coach.learner
        return web.json_response(ln.status() if ln else {"enabled": False, "unavailable": True})

    async def learning_run(self, _req):
        ln = self.coach.learner
        if ln is None:
            return _bad("Selbstlernen ist nicht geladen", 503)
        if self.coach.tracker.state.active:
            return _bad("Gerade läuft ein Match. Danach geht es wieder.", 409)
        if ln.busy:
            return _bad(f"Sie lernt schon: {ln.busy}", 409)
        st = await self.coach.brain_status(force=True)
        if not st.get("ok"):
            return _bad(st.get("message") or "Die KI ist nicht bereit", 503)
        from ..brain.local_llm import background_task

        return _ok(result=await background_task(ln.run_once(force=True)))

    async def learning_enabled(self, req):
        from .server import save_user_value

        on = bool((await req.json()).get("on"))
        save_user_value(self.cfg, "selflearn.enabled", on)
        return _ok(on=on)

    async def learning_restore(self, req):
        ok = self.coach.db.restore_memory(int((await req.json()).get("id") or 0))
        return _ok() if ok else _bad("Eintrag nicht gefunden", 404)

    async def idea_rate(self, req):
        if not self.coach.library:
            return _bad("Bibliothek fehlt", 503)
        self.coach.library.rate_idea(int(req.match_info["iid"]), bool((await req.json()).get("worked")))
        return _ok()

    # ----------------------------------------------------------- TeamSpeak
    TS_TEXT = {"address": 200, "nickname": 30, "channel": 100, "follow_user": 100, "stun_server": 200}
    TS_SECRET = {"password": 200, "channel_password": 200}

    async def teamspeak(self, _req):
        ts = self.coach.teamspeak
        if ts is None:
            return web.json_response({"unavailable": True})
        conf = {k: str(ts.opt(k) or "") for k in self.TS_TEXT}
        # Passwörter verlassen den Server nie, die Oberfläche erfährt nur, ob eins gespeichert ist
        conf |= {f"has_{k}": bool(ts.opt(k)) for k in self.TS_SECRET} | {"auto_connect": bool(ts.opt("auto_connect", False))}
        return web.json_response({**ts.status(), "settings": conf})

    async def teamspeak_save(self, req):
        from ..teamspeak.bot import split_address
        from ..teamspeak.client import TeamSpeakError
        from .server import save_user_value

        d = await req.json()
        try:
            if str(d.get("address") or "").strip():
                split_address(str(d["address"]))
        except TeamSpeakError as e:
            return _bad(str(e))
        for k, n in {**self.TS_TEXT, **self.TS_SECRET}.items():
            if k in d:
                save_user_value(self.cfg, f"teamspeak.{k}", str(d[k] or "").strip()[:n])
        if "auto_connect" in d:
            save_user_value(self.cfg, "teamspeak.auto_connect", bool(d["auto_connect"]))
        return _ok()

    async def teamspeak_connect(self, req):
        from ..teamspeak.client import TeamSpeakError

        ts = self.coach.teamspeak
        if ts is None:
            return _bad("TeamSpeak ist nicht geladen", 503)
        try:
            if (await req.json()).get("on"):
                await ts.connect()
            else:
                await ts.disconnect()
        except TeamSpeakError as e:
            return _bad(str(e), 502)
        return _ok()

    async def teamspeak_watch(self, req):
        from ..teamspeak.client import TeamSpeakError

        d = await req.json()
        try:
            if d.get("on", True):
                return _ok(person=await self.coach.teamspeak.watch(str(d.get("person") or "")))
            self.coach.set_watch(False, announce=False)
        except TeamSpeakError as e:
            return _bad(str(e), 502)
        return _ok()

    # ----------------------------------------------------------- Werkstatt
    @property
    def pm(self):
        if self.coach.plugins is None:
            raise web.HTTPServiceUnavailable(text="Eigene Funktionen sind nicht geladen")
        return self.coach.plugins

    async def plugins(self, _req):
        return web.json_response({"plugins": self.pm.list(), "examples": self.pm.examples(), "folder": str(self.pm.folder),
                                  "enabled": bool(self.cfg.get_path("plugins.enabled", True))})

    async def plugin_read(self, req):
        try:
            return _ok(code=self.pm.read(req.match_info["name"]))
        except (OSError, ValueError):
            return _bad("Funktion nicht gefunden", 404)

    async def plugin_save(self, req):
        from ..plugins import slug

        d = await req.json()
        name = slug(str(d.get("name") or ""))
        if not name:
            return _bad("Bitte einen Namen eintragen")
        if d.get("new") and self.pm.path(name).exists():
            return _bad(f"„{name}“ gibt es schon. Nimm einen anderen Namen.", 409)
        try:
            return _ok(name=name, check=self.pm.save(name, str(d.get("code") or "")))
        except ValueError as e:
            return _bad(str(e))

    async def plugin_enable(self, req):
        d = await req.json()
        try:
            res = self.pm.enable(req.match_info["name"], bool(d.get("confirmed")), d.get("sha"))
        except (OSError, ValueError):
            return _bad("Funktion nicht gefunden", 404)
        return web.json_response(res)  # ok:false + confirm:true = die App zeigt erst die Nachfrage

    async def plugin_disable(self, req):
        self.pm.disable(req.match_info["name"])
        return _ok()

    async def plugin_delete(self, req):
        try:
            self.pm.delete(req.match_info["name"])
        except ValueError as e:
            return _bad(str(e))
        return _ok()

    async def plugin_draft(self, req):
        d = await req.json()
        wish = str(d.get("wish") or "").strip()
        if len(wish) < 8:
            return _bad("Beschreib kurz, was die Funktion machen soll")
        try:
            return _ok(**await self.pm.draft(wish[:2000], str(d.get("base") or "")))
        except RuntimeError as e:
            return _bad(str(e), 503)

    # ------------------------------------------------------ Ziele, Termine
    async def goals(self, _req):
        return web.json_response(self.coach.db.goals())

    async def goal_save(self, req):
        d = await req.json()
        if d.get("id"):
            if d.get("status") not in ("offen", "geschafft"):
                return _bad("status: offen | geschafft")
            self.coach.db.set_goal(int(d["id"]), d["status"])
            return _ok()
        player, goal = str(d.get("player") or "").strip()[:40], str(d.get("goal") or "").strip()[:300]
        if not player or not goal:
            return _bad("Spieler und Ziel eintragen")
        return _ok(id=self.coach.db.add_goal(player, goal))

    async def goal_delete(self, req):
        self.coach.db.delete_goal(int(req.match_info["gid"]))
        return _ok()

    async def schedule(self, _req):
        return web.json_response([{**r, "text": extras.when_text(r["at"])} for r in self.coach.db.upcoming()])

    async def schedule_add(self, req):
        d = await req.json()
        title = str(d.get("title") or "").strip()[:120]
        try:
            when = dt.datetime.fromisoformat(str(d.get("at") or ""))
        except ValueError:
            return _bad("Datum und Uhrzeit eintragen")
        if not title:
            return _bad("Titel eintragen, z. B. Scrim gegen Atlas")
        if when.timestamp() < dt.datetime.now().timestamp():
            return _bad("Der Termin liegt in der Vergangenheit")
        return _ok(id=self.coach.db.add_event_date(when.timestamp(), title, str(d.get("opponent") or "")[:60]))

    async def schedule_delete(self, req):
        self.coach.db.delete_event_date(int(req.match_info["sid"]))
        return _ok()

    async def veto(self, req):
        v = extras.veto(self.coach.db, str(req.query.get("opponent") or "").strip())
        return web.json_response({**v, "text": extras.veto_text(v, "de", self.coach.kb.modes)})

    async def scoreboard(self, _req):
        try:
            rows = await extras.read_scoreboard(self.coach)
        except RuntimeError as e:
            return _bad(str(e), 409)
        return _ok(players=rows, text=extras.scoreboard_text(rows)) if rows else _bad("Auf dem Bild ist gerade kein Scoreboard zu sehen", 409)

    # --------------------------------------------------------- Sicherungen
    async def backups(self, _req):
        return web.json_response({"items": await asyncio.to_thread(backup.listing), "folder": str(backup.folder()),
                                  "auto": bool(self.cfg.get_path("backup.auto", True))})

    async def backup_now(self, _req):
        p = await asyncio.to_thread(backup.create, "manuell")
        return _ok(name=p.name)

    async def backup_restore(self, req):
        d = await req.json()
        if self.coach.tracker.state.active:
            return _bad("Bitte erst das Match beenden.", 409)
        if d.get("confirm") is not True:
            return _bad("Bitte bestätigen")
        try:
            await asyncio.to_thread(backup.request_restore, str(d.get("name") or ""))
        except Exception as e:
            return _bad(str(e))
        from .. import updater

        asyncio.get_running_loop().call_later(1.5, updater.restart_now)
        return _ok()
