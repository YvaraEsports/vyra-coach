"""Gelerntes Wissen zweier Geräte zusammenführen (für den Wissens-Abgleich, siehe knowledge_sync.py).

export_bundle() packt die Taktik-Bibliothek in ein JSON-taugliches dict, merge_bundle() fügt so ein Paket ein:
- Fehlendes kommt dazu, Vorhandenes bleibt. Mehrfaches Abgleichen erzeugt nichts doppelt.
- Bewusst Gelöschtes (✕ in der App) bleibt gelöscht und verschwindet auch auf dem anderen Gerät.
- Callouts: Aliase werden vereint; bei Widersprüchen gewinnt der manuelle, sonst der neuere Eintrag.
- Playbooks: das aus mehr Lektionen (bei Gleichstand das neuere) gewinnt.
"""
from __future__ import annotations

import json
import math

from .library import Library, callout_key, lesson_key

TEXT_MAX = 8000
SOURCE_COLS = {"ts": float, "kind": str, "ref": str, "title": str, "status": str, "progress": float, "lessons": int,
               "note": str, "duration": float, "watched_s": float, "ended": float}
LESSON_COLS = {"ts": float, "t_video": float, "mode": str, "map": str, "team": str, "situation": str, "action": str,
               "why": str, "lesson": str, "tags": str, "confidence": float}
NOTE_COLS = {"ts": float, "t_video": float, "player": str, "team": str, "role": str, "ours": int, "good": int,
             "mode": str, "map": str, "observation": str, "tip": str, "confidence": float}
IDEA_COLS = {"ts": float, "team": str, "mode": str, "map": str, "name": str, "data": str}
CALLOUT_COLS = {"ts": float, "map": str, "name": str, "zone": str, "aliases": str, "note": str, "source": str, "hits": int}
PLAYBOOK_COLS = {"mode": str, "ts": float, "data": str, "lessons_used": int}
TABLES = {"sources": SOURCE_COLS, "lessons": LESSON_COLS, "player_notes": NOTE_COLS, "ideas": IDEA_COLS,
          "callouts": CALLOUT_COLS, "playbooks": PLAYBOOK_COLS}


# ------------------------------------------------------------------ export
def export_bundle(lib: Library, active_source: int | None = None) -> dict:
    """Alles Gelernte als dict. Das Video, das gerade geschaut wird, kommt erst beim nächsten Abgleich mit."""
    out: dict = {}
    skip = -1 if active_source is None else active_source
    for table, cols in TABLES.items():
        where = {"sources": " WHERE id != ?", "lessons": " WHERE COALESCE(source_id, 0) != ?",
                 "player_notes": " WHERE COALESCE(source_id, 0) != ?"}.get(table, "")
        extra = ", source_id" if table in ("lessons", "player_notes") else ", id" if table == "sources" else ""
        out[table] = lib._rows(f"SELECT {', '.join(cols)}{extra} FROM {table}{where} ORDER BY ts", (skip,) if where else ())
    for s in out["sources"]:
        if s["status"] == "running":  # Rest eines Absturzes: läuft nirgends mehr
            s["status"] = "abgebrochen"
    out["deleted"] = lib._rows("SELECT kind, key, ts FROM deleted")
    return out


# ------------------------------------------------------------------ import
def _clean(row, cols: dict) -> dict | None:
    """Eine Zeile vom anderen Gerät auf erwartete Spalten und Typen bringen. None = unbrauchbar."""
    if not isinstance(row, dict):
        return None
    out = {}
    for col, typ in cols.items():
        v = row.get(col)
        if typ is str:
            v = "" if v is None else str(v)
            if len(v) > TEXT_MAX and col != "data":
                v = v[:TEXT_MAX]
        elif v is not None or col in ("ts", "progress", "lessons", "hits", "confidence", "lessons_used"):
            try:
                v = float(v or 0)
                v = typ(v) if math.isfinite(v) else typ(0)
            except (TypeError, ValueError):
                v = typ(0)
        out[col] = v
    return out


def _json(text: str, typ):
    try:
        v = json.loads(text or "")
    except ValueError:
        return None
    return v if isinstance(v, typ) else None


def _rows(bundle: dict, table: str):
    raw = bundle.get(table)
    for row in raw if isinstance(raw, list) else []:
        c = _clean(row, TABLES[table])
        if c is not None:
            yield row, c


def _insert(conn, table: str, row: dict) -> int:
    cur = conn.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
    return cur.lastrowid


def merge_bundle(lib: Library, bundle: dict) -> dict:
    """Paket einfügen – ganz oder gar nicht. Gibt zurück, was neu dazugekommen ist."""
    if not isinstance(bundle, dict):
        raise ValueError("Unlesbares Wissens-Paket")
    conn = lib.conn
    try:
        stats = _merge(conn, bundle)
        conn.commit()
        return stats
    except Exception:
        conn.rollback()
        raise


