"""Eigene Funktionen (Plugins): Yvara AI selbst erweitern, ohne App-Update.

Jede Datei data/plugins/<name>.py ist eine Funktion. Updates überschreiben den Ordner nie.

Sicherheit:
- Ein Plugin ist ein normales Python-Programm und darf alles, was Yvara AI darf. Deshalb läuft es erst, wenn du es in der App
  einschaltest. Freigegeben ist genau dieser Inhalt: Ändert sich die Datei außerhalb der App, wartet sie auf neue Freigabe.
- Die KI darf Entwürfe schreiben, aber nie einschalten oder ausführen. Vor dem Einschalten zeigt die App auffällige Stellen.
- Über Discord lassen sich keine Plugins anlegen, ändern oder einschalten.
- Fehler stoppen nur das Plugin, nicht Yvara AI. Nach 5 Fehlern in Folge schaltet es sich ab.
"""
from __future__ import annotations

import ast
import asyncio
import hashlib
import inspect
import json
import logging
import re
import time
import traceback
import types
from pathlib import Path

from .config import DATA_DIR

log = logging.getLogger(__name__)
PLUGIN_DIR = DATA_DIR / "plugins"
EXAMPLE_DIR = Path(__file__).parent / "plugin_examples"
NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
MAX_CODE = 200_000
MAX_ERRORS = 5
TIMEOUT_S = 60

RISKY_IMPORTS = {
    "subprocess": "startet andere Programme", "os": "Zugriff auf System und Dateien", "shutil": "kopiert/löscht Dateien",
    "pathlib": "Zugriff auf Dateien", "glob": "Zugriff auf Dateien", "tempfile": "schreibt Dateien",
    "socket": "Netzwerk", "urllib": "Internet", "http": "Internet", "requests": "Internet", "aiohttp": "Internet",
    "httpx": "Internet", "ftplib": "Internet", "smtplib": "verschickt E-Mails", "ctypes": "direkter Systemzugriff",
    "importlib": "lädt anderen Code nach", "pickle": "kann fremden Code ausführen", "winreg": "Windows-Registry",
    "sys": "Zugriff auf das Programm", "multiprocessing": "startet Prozesse", "webbrowser": "öffnet Webseiten",
    "sqlite3": "Zugriff auf Datenbanken", "coach": "Zugriff auf das Innere von Yvara AI",
}
RISKY_CALLS = {"eval": "führt Text als Code aus", "exec": "führt Text als Code aus", "compile": "erzeugt Code",
               "open": "öffnet Dateien", "__import__": "lädt anderen Code nach", "getattr": "greift versteckt auf Inneres zu",
               "globals": "greift auf Inneres zu"}


def slug(name: str) -> str:
    s = (name or "").strip().lower().translate(str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss", " ": "_"}))
    return re.sub(r"[^a-z0-9_-]", "", s).strip("-_")[:40]


def check_code(code: str) -> dict:
    """Code prüfen, OHNE ihn auszuführen: Syntax, Aufbau und auffällige Stellen."""
    if len(code) > MAX_CODE:
        return {"ok": False, "error": "Die Datei ist zu groß.", "risks": []}
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError) as e:
        line = getattr(e, "lineno", None)
        return {"ok": False, "error": f"Schreibfehler{f' in Zeile {line}' if line else ''}: {getattr(e, 'msg', e)}", "line": line,
                "risks": []}
    risks: list[str] = []
    hooks = 0
    for node in ast.walk(tree):
        mods = []
        if isinstance(node, ast.Import):
            mods = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            mods = [node.module or "."]
        for m in mods:
            top = m.split(".")[0]
            if m != "coach.plugin_api" and (top in RISKY_IMPORTS or top == ""):
                risks.append(f"Zeile {node.lineno}: import {m} – {RISKY_IMPORTS.get(top, 'lädt Inneres von Yvara AI')}")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in RISKY_CALLS:
            risks.append(f"Zeile {node.lineno}: {node.func.id}() – {RISKY_CALLS[node.func.id]}")
        if isinstance(node, ast.Attribute) and (node.attr.startswith("__") or node.attr == "coach"):
            risks.append(f"Zeile {node.lineno}: .{node.attr} – Zugriff auf das Innere von Yvara AI")
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for d in node.decorator_list:
                f = d.func if isinstance(d, ast.Call) else d
                if getattr(f, "id", getattr(f, "attr", "")) in ("command", "on", "every", "tool"):
                    hooks += 1
    if not hooks:
        return {"ok": False, "error": "Es fehlt ein Baustein: mindestens eine Funktion braucht @command, @on, @every oder @tool.",
                "risks": risks}
    return {"ok": True, "error": "", "risks": list(dict.fromkeys(risks))}


