"""Internet-Recherche für Aufträge. Läuft nur, wenn du sie für genau diesen Auftrag erlaubst.

Die Netzwerk-Sperre bleibt an. Freigegeben wird nur der eine Server, solange die eine Anfrage läuft.
"""
from __future__ import annotations

import asyncio
import html
import ipaddress
import logging
import re
import socket
import tempfile
import urllib.parse
from pathlib import Path

import aiohttp

from .. import safety
from . import SkillError

log = logging.getLogger(__name__)
YT_RE = re.compile(r"https?://(?:www\.|m\.)?(?:youtube\.com/(?:watch\?\S*v=|shorts/|live/)|youtu\.be/)([\w-]{11})")


async def search(query: str) -> list[dict]:
    from ..brain.local_llm import parse_ddg

    with safety.temporary("duckduckgo.com"):
        try:
            async with aiohttp.ClientSession(headers={"User-Agent": "Mozilla/5.0"}) as s:
                async with s.post("https://html.duckduckgo.com/html/", data={"q": query[:300]},
                                  timeout=aiohttp.ClientTimeout(total=20)) as r:
                    page = await r.text()
        except (aiohttp.ClientError, TimeoutError, OSError) as e:
            raise SkillError("Die Suche ist gerade nicht erreichbar.") from e
    res = [r for r in parse_ddg(page) if r["url"].startswith(("http://", "https://"))]
    if not res:
        raise SkillError("Die Suche hat nichts gefunden (oder die Suchmaschine blockt gerade).")
    return res


async def _public(host: str) -> None:
    """Nur echte Internet-Adressen, nie Geräte im Heimnetz."""
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError as e:
        raise SkillError(f"{host} ist nicht erreichbar.") from e
    if not infos or any(not ipaddress.ip_address(i[4][0].split("%")[0]).is_global for i in infos):
        raise SkillError("Diese Adresse liegt nicht im Internet.")


def to_text(page: str) -> str:
    page = re.sub(r"(?is)<(script|style|noscript|svg|nav|footer|header|form)\b.*?</\1>", " ", page)
    page = re.sub(r"(?i)<(br|/p|/div|/li|/h\d|/tr)[^>]*>", "\n", page)
    text = html.unescape(re.sub(r"(?s)<[^>]+>", " ", page))
    return re.sub(r"\n\s*\n+", "\n", re.sub(r"[ \t\r\f\v]+", " ", text)).strip()


async def read_page(url: str, limit: int = 7000) -> str:
    for _ in range(4):
        u = urllib.parse.urlsplit(url)
        host = (u.hostname or "").lower()
        try:
            port = u.port
        except ValueError:
            port = -1
        if u.scheme not in ("http", "https") or not host or port not in (None, 80, 443) or u.username:
            raise SkillError("Diese Adresse öffne ich nicht.")
        with safety.temporary(host):
            await _public(host)
            try:
                async with aiohttp.ClientSession(headers={"User-Agent": "Mozilla/5.0"}) as s:
                    async with s.get(url, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=20)) as r:
                        if r.status in (301, 302, 303, 307, 308) and r.headers.get("Location"):
                            url = urllib.parse.urljoin(url, r.headers["Location"])
                            continue
                        if r.status >= 400:
                            raise SkillError(f"{host} antwortet mit Fehler {r.status}.")
                        if not (r.content_type.startswith("text/") or "html" in r.content_type):
                            raise SkillError("Das ist keine lesbare Webseite.")
                        raw = b""
                        async for part in r.content.iter_chunked(65536):
                            raw += part
                            if len(raw) > 2_000_000:
                                break
                        text = raw.decode(r.charset or "utf-8", "replace")
            except (aiohttp.ClientError, TimeoutError, OSError, LookupError) as e:
                raise SkillError(f"{host} ist nicht erreichbar.") from e
        text = to_text(text)
        if len(text) < 80:
            raise SkillError("Auf der Seite steht kein lesbarer Text.")
        return text[:limit]
    raise SkillError("Die Seite leitet zu oft weiter.")


def _yt(opts: dict):
    import yt_dlp

    return yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "noprogress": True, "socket_timeout": 20, **opts})


async def find_tutorials(topic: str, n: int = 4) -> list[dict]:
    def go() -> list[dict]:
        with _yt({"extract_flat": True, "skip_download": True}) as y:
            d = y.extract_info(f"ytsearch{n}:{topic[:200]}", download=False) or {}
        return [{"title": e.get("title") or "", "url": f"https://www.youtube.com/watch?v={e['id']}", "snippet": e.get("channel") or "",
                 "duration": e.get("duration") or 0} for e in d.get("entries") or [] if e.get("id")]
    try:
        return await asyncio.to_thread(go)
    except Exception as e:
        raise SkillError("YouTube ist gerade nicht erreichbar.") from e


def vtt_text(vtt: str) -> str:
    """Untertitel-Datei -> Fließtext (automatische Untertitel wiederholen jede Zeile)."""
    out: list[str] = []
    for line in vtt.splitlines():
        line = html.unescape(re.sub(r"<[^>]+>", "", line)).strip()
        if not line or "-->" in line or line.startswith(("WEBVTT", "Kind:", "Language:", "NOTE")) or line.isdigit():
            continue
        if line not in out[-3:]:
            out.append(line)
    return " ".join(out)


async def video_transcript(url: str, stt=None, limit: int = 16000) -> tuple[str, str]:
    """(Titel, gesprochener Text) eines YouTube-Videos: erst Untertitel, sonst Ton laden und selbst abhören."""
    m = YT_RE.match(url.strip())
    if not m:
        raise SkillError("Das ist kein YouTube-Link.")
    url = f"https://www.youtube.com/watch?v={m.group(1)}"
    with tempfile.TemporaryDirectory() as tmp:
        base = {"outtmpl": str(Path(tmp) / "v.%(ext)s"), "noplaylist": True}

        def subs() -> tuple[str, float, str]:
            with _yt({**base, "skip_download": True, "writesubtitles": True, "writeautomaticsub": True,
                      "subtitleslangs": ["de", "en", "de-orig", "en-orig"], "subtitlesformat": "vtt", "ignoreerrors": "only_download"}) as y:
                info = y.extract_info(url, download=True) or {}
            files = sorted(Path(tmp).glob("*.vtt"), key=lambda p: ".de" not in p.name)
            return info.get("title") or "", float(info.get("duration") or 0), vtt_text(files[0].read_text("utf-8", "replace")) if files else ""

        def audio() -> Path | None:
            with _yt({**base, "format": "bestaudio[ext=m4a]/bestaudio/worst"}) as y:
                y.extract_info(url, download=True)
            return next((p for p in Path(tmp).iterdir() if p.suffix != ".vtt"), None)
        try:
            title, dur, text = await asyncio.to_thread(subs)
            if len(text) < 200 and stt is not None and 0 < dur <= 2400:
                from .media import pcm

                f = await asyncio.to_thread(audio)
                if f:
                    text = " ".join(t for _, _, t in await asyncio.to_thread(stt.segments_sync, await pcm(f)))
        except SkillError:
            raise
        except Exception as e:
            log.info("Tutorial %s: %s", url, e)
            raise SkillError("Das Video ließ sich nicht laden.") from e
    if len(text) < 200:
        raise SkillError("In dem Video wird zu wenig gesprochen, daraus kann ich nichts lernen.")
    return title, text[:limit]
