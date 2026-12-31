"""Selbstlernen: Yvara AI wird im laufenden Betrieb besser – ohne Update und ohne dass jemand etwas programmiert.

Wichtig zu wissen: Das KI-Modell selbst (z. B. gemma3) ändert sich dabei NICHT. Was wächst, ist ihr Wissen: alles hier
wird dauerhaft gespeichert und bei jeder Antwort benutzt. Genau das macht sie mit der Zeit zu EUREM Coach.

Was passiert von selbst, solange die App läuft:
  Korrekturen     „Nein, das stimmt nicht, der Hill dauert 60 Sekunden“ -> gilt ab sofort in jeder Antwort.
  Wissenslücken   aus euren Fragen und schwachen Ergebnissen -> danach sucht die Fortbildung gezielt Videos.
  Aufräumen       doppelte Erinnerungen zusammenfassen, Überholtes ins Archiv (nichts wird endgültig gelöscht).
  Eigene Zahlen   Schwachstellen und Trends direkt aus euren Match-Daten (gerechnet, nicht von der KI geraten).
  Lern-Tagebuch   was wann gelernt wurde und wie das Wissen wächst.

Alles läuft als Hintergrund-Arbeit: nur im Leerlauf, nie im Match, und Gespräche haben immer Vorrang.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
from pathlib import Path

from .brain import prompts as P
from .brain.search import tokens
from .config import DATA_DIR

log = logging.getLogger(__name__)
LEARN_DB = DATA_DIR / "learning" / "learning.db"
CORRECTION_SRC = "korrektur"

SCHEMA = """
CREATE TABLE IF NOT EXISTS journal (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, kind TEXT, text TEXT);
CREATE TABLE IF NOT EXISTS questions (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, text TEXT);
CREATE TABLE IF NOT EXISTS gaps (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, topic TEXT, why TEXT, query TEXT,
  status TEXT DEFAULT 'offen');