def _sha(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


class Store(dict):
    """Kleiner Speicher pro Plugin (bleibt nach Neustart erhalten): ctx.store["punkte"] = 3; ctx.store.save()"""

    def __init__(self, path: Path) -> None:
        self._path = path
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        super().__init__(data if isinstance(data, dict) else {})

    def save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(self), ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self._path)


class Context:
    """Das bekommt jedes Plugin als ctx."""

    def __init__(self, name: str, coach, folder: Path, loop) -> None:
        self.coach = coach
        self.store = Store(folder / "speicher" / f"{name}.json")
        self.log = logging.getLogger(f"plugin.{name}")
        self._loop = loop

    @property
    def lang(self) -> str:
        """„de“ oder „en“"""
        return self.coach.lang

    @property
    def team(self) -> str:
        return self.coach.team.name

    @property
    def players(self) -> list[str]:
        return [p.get("ingame", "") for p in self.coach.roster()]

    @property
    def match(self) -> dict:
        st = self.coach.tracker.state
        return {"active": st.active, "mode": st.mode, "map": st.map, "opponent": st.opponent, "ours": st.score_ours,
                "enemy": st.score_enemy}

    def say(self, text: str) -> None:
        """Sagt den Text laut."""
        self._call(self.coach.say, str(text), 2, 30.0)

    def remember(self, fact: str) -> None:
        """Merkt sich einen Satz dauerhaft im Team-Gedächtnis."""
        self._call(self.coach.db.add_memory, str(fact)[:400], "plugin")

    async def ask(self, question: str) -> str:
        """Fragt die KI und gibt ihre Antwort zurück (nur in „async def“: await ctx.ask(...))."""
        return await self.coach.llm.ask("You help a plugin of a Call of Duty coach app. Answer briefly, in the language of the "
                                        "question, without markdown.", str(question)) or ""

    async def post(self, text: str) -> None:
        """Schreibt in den Discord-Report-Kanal (nur wenn privacy.discord_reports an ist)."""
        await self.coach.notify(str(text)[:1900])

    def _call(self, fn, *args) -> None:
        # Normale „def“-Funktionen laufen in einem eigenen Thread – zurück in die Hauptschleife
        self._loop.call_soon_threadsafe(lambda: fn(*args))


class Plugin:
    def __init__(self, name: str) -> None:
        self.name = name
        self.title = name
        self.about = ""
        self.commands: list[tuple[str, object]] = []
        self.events: list[tuple[str, object]] = []
        self.timers: list[list] = []  # [Sekunden, Funktion, nächster Lauf]
        self.tools: list[tuple[dict, object]] = []
        self.ctx: Context | None = None
        self.errors = 0


