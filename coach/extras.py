"""Team-Werkzeuge: Map-Veto, Scoreboard lesen, Ziele pro Spieler, Termine mit Erinnerung."""
from __future__ import annotations

import asyncio
import datetime as dt
import difflib
import logging
import re
import time

from .brain import prompts as P
from .brain.llm import image_block

log = logging.getLogger(__name__)


# ---------------------------------------------------------------- Map-Veto
def veto(db, opponent: str = "", min_games: int = 2) -> dict:
    """Welche Maps picken, welche bannen? Nur aus euren Ergebnissen gerechnet. Spiele gegen diesen Gegner zählen doppelt."""
    rows = db._rows("SELECT mode, map, opponent, won FROM matches WHERE ended IS NOT NULL AND map != ''")
    agg: dict[tuple[str, str], dict] = {}
    for r in rows:
        a = agg.setdefault((r["mode"], r["map"].strip().lower()), {"mode": r["mode"], "map": r["map"].strip(), "n": 0, "wins": 0,
                                                                    "vs": 0, "vs_wins": 0})
        a["n"] += 1
        a["wins"] += r["won"] or 0
        if opponent and (r["opponent"] or "").strip().lower() == opponent.strip().lower():
            a["vs"] += 1
            a["vs_wins"] += r["won"] or 0
    ranked = []
    for a in agg.values():
        if a["n"] < min_games:
            continue
        # +1/+2: wenige Spiele sollen nicht wie 100 % oder 0 % aussehen
        a["score"] = round((a["wins"] + a["vs_wins"] + 1) / (a["n"] + a["vs"] + 2), 2)
        ranked.append(a)
    ranked.sort(key=lambda a: (-a["score"], -a["n"]))
    return {"opponent": opponent, "games": len(rows), "picks": [a for a in ranked if a["score"] > 0.5][:4],
            "bans": [a for a in reversed(ranked) if a["score"] < 0.5][:4], "all": ranked}


def veto_text(v: dict, lang: str = "de", modes: dict | None = None) -> str:
    nm = lambda a: f"{(modes or {}).get(a['mode'], {}).get('name', a['mode'])} {a['map']} ({a['wins']}/{a['n']})"  # noqa: E731
    if not v["picks"] and not v["bans"]:
        return ("Dafür habe ich noch zu wenig Ergebnisse. Ich brauche mindestens zwei Matches pro Map und Modus." if lang == "de"
                else "I don't have enough results yet. I need at least two matches per map and mode.")
    p, b = ", ".join(map(nm, v["picks"])), ", ".join(map(nm, v["bans"]))
    if lang == "de":
        return " ".join(x for x in (f"Picken: {p}." if p else "", f"Bannen: {b}." if b else "") if x)
    return " ".join(x for x in (f"Pick: {p}." if p else "", f"Ban: {b}." if b else "") if x)


# -------------------------------------------------------------- Scoreboard
def clean_rows(res, roster: list[str]) -> list[dict]:
    """Gelesene Zeilen prüfen und Namen euren Spielern zuordnen (die Texterkennung verliest sich gern um einen Buchstaben)."""
    out, seen = [], set()
    low = {n.lower(): n for n in roster if n}
    for r in (res or {}).get("players") or []:
        try:
            name, k, d = str(r["name"]).strip()[:40], int(r["kills"]), int(r["deaths"])
            obj = max(0, min(999, int(r.get("objective") or 0)))
        except (KeyError, TypeError, ValueError):
            continue
        if not name or not (0 <= k <= 200 and 0 <= d <= 200):
            continue
        tag = re.sub(r"^\[[^\]]*\]\s*", "", name).lower()
        hit = difflib.get_close_matches(tag, list(low), n=1, cutoff=0.75)
        player = low[hit[0]] if hit else name
        if player.lower() in seen:
            continue
        seen.add(player.lower())
        out.append({"player": player, "kills": k, "deaths": d, "objective": obj, "ours": True if hit else bool(r.get("ours"))})
    if any(r["player"].lower() in low for r in out):  # eigene Leute erkannt: auf deren Seite stehen höchstens so viele wie im Team
        ours = [r for r in out if r["ours"]]
        if len(ours) > max(4, len(low)):
            for r in ours:
                r["ours"] = r["player"].lower() in low
    return out[:12]


async def read_scoreboard(coach, frame=None, match_id: int | None = None) -> list[dict]:
    """Scoreboard vom Bild lesen und K/D speichern. Leere Liste = kein Scoreboard zu sehen."""
    from .vision.capture import to_jpeg_b64

    frame = frame if frame is not None else (coach._watch_frame() if coach.watch.get("on") else coach.last_frame)
    if frame is None:
        raise RuntimeError("Ich sehe gerade kein Bild. Schalte „Zuschauen“ ein oder starte ein Match.")
    names = [p.get("ingame", "") for p in coach.roster()]
    res = await coach.llm.ask(P.SCOREBOARD, [image_block(to_jpeg_b64(frame, 1600)),
                                            {"type": "text", "text": f"ROSTER (our players): {', '.join(names) or '-'}"}],
                              schema=P.SCOREBOARD_SCHEMA, max_tokens=1200)
    if res is None:
        raise RuntimeError("Die KI hat nicht geantwortet.")
    rows = clean_rows(res, names) if res.get("is_scoreboard") else []
    if rows:
        coach.db.add_player_stats(match_id if match_id is not None else coach.match_id, rows)
        log.info("Scoreboard gelesen: %d Spieler", len(rows))
    return rows