def _merge(conn, bundle: dict) -> dict:
    stats = {"sources": 0, "lessons": 0, "player_notes": 0, "ideas": 0, "callouts": 0, "playbooks": 0, "deleted": 0}

    # 1. Löschungen übernehmen
    for d in bundle.get("deleted") if isinstance(bundle.get("deleted"), list) else []:
        d = _clean(d, {"kind": str, "key": str, "ts": float})
        if d and d["kind"] in ("lesson", "callout"):
            conn.execute("INSERT INTO deleted (kind, key, ts) VALUES (?,?,?) "
                         "ON CONFLICT(kind, key) DO UPDATE SET ts=MAX(ts, excluded.ts)", (d["kind"], d["key"], d["ts"]))
    gone = {(r["kind"], r["key"]): r["ts"] for r in conn.execute("SELECT kind, key, ts FROM deleted")}
    for r in conn.execute("SELECT id, ts, lesson FROM lessons").fetchall():
        if ("lesson", lesson_key(r["ts"], r["lesson"])) in gone:
            conn.execute("DELETE FROM lessons WHERE id=?", (r["id"],))
            stats["deleted"] += 1
    for r in conn.execute("SELECT id, ts, map, name FROM callouts").fetchall():
        if gone.get(("callout", callout_key(r["map"], r["name"])), -1) >= (r["ts"] or 0):
            conn.execute("DELETE FROM callouts WHERE id=?", (r["id"],))
            stats["deleted"] += 1

    # 2. Quellen (IDs sind pro Gerät verschieden -> umrechnen)
    have = {(r["ts"], r["ref"]): r["id"] for r in conn.execute("SELECT id, ts, ref FROM sources")}
    ids: dict = {}
    for raw, s in _rows(bundle, "sources"):
        key = (s["ts"], s["ref"])
        if key not in have:
            have[key] = _insert(conn, "sources", s)
            stats["sources"] += 1
        if isinstance(raw.get("id"), int):
            ids[raw["id"]] = have[key]
        if s["status"] == "done":  # hat das andere Gerät schon geschaut -> hier nicht nochmal
            conn.execute("UPDATE queue SET status='done' WHERE url=? AND status IN ('queued', 'error')", (s["ref"],))

    # 3. Lektionen, Spieler-Beobachtungen, eigene Taktiken
    seen = {lesson_key(r["ts"], r["lesson"]) for r in conn.execute("SELECT ts, lesson FROM lessons")}
    for raw, les in _rows(bundle, "lessons"):
        key = lesson_key(les["ts"], les["lesson"])
        if not les["lesson"] or key in seen or ("lesson", key) in gone:
            continue
        if _json(les["tags"], list) is None:
            les["tags"] = "[]"
        seen.add(key)
        _insert(conn, "lessons", {**les, "source_id": ids.get(raw.get("source_id"))})
        stats["lessons"] += 1

    seen = {tuple(r) for r in conn.execute("SELECT ts, player, observation, tip FROM player_notes")}
    for raw, n in _rows(bundle, "player_notes"):
        key = (n["ts"], n["player"], n["observation"], n["tip"])
        if n["player"] and key not in seen:
            seen.add(key)
            _insert(conn, "player_notes", {**n, "source_id": ids.get(raw.get("source_id"))})
            stats["player_notes"] += 1

    seen = {tuple(r) for r in conn.execute("SELECT ts, team, name FROM ideas")}
    for _, i in _rows(bundle, "ideas"):
        key = (i["ts"], i["team"], i["name"])
        if key not in seen and _json(i["data"], dict) is not None:
            seen.add(key)
            _insert(conn, "ideas", i)
            stats["ideas"] += 1

    # 4. Callouts
    for _, c in _rows(bundle, "callouts"):
        c["map"], c["name"] = Library._map_key(c["map"]), c["name"].strip()
        if not c["name"] or gone.get(("callout", callout_key(c["map"], c["name"])), -1) >= c["ts"]:
            continue
        aliases = [str(a) for a in _json(c["aliases"], list) or []]
        mine = conn.execute("SELECT * FROM callouts WHERE map=? AND lower(name)=lower(?)", (c["map"], c["name"])).fetchone()
        if not mine:
            _insert(conn, "callouts", {**c, "aliases": json.dumps(aliases[:10], ensure_ascii=False)})
            stats["callouts"] += 1
            continue
        a, b = dict(mine), {**c, "aliases": json.dumps(aliases, ensure_ascii=False)}
        win, lose = (b, a) if _rank(b) > _rank(a) else (a, b)
        names, low = [], set()
        for x in (_json(win["aliases"], list) or []) + (_json(lose["aliases"], list) or []):
            if str(x).lower() not in low:
                low.add(str(x).lower())
                names.append(str(x))
        conn.execute("UPDATE callouts SET ts=?, zone=?, aliases=?, note=?, source=?, hits=? WHERE id=?",
                     (max(a["ts"] or 0, b["ts"]), win["zone"] or lose["zone"], json.dumps(names[:10], ensure_ascii=False),
                      win["note"] or lose["note"], win["source"], max(a["hits"] or 1, b["hits"]), a["id"]))

    # 5. Playbooks
    for _, p in _rows(bundle, "playbooks"):
        if not p["mode"] or _json(p["data"], dict) is None:
            continue
        mine = conn.execute("SELECT ts, lessons_used FROM playbooks WHERE mode=?", (p["mode"],)).fetchone()
        if mine and (mine["lessons_used"] or 0, mine["ts"] or 0) >= (p["lessons_used"], p["ts"]):
            continue
        conn.execute("INSERT OR REPLACE INTO playbooks (mode, ts, data, lessons_used) VALUES (?,?,?,?)",
                     (p["mode"], p["ts"], p["data"], p["lessons_used"]))
        stats["playbooks"] += 1
    return stats


def _rank(c: dict) -> tuple:
    return c["source"] == "manual", c["ts"] or 0
