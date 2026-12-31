"""Bausteine für eigene Funktionen (Plugins). Anleitung: EIGENE_FUNKTIONEN.md

    from coach.plugin_api import command, on, every, tool

    @command("würfel")                 # „Coach, würfel“ (Stimme) oder „würfel“ im Chat
    def wuerfel(ctx, text): ...

    @on("match_end")                   # wenn etwas passiert
    @every(minutes=30)                 # regelmäßig, solange Yvara AI läuft
    @tool("name", "Wofür", {...})      # die KI darf es im Chat selbst benutzen
"""
from __future__ import annotations

EVENTS = {
    "match_start": "mode, map, opponent",
    "match_end": "match_id, mode, map, opponent, ours, enemy, won",
    "round_end": "round, won",
    "heard": "text, lang, source – jeder erkannte Satz",
    "answer": "question, reply, lang – nach jeder Antwort",
}


def _mark(kind: str, **info):
    def deco(fn):
        fn.__dict__.setdefault("_yvara", []).append({"kind": kind, **info})
        return fn
    return deco


def command(*words: str):
    """Befehl: Funktion(ctx, text). text = alles, was nach dem Befehlswort kam. Rückgabe-Text wird gesagt/geschrieben."""
    return _mark("command", words=[w.lower().strip() for w in words if w.strip()])


def on(event: str):
    """Ereignis: Funktion(ctx, data). data ist ein dict, die Felder stehen in EVENTS."""
    if event not in EVENTS:
        raise ValueError(f"Unbekanntes Ereignis „{event}“. Es gibt: {', '.join(EVENTS)}")
    return _mark("event", event=event)


def every(minutes: float):
    """Regelmäßig: Funktion(ctx). Kleinster Abstand: 1 Minute."""
    return _mark("timer", seconds=max(60.0, float(minutes) * 60))


def tool(name: str, description: str, params: dict | None = None):
    """Werkzeug für die KI im Chat: Funktion(ctx, **params). params = {"name": "Beschreibung"} (alles Text)."""
    return _mark("tool", name=name, description=description, params=dict(params or {}))