class PluginManager:
    def __init__(self, cfg, coach, folder: Path = PLUGIN_DIR) -> None:
        self.cfg, self.coach, self.folder = cfg, coach, folder
        self.active: dict[str, Plugin] = {}
        self.problems: dict[str, str] = {}
        self._tasks: set[asyncio.Task] = set()
        folder.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------- Dateien
    @property
    def _state_file(self) -> Path:
        return self.folder / "freigaben.json"

    def _approved(self) -> dict[str, str]:
        try:
            d = json.loads(self._state_file.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _set_approved(self, name: str, sha: str | None) -> None:
        d = self._approved()
        if sha:
            d[name] = sha
        else:
            d.pop(name, None)
        self._state_file.write_text(json.dumps(d, indent=1), encoding="utf-8")

    def path(self, name: str) -> Path:
        if not NAME_RE.fullmatch(name or ""):
            raise ValueError("Name: nur Buchstaben, Zahlen, _ und -")
        return self.folder / f"{name}.py"

    def read(self, name: str) -> str:
        return self.path(name).read_text(encoding="utf-8")

    def save(self, name: str, code: str) -> dict:
        """Speichern schaltet nie ein: Eine geänderte Funktion braucht wieder deine Freigabe."""
        p = self.path(name)
        code = code.replace("\r\n", "\n")
        if len(code) > MAX_CODE:
            raise ValueError("Die Datei ist zu groß.")
        if not p.exists() or p.read_text(encoding="utf-8") != code:
            self.disable(name)
            p.write_text(code, encoding="utf-8", newline="\n")
        return check_code(code)

    def delete(self, name: str) -> None:
        self.disable(name)
        self.path(name).unlink(missing_ok=True)
        (self.folder / "speicher" / f"{name}.json").unlink(missing_ok=True)

    def list(self) -> list[dict]:
        out = []
        approved = self._approved()
        for p in sorted(self.folder.glob("*.py")):
            if not NAME_RE.fullmatch(p.stem):
                continue
            code = p.read_text(encoding="utf-8", errors="replace")
            pl, chk = self.active.get(p.stem), check_code(code)
            changed = p.stem in approved and approved[p.stem] != _sha(code)
            out.append({"name": p.stem, "title": pl.title if pl else _const(code, "NAME") or p.stem,
                        "about": pl.about if pl else _const(code, "BESCHREIBUNG"), "on": pl is not None,
                        "commands": [w for w, _ in pl.commands] if pl else [], "changed": changed, "ok": chk["ok"],
                        "error": self.problems.get(p.stem) or chk["error"], "risks": chk["risks"]})
        return out

    @staticmethod
    def examples() -> list[dict]:
        return [{"name": p.stem, "title": _const(c, "NAME") or p.stem, "about": _const(c, "BESCHREIBUNG"), "code": c}
                for p in sorted(EXAMPLE_DIR.glob("*.py")) for c in [p.read_text(encoding="utf-8")]]

    # -------------------------------------------------------------- Laden
    def load_all(self) -> None:
        """Beim Start: alles laden, was freigegeben und seitdem unverändert ist."""
        if not self.cfg.get_path("plugins.enabled", True):
            log.info("Eigene Funktionen sind aus (plugins.enabled: false)")
            return
        for name, sha in self._approved().items():
            try:
                code = self.read(name)
            except (OSError, ValueError):
                continue
            if _sha(code) != sha:
                self.problems[name] = "Datei wurde außerhalb der App geändert – bitte prüfen und neu einschalten."
                log.warning("Eigene Funktion „%s“ wurde geändert und wartet auf neue Freigabe", name)
                continue
            self._load(name, code)

    def enable(self, name: str, confirmed: bool = False, sha: str | None = None) -> dict:
        """Einschalten. Bei auffälligen Stellen erst nach ausdrücklicher Bestätigung genau dieses Inhalts."""
        if not self.cfg.get_path("plugins.enabled", True):
            return {"ok": False, "error": "Eigene Funktionen sind ausgeschaltet (plugins.enabled in config.yaml)."}
        code = self.read(name)
        chk = check_code(code)
        if not chk["ok"]:
            return chk
        if not confirmed or sha != _sha(code):
            return {"ok": False, "confirm": True, "risks": chk["risks"], "sha": _sha(code), "error": "Bitte erst bestätigen."}
        self.disable(name)
        if not self._load(name, code):
            return {"ok": False, "error": self.problems.get(name, "Laden fehlgeschlagen"), "risks": chk["risks"]}
        self._set_approved(name, _sha(code))
        return {"ok": True}

    def disable(self, name: str) -> None:
        self.active.pop(name, None)
        self.problems.pop(name, None)
        self._set_approved(name, None)

    def _load(self, name: str, code: str) -> bool:
        pl = Plugin(name)
        mod = types.ModuleType(f"yvara_plugin_{name.replace('-', '_')}")
        mod.__file__ = str(self.path(name))
        try:
            exec(compile(code, mod.__file__, "exec"), mod.__dict__)  # noqa: S102 – vom Nutzer freigegebener Code
            pl.title = str(getattr(mod, "NAME", "") or name)[:60]
            pl.about = str(getattr(mod, "BESCHREIBUNG", "") or "")[:200]
            pl.ctx = Context(name, self.coach, self.folder, asyncio.get_running_loop())
            for fn in list(vars(mod).values()):
                for h in getattr(fn, "_yvara", []) if callable(fn) else []:
                    if h["kind"] == "command":
                        pl.commands += [(w, fn) for w in h["words"]]
                    elif h["kind"] == "event":
                        pl.events.append((h["event"], fn))
                    elif h["kind"] == "timer":
                        pl.timers.append([h["seconds"], fn, time.time() + h["seconds"]])
                    elif h["kind"] == "tool":
                        props = {k: {"type": "string", "description": str(v)} for k, v in h["params"].items()}
                        spec = {"name": re.sub(r"\W", "_", h["name"])[:48], "description": h["description"][:400],
                                "input_schema": {"type": "object", "properties": props, "required": list(props),
                                                 "additionalProperties": False}}
                        pl.tools.append((spec, fn))
        except Exception as e:
            self.problems[name] = f"{type(e).__name__}: {e}{_line(e, mod.__file__)}"
            log.warning("Eigene Funktion „%s“ lädt nicht: %s", name, self.problems[name])
            return False
        self.problems.pop(name, None)
        self.active[name] = pl
        log.info("Eigene Funktion geladen: %s", pl.title)
        return True

    # ------------------------------------------------------------ Ausführen
    async def _run(self, pl: Plugin, fn, *args, **kw):
        """Funktion ausführen. Fehler bleiben im Plugin. Gibt (geklappt, Ergebnis) zurück."""
        try:
            if inspect.iscoroutinefunction(fn):
                res = await asyncio.wait_for(fn(pl.ctx, *args, **kw), TIMEOUT_S)
            else:
                res = await asyncio.wait_for(asyncio.to_thread(fn, pl.ctx, *args, **kw), TIMEOUT_S)
            pl.errors = 0
            return True, res
        except Exception as e:
            pl.errors += 1
            why = "hat zu lange gebraucht" if isinstance(e, asyncio.TimeoutError) else f"{type(e).__name__}: {e}"
            self.problems[pl.name] = why + _line(e, str(self.path(pl.name)))
            log.warning("Eigene Funktion „%s“: %s", pl.title, self.problems[pl.name])
            if pl.errors >= MAX_ERRORS and self.active.get(pl.name) is pl:
                msg = self.problems[pl.name]
                self.disable(pl.name)
                self.problems[pl.name] = f"Nach {MAX_ERRORS} Fehlern abgeschaltet. Letzter Fehler: {msg}"
            return False, None

    def _find(self, text: str):
        norm = " ".join(re.sub(r"[^\w\s]", " ", text.lower()).split())
        best = None
        for pl in self.active.values():
            for w, fn in pl.commands:
                if (norm == w or norm.startswith(w + " ")) and (best is None or len(w) > len(best[1])):
                    best = (pl, w, fn)
        return best

    async def command(self, text: str) -> str | None:
        """Passt der Satz zu einem eigenen Befehl? Dann ausführen und die Antwort zurückgeben (None = kein Befehl)."""
        hit = self._find(text)
        if not hit:
            return None
        pl, w, fn = hit
        m = re.match(r"\W*" + r"\W+".join(re.escape(x) for x in w.split()) + r"\W*", text, re.I)
        rest = text[m.end():].strip() if m else ""
        ok, res = await self._run(pl, fn, rest)
        if not ok:
            return (f"Deine Funktion {pl.title} hatte einen Fehler. Details stehen in der App unter Werkstatt."
                    if self.coach.lang == "de" else f"Your plugin {pl.title} had an error. See the workshop tab in the app.")
        return str(res).strip()[:4000] if res else ""

    def emit(self, event: str, **data) -> None:
        """Ereignis an alle Plugins geben – im Hintergrund, bremst Yvara AI nicht."""
        for pl in list(self.active.values()):
            for ev, fn in pl.events:
                if ev == event:
                    t = asyncio.create_task(self._run(pl, fn, dict(data)))
                    self._tasks.add(t)
                    t.add_done_callback(self._tasks.discard)

    def tools(self) -> list[dict]:
        return [spec for pl in self.active.values() for spec, _ in pl.tools]

    async def call_tool(self, name: str, data: dict) -> str | None:
        for pl in list(self.active.values()):
            for spec, fn in pl.tools:
                if spec["name"] == name:
                    args = {k: str((data or {}).get(k, "")) for k in spec["input_schema"]["properties"]}
                    ok, res = await self._run(pl, fn, **args)
                    return str(res)[:4000] if ok else "error: the plugin failed"
        return None

    async def run_timers(self) -> None:
        while True:
            await asyncio.sleep(5)
            for pl in list(self.active.values()):
                for tm in pl.timers:
                    if time.time() >= tm[2]:
                        tm[2] = time.time() + tm[0]
                        await self._run(pl, tm[1])

    # ----------------------------------------------------------- KI-Entwurf
    async def draft(self, wish: str, base: str = "") -> dict:
        """Die KI schreibt einen Entwurf. Er wird nur zurückgegeben: nicht gespeichert, nicht ausgeführt."""
        from .brain import prompts as P

        api = (Path(__file__).parent / "plugin_api.py").read_text(encoding="utf-8") + "\n" + CTX_DOC
        example = (EXAMPLE_DIR / "strafpunkte.py").read_text(encoding="utf-8")
        # kein .format: API und Beispiel enthalten geschweifte Klammern
        system = P.PLUGIN_WRITE.replace("{api}", api).replace("{example}", example)
        content = f"WISH: {wish}" + (f"\n\nCHANGE THIS EXISTING PLUGIN:\n{base[:12000]}" if base.strip() else "")
        error = code = ""
        for _ in range(2):
            text = await self.coach.llm.ask(system, content + error, deep=True, max_tokens=4000)
            if not text:
                raise RuntimeError("Die KI hat nicht geantwortet (läuft Ollama?)")
            m = re.search(r"```(?:python|py)?\s*\n(.*?)```", text, re.S)
            code = (m.group(1) if m else text).strip() + "\n"
            chk = check_code(code)
            if chk["ok"]:
                break
            error = f"\n\nYOUR LAST ATTEMPT HAD AN ERROR: {chk['error']}\n{code}\nReturn the full corrected plugin."
        return {"code": code, "check": chk, "name": slug(_const(code, "NAME")) or "neue_funktion"}


CTX_DOC = "ctx offers:\n" + "\n".join(
    f"- ctx.{n}{'' if isinstance(v, property) else str(inspect.signature(v)).replace('(self, ', '(')}: "
    f"{(v.fget if isinstance(v, property) else v).__doc__ or ''}"
    for n, v in vars(Context).items() if not n.startswith("_")) + (
    "\n- ctx.match: dict with active, mode, map, opponent, ours, enemy"
    "\n- ctx.store: dict that survives restarts, call ctx.store.save() after changes"
    "\n- ctx.log.info(text)")


def _const(code: str, name: str) -> str:
    """NAME = "…" aus dem Code lesen, ohne ihn auszuführen."""
    try:
        for node in ast.parse(code).body:
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str) \
                    and any(getattr(t, "id", "") == name for t in node.targets):
                return node.value.value[:200]
    except (SyntaxError, ValueError):
        pass
    return ""


def _line(e: BaseException, file: str) -> str:
    lines = [f.lineno for f in traceback.extract_tb(e.__traceback__) if f.filename == file]
    return f" (Zeile {lines[-1]})" if lines else ""