CREATE TABLE IF NOT EXISTS snapshots (day TEXT PRIMARY KEY, data TEXT);
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT);
"""

CORRECT_RE = re.compile(
    r"(\b(das |dass )?(stimmt|passt) (so |ja |doch |aber |gar |überhaupt )*nicht\b|\b(das|dass) (ist|war) (so |ja |doch |aber |leider |total |komplett )*"
    r"(falsch|quatsch|unsinn|nicht richtig|nicht wahr|gelogen)\b|\bfalsch (coach|yvara)\b|^(nein|nee|ne) (das|es|der|die|wir|ich|du)\b|"
    r"\bdu (liegst|hast) (da |das )?(falsch|unrecht)\b|\bin wirklichkeit\b|\brichtig (ist|wäre|waere|heißt)\b|\bkorrektur\b|"
    r"\bthat'?s (not (right|true|correct)|wrong|incorrect)\b|\byou'?re wrong\b|\bactually (it|the|we|you|that)\b)")


def is_correction(text: str) -> bool:
    norm = " ".join(re.sub(r"[^\w\s']", " ", (text or "").lower()).split())
    return len(norm.split()) >= 3 and bool(CORRECT_RE.search(norm))


# ------------------------------------------------------------------ Aufräumen
def similar_groups(mems: list[dict], min_sim: float = 0.4, max_group: int = 8) -> list[list[dict]]:
    """Erinnerungen, die (fast) dasselbe Thema haben: Kandidaten für doppelt oder überholt."""
    sets = {m["id"]: set(tokens(m["text"])) for m in mems}
    by_id = {m["id"]: m for m in mems}
    index: dict[str, list[int]] = {}
    for i, s in sets.items():
        for w in s:
            index.setdefault(w, []).append(i)
    used: set[int] = set()
    out = []
    for m in mems:
        a = sets[m["id"]]
        if m["id"] in used or len(a) < 2:
            continue
        hits: dict[int, int] = {}
        for w in a:
            for j in index[w]:
                if j != m["id"] and j not in used:
                    hits[j] = hits.get(j, 0) + 1
        near = sorted(((n / len(a | sets[j]), j) for j, n in hits.items()), reverse=True)
        group = [by_id[j] for sim, j in near if sim >= min_sim][: max_group - 1]
        if group:
            group = [m, *group]
            used |= {g["id"] for g in group}
            out.append(sorted(group, key=lambda g: g["id"]))
    return out


def checked_merge(group: list[dict], res) -> tuple[list[tuple[list[int], str]], list[int]]:
    """Vorschlag der KI prüfen, bevor er gilt: nur Einträge dieser Gruppe, nichts dazuerfunden, Neueres gewinnt."""
    ids = {m["id"]: m["text"] for m in group}
    merges, drop, taken = [], [], set()
    if not isinstance(res, dict):
        return merges, drop
    for it in res.get("merge") or []:
        if not isinstance(it, dict):
            continue
        mids = [i for i in dict.fromkeys(it.get("ids") or []) if i in ids and i not in taken]
        text = " ".join(str(it.get("text") or "").split())
        if len(mids) < 2 or not 8 <= len(text) <= 400:
            continue
        src = " ".join(ids[i] for i in mids)
        known, new = set(tokens(src)), set(tokens(text))
        if not new or len(new & known) / len(new) < 0.7 or not set(re.findall(r"\d+", text)) <= set(re.findall(r"\d+", src)):
            log.info("Aufräumen: Zusammenfassung verworfen (enthält Neues): %s", text)
            continue
        merges.append((mids, text))
        taken |= set(mids)
    for it in res.get("outdated") or []:
        if not isinstance(it, dict):
            continue
        old, new = it.get("id"), it.get("newer_id")
        if old in ids and new in ids and old not in taken and new not in drop and new > old:
            drop.append(old)
            taken.add(old)
    return merges, drop


# ------------------------------------------------------------- Eigene Zahlen
def insights(db, min_games: int = 3) -> list[str]:
    """Schwachstellen und Trends aus den Match-Daten – reine Rechnung, erst ab genug Spielen."""
    out: list[str] = []
    s = db.stats()
    played, wins = s["total"]["played"], s["total"]["wins"] or 0
    if played < min_games:
        return out
    base = wins / played
    combos = db._rows("SELECT mode, map, COUNT(*) AS n, SUM(won) AS w FROM matches WHERE ended IS NOT NULL AND map != '' "
                      "GROUP BY mode, lower(map) HAVING n >= ? ORDER BY 1.0*w/n, n DESC", (min_games,))
    if combos:
        lo, hi = combos[0], combos[-1]
        if lo["w"] / lo["n"] < min(0.5, base):
            out.append(f"Schwächste Kombination: {lo['mode']} auf {lo['map']} ({lo['w']} von {lo['n']} gewonnen)")
        if hi is not lo and hi["w"] / hi["n"] > max(0.5, base):
            out.append(f"Stärkste Kombination: {hi['mode']} auf {hi['map']} ({hi['w']} von {hi['n']} gewonnen)")
    last = [r["won"] for r in db._rows("SELECT won FROM matches WHERE ended IS NOT NULL ORDER BY id DESC LIMIT 5")]
    if played >= 10:
        now = sum(last) / len(last)
        if abs(now - base) >= 0.3:
            out.append(f"Form: letzte 5 Maps {sum(last)} Siege, insgesamt {wins} von {played} – "
                       + ("Aufwärtstrend" if now > base else "Abwärtstrend"))
    for won_first in (1, 0):
        rows = db._rows("SELECT m.won FROM matches m JOIN rounds r ON r.match_id = m.id AND r.round_no = 1 "
                        "WHERE m.ended IS NOT NULL AND r.won = ?", (won_first,))
        if len(rows) >= 5:
            w = sum(r["won"] or 0 for r in rows)
            if abs(w / len(rows) - base) >= 0.2:
                out.append(f"Erste Runde {'gewonnen' if won_first else 'verloren'}: danach {w} von {len(rows)} Maps gewonnen")
    names = [r["player"] for r in db._rows("SELECT player FROM ratings GROUP BY lower(player) HAVING COUNT(*) >= 8")]
    for name in names:
        r = [x["rating"] for x in db._rows("SELECT rating FROM ratings WHERE lower(player)=lower(?) ORDER BY id DESC LIMIT 20", (name,))]
        new, old = sum(r[:4]) / 4, sum(r[4:]) / len(r[4:])
        if abs(new - old) >= 0.8:
            out.append(f"{name}: Rating {'steigt' if new > old else 'fällt'} (zuletzt {new:.1f}, davor {old:.1f})")
    return out


class SelfLearner:
    def __init__(self, cfg, coach, path: Path = LEARN_DB) -> None:
        self.cfg, self.coach = cfg, coach
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()
        self.busy = ""  # was gerade läuft (für die Anzeige)
        self._lock = asyncio.Lock()

    def c(self, key: str, default):
        return self.cfg.get_path(f"selflearn.{key}", default)

    # ------------------------------------------------------------- Speicher
    def _exec(self, sql: str, args: tuple = ()):
        cur = self.conn.execute(sql, args)
        self.conn.commit()
        return cur

    def _rows(self, sql: str, args: tuple = ()) -> list[dict]:
        return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def get(self, key: str, default=None):
        row = self.conn.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def put(self, key: str, value) -> None:
        self._exec("INSERT OR REPLACE INTO state (key, value) VALUES (?,?)", (key, json.dumps(value)))

    def journal(self, kind: str, text: str) -> None:
        self._exec("INSERT INTO journal (ts, kind, text) VALUES (?,?,?)", (time.time(), kind, text[:500]))

    def entries(self, limit: int = 60) -> list[dict]:
        return self._rows("SELECT * FROM journal ORDER BY id DESC LIMIT ?", (limit,))

    # ------------------------------------------------------------ Korrekturen
    async def learn_correction(self, said: str, reply: str, lang: str) -> str:
        """Der Spieler sagt, dass etwas falsch war -> die richtige Aussage dauerhaft merken."""
        res = await self.coach.llm.ask(P.CORRECTION.format(name=self.coach.name),
                                       f"YOUR LAST ANSWER: {reply or '-'}\n\nPLAYER SAYS: {said}\n\nWRITE IN: {lang}",
                                       schema=P.CORRECTION_SCHEMA, max_tokens=250)
        if not isinstance(res, dict) or not res.get("is_correction"):
            return ""
        fact = " ".join(str(res.get("fact") or "").split())
        if not 8 <= len(fact) <= 300:
            return ""
        self.coach.db.add_memory(fact, CORRECTION_SRC)
        self.journal("korrektur", fact)
        log.info("Aus Korrektur gelernt: %s", fact)
        return fact

    # ----------------------------------------------------------- Wissenslücken
    def note_question(self, text: str) -> None:
        text = " ".join((text or "").split())[:300]
        if len(text.split()) >= 3:
            self._exec("INSERT INTO questions (ts, text) VALUES (?,?)", (time.time(), text))
            self._exec("DELETE FROM questions WHERE id <= (SELECT MAX(id) FROM questions) - 300")

    def gaps(self, open_only: bool = False) -> list[dict]:
        return self._rows("SELECT * FROM gaps " + ("WHERE status='offen' " if open_only else "") + "ORDER BY id DESC LIMIT 30")

    def take_gap_queries(self, n: int = 2) -> list[str]:
        """Für die Fortbildung: Suchanfragen zu offenen Lücken (jede nur einmal)."""
        rows = self._rows("SELECT * FROM gaps WHERE status='offen' ORDER BY id LIMIT ?", (n,))
        for r in rows:
            self._exec("UPDATE gaps SET status='wird gelernt' WHERE id=?", (r["id"],))
            self.journal("lücke", f"Sucht jetzt Videos zu: {r['topic']}")
        return [r["query"] for r in rows]

    async def find_gaps(self) -> int:
        coach = self.coach
        qs = [r["text"] for r in self._rows("SELECT text FROM questions ORDER BY id DESC LIMIT 40")]
        facts = insights(coach.db)
        if not qs and not facts:
            return 0
        lib = coach.library
        content = "\n\n".join([
            f"WRITE topic AND why IN: {coach.lang}. WRITE query IN: English",
            f"GAME: {self.cfg.get_path('autolearn.game', 'Modern Warfare 4')}",
            f"LESSONS PER MODE: {json.dumps(lib.mode_counts() if lib else {})}",
            "RECENT QUESTIONS FROM THE PLAYERS:\n" + ("\n".join(f"- {q}" for q in qs) or "-"),
            "FACTS FROM THEIR OWN RESULTS:\n" + ("\n".join(f"- {f}" for f in facts) or "-"),
            "ALREADY LISTED (do not repeat): " + json.dumps([g["topic"] for g in self.gaps()], ensure_ascii=False),
        ])
        res = await coach.llm.ask(coach._sys(P.GAPS), content, schema=P.GAPS_SCHEMA, max_tokens=900)
        known = {g["topic"].lower() for g in self.gaps()}
        n = 0
        for g in (res or {}).get("gaps", []) if isinstance(res, dict) else []:
            topic, query = str(g.get("topic", "")).strip()[:120], str(g.get("query", "")).strip()[:120]
            if topic and query and topic.lower() not in known and n < 4:
                known.add(topic.lower())
                self._exec("INSERT INTO gaps (ts, topic, why, query) VALUES (?,?,?,?)",
                           (time.time(), topic, str(g.get("why", ""))[:300], query))
                self.journal("lücke", f"Wissenslücke erkannt: {topic}")
                n += 1
        return n

    # -------------------------------------------------------------- Aufräumen
    async def tidy_memory(self, max_groups: int = 6) -> dict:
        db = self.coach.db  # Team kann währenddessen wechseln
        mems = [m for m in db.memories(5000) if m["source"] not in ("manual", "sprechen", "wortschatz", CORRECTION_SRC)]
        groups = await asyncio.to_thread(similar_groups, mems)
        key = f"tidy_seen:{self.coach.team.slug}"
        seen = self.get(key, [])
        todo = [(g, "-".join(str(m["id"]) for m in g)) for g in groups]
        todo = [(g, k) for g, k in todo if k not in seen][:max_groups]
        merged = dropped = 0
        for group, k in todo:
            listing = "\n".join(f"{m['id']}: {m['text']}" for m in group)
            res = await self.coach.llm.ask(P.TIDY, f"NOTES (higher id = newer):\n{listing}", schema=P.TIDY_SCHEMA, max_tokens=900)
            if res is None:
                break  # KI nicht erreichbar – beim nächsten Mal nochmal
            merges, old = checked_merge(group, res)
            for ids, text in merges:
                merged += db.archive_memories(ids, f"zusammengefasst zu: {text}")
                db.add_memory(text, next(m["source"] for m in group if m["id"] == max(ids)))
            dropped += db.archive_memories(old, "überholt durch neuere Info")
            seen.append(k)
        self.put(key, seen[-500:])
        if merged or dropped:
            self.journal("aufgeräumt", f"Gedächtnis aufgeräumt: {merged} ähnliche zusammengefasst, {dropped} überholte ins Archiv")
        return {"merged": merged, "outdated": dropped, "checked": len(todo)}

    # ------------------------------------------------------------ Lernstand
    def counts(self) -> dict:
        db, lib = self.coach.db, self.coach.library
        one = lambda sql: db.conn.execute(sql).fetchone()[0] or 0  # noqa: E731
        tot = lib.totals() if lib else {}
        return {"lektionen": tot.get("lessons", 0), "videos": tot.get("done", 0), "taktiken": tot.get("ideas", 0),
                "erinnerungen": one("SELECT COUNT(*) FROM memories"),
                "korrekturen": one(f"SELECT COUNT(*) FROM memories WHERE source='{CORRECTION_SRC}'"),
                "matches": one("SELECT COUNT(*) FROM matches WHERE ended IS NOT NULL")}

    def snapshot(self) -> None:
        """Tagesstand fürs Wachstum (je Team, heutiger Tag wird laufend überschrieben)."""
        day = f"{time.strftime('%Y-%m-%d')}|{self.coach.team.slug}"
        self._exec("INSERT OR REPLACE INTO snapshots (day, data) VALUES (?,?)", (day, json.dumps(self.counts())))

    def growth(self, days: int = 30) -> list[dict]:
        slug = self.coach.team.slug
        rows = [r for r in self._rows("SELECT * FROM snapshots ORDER BY day") if r["day"].split("|", 1)[1] == slug]
        return [{"day": r["day"][:10], **json.loads(r["data"])} for r in rows[-days:]]

    def status(self) -> dict:
        return {"enabled": bool(self.c("enabled", True)), "busy": self.busy, "counts": self.counts(), "growth": self.growth(),
                "journal": self.entries(), "gaps": self.gaps(), "insights": insights(self.coach.db),
                "corrections": self.coach.db._rows("SELECT id, text, ts FROM memories WHERE source=? ORDER BY id DESC LIMIT 100",
                                                   (CORRECTION_SRC,)),
                "archive": self.coach.db.archived_memories(50)}

    # --------------------------------------------------------------- Ablauf
    def idle(self) -> bool:
        c = self.coach
        gm = getattr(c, "gaming_mode", None)
        return not (c.tracker.state.active or c.mode == "cast" or c.watch.get("on") or (gm is not None and gm.active)
                    or time.time() - float(getattr(c, "_last_talk", 0) or 0) < 120)

    async def run_once(self, force: bool = False) -> dict:
        """Ein Durchgang: fällige Lern-Aufgaben erledigen. force = Knopf „Jetzt lernen“."""
        out: dict = {}
        async with self._lock:
            steps = (("gaps", "sucht Wissenslücken", 6, self.find_gaps), ("tidy", "räumt das Gedächtnis auf", 12, self.tidy_memory))
            for key, text, hours, fn in steps:
                last = f"last_{key}:{self.coach.team.slug}"
                if not force and (time.time() - float(self.get(last, 0)) < hours * 3600 or not self.idle()):
                    continue
                self.busy = text
                try:
                    out[key] = await fn()
                    self.put(last, time.time())
                except Exception as e:
                    log.warning("Selbstlernen (%s): %s", text, e)
                    out[key] = None
                    if force:
                        raise
                finally:
                    self.busy = ""
            self.snapshot()
        return out

    async def run(self) -> None:
        await asyncio.sleep(float(self.c("start_after_s", 240)))
        while True:
            try:
                self.snapshot()
                if self.c("enabled", True) and self.idle() and (await self.coach.brain_status()).get("ok"):
                    await self.run_once()
            except Exception as e:
                log.warning("Selbstlernen: %s", e)
            await asyncio.sleep(600)