def scoreboard_text(rows: list[dict], lang: str = "de") -> str:
    if not rows:
        return "Ich sehe gerade kein Scoreboard." if lang == "de" else "I can't see a scoreboard right now."
    mine = sorted((r for r in rows if r["ours"]), key=lambda r: -(r["kills"] - r["deaths"])) or rows
    line = ", ".join(f"{r['player']} {r['kills']} zu {r['deaths']}" if lang == "de" else f"{r['player']} {r['kills']} and {r['deaths']}"
                     for r in mine[:4])
    return ("Scoreboard gespeichert: " if lang == "de" else "Scoreboard saved: ") + line + "."


async def scoreboard_after_match(coach, match_id: int) -> None:
    """Nach Match-Ende zeigt das Spiel kurz das Scoreboard: ein paar Bilder merken und in Ruhe auslesen."""
    gm = getattr(coach, "gaming_mode", None)
    if not coach.cfg.get_path("stats.auto_scoreboard", True) or coach.last_frame is None \
            or not coach.cfg.get_path("llm.local_vision", True) \
            or (gm is not None and gm.active and not coach.cfg.get_path("performance.game_vision", False)):
        return
    db, frames = coach.db, []
    for wait in (3, 5, 6):
        await asyncio.sleep(wait)
        if coach.last_frame is not None:
            frames.append(coach.last_frame.copy())
    for f in frames:
        if coach.db is not db or db._rows("SELECT 1 FROM player_stats WHERE match_id=?", (match_id,)):
            return  # Team gewechselt oder schon von Hand gelesen
        try:
            if await read_scoreboard(coach, f, match_id):
                return
        except Exception as e:
            log.info("Scoreboard nach dem Match nicht gelesen: %s", e)
            return


