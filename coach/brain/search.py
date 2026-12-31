"""Wissenssuche: findet zur Frage die passendsten Erinnerungen und Lektionen.

Gewichtet seltene Wörter höher als häufige (BM25) und erkennt deutsche Wortformen und Zusammensetzungen am
Wortanfang (rotieren/Rotation, Spawns/Spawn). Dadurch bleibt das Gelernte auffindbar, auch wenn es Tausende
Einträge werden – die reine „neueste zuerst“-Liste würde Älteres irgendwann nie mehr benutzen.
"""
from __future__ import annotations

import math
import re
from collections import Counter

STOP = set("""der die das den dem des ein eine einer einen einem und oder aber ist sind war wir ihr ich du er sie es wie was wo
wer wann warum mit auf für von zu im in am an bei nicht auch noch nur schon mal so dass wenn dann als hat haben kann
soll sollen the a an and or is are was we you he she it how what where who when why with on for of to at not also only so
that if then as has have can should do does our your my mein dein unser euer über unter nach vor aus um the this""".split())
_FOLD = str.maketrans({"ä": "a", "ö": "o", "ü": "u", "ß": "s"})


def tokens(text: str) -> list[str]:
    """Wörter -> grobe Wortstämme (erste 6 Buchstaben, Umlaute vereinfacht), ohne Füllwörter."""
    out = []
    for w in re.findall(r"\w+", (text or "").lower()):
        if w in STOP or (len(w) < 2 and not w.isdigit()):
            continue
        out.append(w.translate(_FOLD)[:6])
    return out


def scores(query: str, docs: list[str], k1: float = 1.4, b: float = 0.6) -> list[float]:
    """BM25-Wert je Dokument (0 = kein gemeinsames Wort)."""
    q = set(tokens(query))
    if not q or not docs:
        return [0.0] * len(docs)
    bags = [Counter(tokens(d)) for d in docs]
    lens = [sum(c.values()) for c in bags]
    avg = (sum(lens) / len(lens)) or 1.0
    idf = {}
    for w in q:
        df = sum(1 for c in bags if w in c)
        idf[w] = math.log(1 + (len(docs) - df + 0.5) / (df + 0.5))
    return [sum(idf[w] * c[w] * (k1 + 1) / (c[w] + k1 * (1 - b + b * n / avg)) for w in q if w in c)
            for c, n in zip(bags, lens)]