# ----------------------------------------------------------------- Termine
DAYS = {"montag": 0, "dienstag": 1, "mittwoch": 2, "donnerstag": 3, "freitag": 4, "samstag": 5, "sonnabend": 5, "sonntag": 6,
        "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5, "sunday": 6}
TIME_RE = re.compile(r"\b(?:um |at )?([01]?\d|2[0-3])(?::([0-5]\d)(?: uhr)?| uhr(?: ([0-5]\d))?)\b", re.I)
DATE_RE = re.compile(r"\b(?:am )?(\d{1,2})\.\s?(\d{1,2})\.(?:\s?(20\d\d))?")


def parse_when(text: str, now: dt.datetime | None = None) -> tuple[dt.datetime, str] | None:
    """„Scrim gegen Atlas morgen um 20 Uhr“ -> (Zeitpunkt, restlicher Text). None = keine Uhrzeit gefunden."""
    now = now or dt.datetime.now()
    m = TIME_RE.search(text)
    if not m:
        return None
    rest = text[: m.start()] + " " + text[m.end():]
    day, low = now.date(), rest.lower()
    explicit = True
    try:
        if d := DATE_RE.search(rest):
            day = dt.date(int(d[3] or now.year), int(d[2]), int(d[1]))
            if not d[3] and day < now.date():
                day = day.replace(year=now.year + 1)
            rest = rest[: d.start()] + " " + rest[d.end():]
        elif w := re.search(r"\b(übermorgen|uebermorgen|morgen|tomorrow|heute|today|tonight)\b", low):
            day += dt.timedelta(days={"übermorgen": 2, "uebermorgen": 2, "morgen": 1, "tomorrow": 1}.get(w[1], 0))
            rest = rest[: w.start()] + " " + rest[w.end():]
        elif w := re.search(r"\b(?:am |on |nächsten |next )?(" + "|".join(DAYS) + r")\b", low):
            day += dt.timedelta(days=(DAYS[w[1]] - now.weekday()) % 7)
            rest = rest[: w.start()] + " " + rest[w.end():]
            if dt.datetime.combine(day, dt.time(int(m[1]), int(m[2] or m[3] or 0))) <= now:
                day += dt.timedelta(days=7)
        else:
            explicit = False
        when = dt.datetime.combine(day, dt.time(int(m[1]), int(m[2] or m[3] or 0)))
    except ValueError:  # 31.02. usw.
        return None
    if not explicit and when <= now:
        when += dt.timedelta(days=1)
    return when, " ".join(re.sub(r"\s+([,.])", r"\1", rest).split()).strip(" ,.-:")


def when_text(ts: float, lang: str = "de") -> str:
    d = dt.datetime.fromtimestamp(ts)
    names = ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag")
    return f"{names[d.weekday()]}, {d:%d.%m.} um {d:%H:%M} Uhr" if lang == "de" else f"{d:%A %d %B} at {d:%H:%M}"


ADD_DATE_RE = re.compile(r"^(?:bitte )?(?:neuer termin|termin|trag(?:e)?(?: (?:den|das|einen|ein|mal|bitte))*|new event|schedule|"
                         r"erinner(?:e)?(?: (?:uns|mich))?(?: an)?|remind us)\b[ :,]*", re.I)
NEXT_DATE_RE = re.compile(r"\b(nächste[rn]?|naechste[rn]?|welche|wann|next|when)\b.*\b(termine?|scrims?|match(?:es)?|spiele?|training)\b", re.I)
GOAL_RE = re.compile(r"^(?:neues |setz(?:e)? (?:ein |das )?)?ziel (?:für|fuer) (?P<p>[\w\-]+)[ :,]+(?P<g>.{4,})$|"
                     r"^(?:new |set (?:a )?)?goal for (?P<p2>[\w\-]+)[ :,]+(?P<g2>.{4,})$", re.I)
VETO_RE = re.compile(r"\b(map ?)?veto\b|\bwelche maps? (?:sollen wir |sollten wir |soll ich )?(?:bannen|picken|nehmen)\b|\bwhich maps? .*(?:ban|pick)\b", re.I)
SCORE_RE = re.compile(r"\b(lies|lese|speicher\w*|merk\w*|read|save)\b.*\b(scoreboard|punktetafel|anzeigetafel)\b", re.I)


async def handle(coach, text: str, lang: str, write: bool = True) -> str | None:
    """Team-Werkzeuge per Sprache und Chat. None = war kein solcher Befehl. write=False: nichts speichern (Discord-Gäste)."""
    raw = " ".join(text.split()).strip(" .!")
    de = lang == "de"
    if VETO_RE.search(raw):
        m = re.search(r"\b(?:gegen|against|vs\.?)\s+(.{2,40})$", raw, re.I)
        return veto_text(veto(coach.db, m[1].strip(" ?") if m else coach.tracker.state.opponent), lang, coach.kb.modes)
    if write and SCORE_RE.search(raw):
        try:
            return scoreboard_text(await read_scoreboard(coach), lang)
        except RuntimeError as e:
            return str(e) if de else "I can't read the scoreboard right now."
    if write and (m := GOAL_RE.match(raw)):
        name = m["p"] or m["p2"]
        names = [p.get("ingame", "") for p in coach.roster()]
        hit = difflib.get_close_matches(name.lower(), [n.lower() for n in names], n=1, cutoff=0.6)
        player = next((n for n in names if hit and n.lower() == hit[0]), name)
        coach.db.add_goal(player, (m["g"] or m["g2"])[:300])
        return f"Ziel für {player} gespeichert. Ich achte drauf." if de else f"Goal for {player} saved. I'll keep an eye on it."
    if write and (m := ADD_DATE_RE.match(raw)):
        if got := parse_when(raw[m.end():]):
            when, title = got
            title = re.sub(r"\s*\b(ein|eintragen)$", "", title).strip(" ,") or ("Termin" if de else "Event")
            opp = re.search(r"\b(?:gegen|against|vs\.?)\s+(.{2,40})$", title, re.I)
            coach.db.add_event_date(when.timestamp(), title[:120], opp[1] if opp else "")
            return (f"Eingetragen: {title}, {when_text(when.timestamp())}." if de
                    else f"Saved: {title}, {when_text(when.timestamp(), 'en')}.")
        return None
    if NEXT_DATE_RE.search(raw) and len(raw.split()) <= 9:
        rows = coach.db.upcoming()
        if rows:
            return ("Als Nächstes: " if de else "Coming up: ") + "; ".join(f"{r['title']}, {when_text(r['at'], lang)}" for r in rows[:3]) + "."
    return None


async def remind_loop(coach) -> None:
    """Vor Terminen erinnern – für jedes Team, nicht nur das aktive."""
    while True:
        try:
            lead = 60 * float(coach.cfg.get_path("schedule.remind_min", 30))
            now = time.time()
            for info in coach.teams.list():
                team = coach.teams.get(info["slug"])
                for r in team.db.upcoming(now) if team else []:
                    if r["reminded"] or r["at"] - now > lead or r["at"] < now - 600:
                        continue
                    team.db.mark_reminded(r["id"])
                    mins = max(0, round((r["at"] - now) / 60))
                    text = f"Erinnerung für {team.name}: {r['title']} " + (f"in {mins} Minuten." if mins else "geht jetzt los.")
                    log.info(text)
                    if not coach.tracker.state.active and coach.mode != "cast":
                        coach.say(text, priority=2, max_age=60, lang="de")
                    await coach.notify("⏰ " + text)
        except Exception as e:
            log.warning("Termin-Erinnerung: %s", e)
        await asyncio.sleep(30)
