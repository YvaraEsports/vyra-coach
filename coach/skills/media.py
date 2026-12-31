"""Video- und Audio-Bearbeitung mit ffmpeg. Originale werden nie verändert, es entsteht immer eine neue Datei."""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
import subprocess
import tempfile
from pathlib import Path

import numpy as np

from . import SkillError

log = logging.getLogger(__name__)
VIDEO = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".ts", ".flv", ".wmv", ".mpg", ".mpeg"}
AUDIO = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".opus", ".flac"}
IMAGE = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff"}
X264 = ["-c:v", "libx264", "-preset", "fast", "-crf", "19", "-pix_fmt", "yuv420p", "-movflags", "+faststart"]
AAC = ["-c:a", "aac", "-b:a", "192k"]
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # Windows: kein schwarzes Fenster


def kind(p: Path | str) -> str:
    s = Path(p).suffix.lower()
    return "video" if s in VIDEO else "audio" if s in AUDIO else "bild" if s in IMAGE else "datei"


def tool(name: str) -> str:
    found = shutil.which(name)
    for d in ("/opt/homebrew/bin", "/usr/local/bin"):  # App aus dem Finder gestartet: Homebrew fehlt im PATH
        if not found and (Path(d) / name).exists():
            found = str(Path(d) / name)
    if not found:
        raise SkillError(f"{name} fehlt. Mac: „brew install ffmpeg“, Windows: install_windows.bat noch einmal starten.")
    return found


def src(p: Path | str) -> list[str]:
    """Eingabe-Datei. Nur echte Dateien: Listen (m3u8 …) dürfen nichts nachladen."""
    return ["-protocol_whitelist", "file,pipe", "-i", f"file:{Path(p).resolve()}"]


async def probe(p: Path) -> dict:
    proc = await asyncio.create_subprocess_exec(
        tool("ffprobe"), "-v", "error", "-protocol_whitelist", "file,pipe", "-show_format", "-show_streams", "-of", "json",
        f"file:{Path(p).resolve()}", stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=NO_WINDOW)
    out, _ = await proc.communicate()
    try:
        d = json.loads(out or b"{}")
    except ValueError:
        d = {}
    if not d.get("streams"):
        raise SkillError(f"„{Path(p).name}“ lässt sich nicht als Video oder Audio lesen.")
    v = next((s for s in d["streams"] if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")), None)
    a = any(s.get("codec_type") == "audio" for s in d["streams"])
    w, h = (int(v.get("width") or 0), int(v.get("height") or 0)) if v else (0, 0)
    rot = next((abs(int(float(x["rotation"]))) for x in (v or {}).get("side_data_list", []) if "rotation" in x), 0)
    if rot % 180 == 90:
        w, h = h, w
    n, _, m = str((v or {}).get("avg_frame_rate") or "0/1").partition("/")
    fps = float(n) / float(m or 1) if float(m or 1) else 0.0
    return {"duration": float(d.get("format", {}).get("duration") or 0), "width": w, "height": h, "fps": round(fps, 2),
            "video": v is not None, "audio": a, "bytes": int(d.get("format", {}).get("size") or 0)}


async def need_video(p: Path) -> dict:
    i = await probe(p)
    if not i["video"]:
        raise SkillError(f"„{Path(p).name}“ hat kein Bild.")
    return i


async def run(args: list[str], out: Path, duration: float = 0, progress=None) -> Path:
    """ffmpeg starten. progress(0–100). Wird der Auftrag gestoppt, endet auch ffmpeg und die halbe Datei verschwindet."""
    cmd = [tool("ffmpeg"), "-hide_banner", "-nostdin", "-v", "error", "-n", *args, "-progress", "pipe:1", "-nostats",
           f"file:{out}"]
    log.debug("ffmpeg %s", " ".join(cmd[1:]))
    with tempfile.TemporaryFile() as err:
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=subprocess.PIPE, stderr=err, creationflags=NO_WINDOW)
        try:
            async for raw in proc.stdout:
                k, _, v = raw.decode("ascii", "ignore").strip().partition("=")
                if k == "out_time_us" and v.isdigit() and duration > 0 and progress:
                    progress(min(99, int(int(v) / 1e4 / duration)))
            code = await proc.wait()
        except asyncio.CancelledError:
            proc.kill()
            await proc.wait()
            out.unlink(missing_ok=True)
            raise
        err.seek(0)
        msg = err.read().decode("utf-8", "replace").strip()
    if code or not out.exists() or out.stat().st_size == 0:
        out.unlink(missing_ok=True)
        log.warning("ffmpeg: %s", msg[-600:])
        raise SkillError("Das Video-Programm meldet einen Fehler: " + (msg.splitlines() or ["unbekannt"])[-1][:200])
    return out


def _range(start: float | None, end: float | None, dur: float) -> tuple[float, float]:
    s = max(0.0, start or 0.0)
    e = min(dur, end) if end else dur
    if dur <= 0 or s >= dur or e - s < 0.05:
        raise SkillError(f"Der Bereich {clock(s)} bis {clock(e)} passt nicht, die Datei ist {clock(dur)} lang.")
    return s, e


def clock(s: float) -> str:
    s = max(0, s)
    return f"{int(s // 60)}:{int(s % 60):02d}" if s < 3600 else f"{int(s // 3600)}:{int(s % 3600 // 60):02d}:{int(s % 60):02d}"


def even(n: float) -> int:
    return max(2, int(round(n / 2)) * 2)


# ------------------------------------------------------------------ Schneiden
async def cut(p: Path, out: Path, start=None, end=None, progress=None) -> Path:
    i = await probe(p)
    s, e = _range(start, end, i["duration"])
    enc = (X264 if i["video"] else ["-vn"]) + (AAC if i["audio"] else [])
    return await run(["-ss", f"{s:.3f}", *src(p), "-t", f"{e - s:.3f}", *enc], out, e - s, progress)


async def keep_parts(p: Path, out: Path, parts: list[tuple[float, float]], progress=None) -> Path:
    """Mehrere Stellen aus einem Video hintereinander."""
    i = await need_video(p)
    f, n = [], len(parts)
    for k, (s, e) in enumerate(parts):
        f.append(f"[0:v]trim={s:.3f}:{e:.3f},setpts=PTS-STARTPTS[v{k}]")
        if i["audio"]:
            f.append(f"[0:a]atrim={s:.3f}:{e:.3f},asetpts=PTS-STARTPTS[a{k}]")
    pads = "".join(f"[v{k}]" + (f"[a{k}]" if i["audio"] else "") for k in range(n))
    f.append(f"{pads}concat=n={n}:v=1:a={int(i['audio'])}[v]" + ("[a]" if i["audio"] else ""))
    maps = ["-map", "[v]"] + (["-map", "[a]", *AAC] if i["audio"] else [])
    return await run([*src(p), "-filter_complex", ";".join(f), *maps, *X264], out, sum(e - s for s, e in parts), progress)


async def remove_part(p: Path, out: Path, start=None, end=None, progress=None) -> Path:
    i = await probe(p)
    s, e = _range(start, end, i["duration"])
    parts = [(a, b) for a, b in ((0.0, s), (e, i["duration"])) if b - a > 0.05]
    if not parts:
        raise SkillError("Dann bliebe nichts vom Video übrig.")
    return await keep_parts(p, out, parts, progress)


async def join(paths: list[Path], out: Path, progress=None) -> Path:
    """Videos hintereinander. Größe und Bildrate richten sich nach dem ersten."""
    if len(paths) < 2:
        raise SkillError("Zum Zusammenfügen brauche ich mindestens zwei Videos.")
    infos = [await need_video(p) for p in paths]
    w, h, fps = even(infos[0]["width"]), even(infos[0]["height"]), min(60, infos[0]["fps"] or 30)
    args, f = [], []
    for p in paths:
        args += src(p)
    for k, i in enumerate(infos):
        f.append(f"[{k}:v]scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,"
                 f"fps={fps},format=yuv420p[v{k}]")
        f.append(f"[{k}:a]aresample=48000,aformat=channel_layouts=stereo[a{k}]" if i["audio"] else
                 f"anullsrc=r=48000:cl=stereo,atrim=0:{i['duration']:.3f}[a{k}]")
    f.append("".join(f"[v{k}][a{k}]" for k in range(len(paths))) + f"concat=n={len(paths)}:v=1:a=1[v][a]")
    return await run([*args, "-filter_complex", ";".join(f), "-map", "[v]", "-map", "[a]", *X264, *AAC], out,
                     sum(i["duration"] for i in infos), progress)


# ------------------------------------------------------------------ Bild
async def video_filter(p: Path, out: Path, vf: str, progress=None, complex_: bool = False) -> Path:
    i = await need_video(p)
    f = ["-filter_complex", vf, "-map", "[v]", "-map", "0:a?"] if complex_ else ["-vf", vf]
    return await run([*src(p), *f, *X264, *AAC], out, i["duration"], progress)


async def reframe(p: Path, out: Path, fmt: str = "9:16", fill: str = "blur", progress=None) -> Path:
    """Format ändern, z. B. 9:16 für TikTok/Shorts. blur = ganzes Bild mit unscharfem Rand, crop = Mitte ausschneiden."""
    w, h = {"9:16": (1080, 1920), "16:9": (1920, 1080), "1:1": (1080, 1080), "4:5": (1080, 1350)}.get(fmt, (0, 0))
    if not w:
        raise SkillError("Mögliche Formate: 9:16, 16:9, 1:1, 4:5.")
    if fill == "crop":
        return await video_filter(p, out, f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},setsar=1", progress)
    vf = (f"[0:v]split[a][b];[a]scale={w // 4}:{h // 4}:force_original_aspect_ratio=increase,crop={w // 4}:{h // 4},boxblur=12:2,"
          f"scale={w}:{h}[bg];[b]scale={w}:{h}:force_original_aspect_ratio=decrease[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[v]")
    return await video_filter(p, out, vf, progress, complex_=True)


async def look(p: Path, out: Path, brightness=0.0, contrast=1.0, saturation=1.0, progress=None) -> Path:
    c = (min(1, max(-1, brightness)), min(3, max(0, contrast)), min(3, max(0, saturation)))
    return await video_filter(p, out, "eq=brightness={:.2f}:contrast={:.2f}:saturation={:.2f}".format(*c), progress)


async def rotate(p: Path, out: Path, degrees: int = 90, progress=None) -> Path:
    vf = {90: "transpose=1", 180: "hflip,vflip", 270: "transpose=2", -90: "transpose=2"}.get(int(degrees))
    if not vf:
        raise SkillError("Drehen geht um 90, 180 oder 270 Grad.")
    return await video_filter(p, out, vf, progress)


async def fade(p: Path, out: Path, seconds: float = 1.0, progress=None) -> Path:
    i = await need_video(p)
    d = min(max(0.1, seconds), i["duration"] / 2)
    end = max(0, i["duration"] - d)
    af = ["-af", f"afade=t=in:d={d:.2f},afade=t=out:st={end:.2f}:d={d:.2f}"] if i["audio"] else []
    return await run([*src(p), "-vf", f"fade=t=in:d={d:.2f},fade=t=out:st={end:.2f}:d={d:.2f}", *af, *X264, *AAC], out,
                     i["duration"], progress)


async def speed(p: Path, out: Path, factor: float = 2.0, progress=None) -> Path:
    if not 0.1 <= factor <= 20:
        raise SkillError("Das Tempo muss zwischen 0.1 (Zeitlupe) und 20 liegen.")
    i = await need_video(p)
    tempo, rest = [], factor
    while rest > 2 or rest < 0.5:  # atempo kann nur 0.5 bis 2 pro Schritt
        step = 2.0 if rest > 2 else 0.5
        tempo.append(f"atempo={step}")
        rest /= step
    tempo.append(f"atempo={rest:.4f}")
    af = ["-af", ",".join(tempo)] if i["audio"] else []
    return await run([*src(p), "-vf", f"setpts=PTS/{factor}", *af, "-r", str(min(60, i["fps"] or 30)), *X264, *AAC], out,
                     i["duration"] / factor, progress)


async def overlay_png(p: Path, out: Path, png: Path, start=None, end=None, progress=None) -> Path:
    i = await need_video(p)
    s, e = _range(start, end, i["duration"])
    vf = f"[0:v][1:v]overlay=0:0:enable='between(t,{s:.3f},{e:.3f})'[v]"
    return await run([*src(p), *src(png), "-filter_complex", vf, "-map", "[v]", "-map", "0:a?", *X264, *AAC], out,
                     i["duration"], progress)


# ------------------------------------------------------------------ Ton
async def sound(p: Path, out: Path, mode: str = "normalize", volume: float = 1.0, progress=None) -> Path:
    i = await probe(p)
    if not i["audio"]:
        raise SkillError(f"„{Path(p).name}“ hat keinen Ton.")
    if mode == "extract":
        return await run([*src(p), "-vn", "-c:a", "libmp3lame", "-q:a", "2"], out, i["duration"], progress)
    vcopy = ["-c:v", "copy"] if i["video"] else []
    if mode == "mute":
        if not i["video"]:
            raise SkillError("Das ist eine reine Tondatei, stumm bliebe nichts übrig.")
        return await run([*src(p), "-an", *vcopy], out, i["duration"], progress)
    af = "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000" if mode == "normalize" else f"volume={min(10, max(0, volume)):.2f}"
    enc = AAC if out.suffix.lower() in (".mp4", ".m4a", ".mov", ".mkv") else []
    return await run([*src(p), "-af", af, *vcopy, *enc], out, i["duration"], progress)


async def music(p: Path, audio: Path, out: Path, volume: float = 0.25, keep_sound: bool = True, progress=None) -> Path:
    """Musik unterlegen: Sie läuft in Schleife bis zum Ende des Videos und blendet dort aus."""
    i = await need_video(p)
    if not (await probe(audio))["audio"]:
        raise SkillError(f"„{audio.name}“ hat keinen Ton.")
    d = i["duration"]
    f = f"[1:a]volume={min(3, max(0, volume)):.2f},atrim=0:{d:.3f},afade=t=out:st={max(0, d - 1.5):.2f}:d=1.5[m]"
    if keep_sound and i["audio"]:
        f += ";[0:a][m]amix=inputs=2:duration=first:normalize=0[a]"
    else:
        f = f.replace("[m]", "[a]")
    return await run([*src(p), "-stream_loop", "-1", *src(audio), "-filter_complex", f, "-map", "0:v:0", "-map", "[a]",
                      "-c:v", "copy", *AAC, "-t", f"{d:.3f}"], out, d, progress)


async def pcm(p: Path, rate: int = 16000) -> np.ndarray:
    """Ton als Mono-Zahlenreihe (−1 … 1)."""
    if not (await probe(p))["audio"]:
        raise SkillError(f"„{Path(p).name}“ hat keinen Ton.")
    proc = await asyncio.create_subprocess_exec(tool("ffmpeg"), "-nostdin", "-v", "error", *src(p), "-vn", "-ac", "1", "-ar", str(rate),
                                                "-f", "s16le", "pipe:1", stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                                creationflags=NO_WINDOW)
    try:
        raw, _ = await proc.communicate()
    except asyncio.CancelledError:
        proc.kill()
        raise
    return np.frombuffer(raw[: len(raw) // 2 * 2], dtype="<i2").astype(np.float32) / 32768.0


def loud_moments(audio: np.ndarray, rate: int, count: int = 5, length: float = 8.0) -> list[tuple[float, float]]:
    """Die lautesten Stellen, gemessen am Durchschnitt (Jubel, Callouts, Schüsse). Kein Spielverständnis, nur Lautstärke."""
    n = len(audio) // rate
    if n < 1:
        return []
    rms = np.sqrt(np.mean(audio[: n * rate].reshape(n, rate) ** 2, axis=1))
    smooth = np.convolve(rms, np.ones(3) / 3, mode="same")
    parts: list[tuple[float, float]] = []
    for sec in np.argsort(-smooth):
        s = max(0.0, float(sec) - length * 0.65)  # mehr davor als danach: der Spielzug kommt vor dem Jubel
        e = min(float(n), s + length)
        if all(e <= a or s >= b for a, b in parts):
            parts.append((s, e))
        if len(parts) >= count:
            break
    return sorted(parts)


async def highlights(p: Path, out: Path, count: int = 5, seconds: float = 8.0, progress=None) -> tuple[Path, list]:
    await need_video(p)
    parts = loud_moments(await pcm(p, 8000), 8000, min(30, max(1, int(count))), min(60, max(2, seconds)))
    if not parts:
        raise SkillError("Das Video ist zu kurz für Highlights.")
    return await keep_parts(p, out, parts, progress), parts


# ------------------------------------------------------------------ Export
async def compress(p: Path, out: Path, target_mb: float = 10, progress=None) -> Path:
    i = await need_video(p)
    ab = 96 if i["audio"] else 0
    vb = target_mb * 8000 / max(0.1, i["duration"]) * 0.94 - ab
    if vb < 80:
        raise SkillError(f"{target_mb:g} MB sind für {clock(i['duration'])} Video zu wenig. Kürze es vorher oder nimm mehr MB.")
    h = 1080 if vb > 3500 else 720 if vb > 1200 else 480 if vb > 400 else 360
    scale = f"scale='if(gt(iw,ih),-2,min({h},iw))':'if(gt(iw,ih),min({h},ih),-2)'"
    fps = ["-r", "30"] if i["fps"] > 31 and vb < 3500 else []
    with tempfile.TemporaryDirectory() as tmp:
        base = ["-c:v", "libx264", "-preset", "medium", "-b:v", f"{int(vb)}k", "-pix_fmt", "yuv420p", "-passlogfile",
                str(Path(tmp) / "x")]
        half = (lambda n: progress(n // 2)) if progress else None
        await run([*src(p), "-vf", scale, *fps, *base, "-pass", "1", "-an"], Path(tmp) / "null.mp4", i["duration"], half)
        rest = (lambda n: progress(50 + n // 2)) if progress else None
        return await run([*src(p), "-vf", scale, *fps, *base, "-pass", "2", "-movflags", "+faststart", "-c:a", "aac", "-b:a", "96k"],
                         out, i["duration"], rest)


async def gif(p: Path, out: Path, start=None, end=None, width: int = 480, progress=None) -> Path:
    i = await need_video(p)
    s, e = _range(start, end, i["duration"])
    e = min(e, s + 15)
    vf = (f"fps=12,scale={even(min(width, i['width']))}:-2:flags=lanczos,split[a][b];[a]palettegen[p];[b][p]paletteuse")
    return await run(["-ss", f"{s:.3f}", "-t", f"{e - s:.3f}", *src(p), "-filter_complex", vf], out, e - s, progress)


async def frame(p: Path, out: Path, at: float | None = None) -> Path:
    i = await need_video(p)
    t = min(max(0.0, at if at is not None else i["duration"] / 2), max(0.0, i["duration"] - 0.1))
    return await run(["-ss", f"{t:.3f}", *src(p), "-frames:v", "1", "-update", "1"], out)


async def convert(p: Path, out: Path, progress=None) -> Path:
    i, ext = await probe(p), out.suffix.lower()
    if ext in AUDIO:
        if not i["audio"]:
            raise SkillError(f"„{Path(p).name}“ hat keinen Ton.")
        return await run([*src(p), "-vn"], out, i["duration"], progress)
    if ext == ".webm":
        return await run([*src(p), "-c:v", "libvpx-vp9", "-crf", "32", "-b:v", "0", "-row-mt", "1", "-c:a", "libopus"], out,
                         i["duration"], progress)
    if ext not in (".mp4", ".mov", ".mkv") or not i["video"]:
        raise SkillError("Mögliche Formate: mp4, mov, mkv, webm und bei Ton mp3, wav, m4a, ogg, flac.")
    return await run([*src(p), *X264, *AAC], out, i["duration"], progress)


async def slideshow(images: list[Path], out: Path, seconds: float = 3.0, fmt: str = "16:9", progress=None) -> Path:
    """Bilder als Video mit langsamem Zoom. Läuft auf jedem Gerät, auch ohne Grafikkarte."""
    w, h = {"16:9": (1920, 1080), "9:16": (1080, 1920), "1:1": (1080, 1080)}.get(fmt, (1920, 1080))
    sec, args, f = min(20, max(1, seconds)), [], []
    n = int(sec * 30)
    for k, p in enumerate(images[:60]):
        args += src(p)
        zoom = f"1+0.10*on/{n}" if k % 2 == 0 else f"1.10-0.10*on/{n}"
        f.append(f"[{k}:v]scale={w * 2}:{h * 2}:force_original_aspect_ratio=increase,crop={w * 2}:{h * 2},setsar=1,"
                 f"zoompan=z='{zoom}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={n}:s={w}x{h}:fps=30,"
                 f"trim=end_frame={n},format=yuv420p[v{k}]")
    f.append("".join(f"[v{k}]" for k in range(len(f))) + f"concat=n={len(f)}:v=1:a=0[v]")
    return await run([*args, "-filter_complex", ";".join(f), "-map", "[v]", *X264], out, sec * (len(f) - 1), progress)


# ------------------------------------------------------------------ Untertitel
def split_captions(segments: list[tuple[float, float, str]], max_chars: int = 42) -> list[tuple[float, float, str]]:
    """Lange Sätze in kurze Häppchen teilen, die Zeit wird nach Textlänge verteilt."""
    out: list[tuple[float, float, str]] = []
    for s, e, text in segments:
        chunks, cur = [], ""
        for w in text.split():
            if cur and len(cur) + 1 + len(w) > max_chars:
                chunks.append(cur)
                cur = w
            else:
                cur = f"{cur} {w}".strip()
        chunks += [cur] if cur else []
        total, t = sum(map(len, chunks)) or 1, s
        for c in chunks:
            d = (e - s) * len(c) / total
            out.append((t, t + d, c))
            t += d
    return out


def srt(captions: list[tuple[float, float, str]]) -> str:
    def ts(x: float) -> str:
        ms = int(round(x * 1000))
        return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"
    return "\n".join(f"{n}\n{ts(s)} --> {ts(e)}\n{t}\n" for n, (s, e, t) in enumerate(captions, 1))


async def burn_captions(p: Path, out: Path, captions: list[tuple[float, float, str]], progress=None) -> Path:
    """Untertitel fest ins Bild. Text kommt aus Pillow, weil manche ffmpeg-Versionen (Homebrew) keinen Text können."""
    from .images import caption_strip

    i = await need_video(p)
    w, h = even(i["width"]), even(i["height"])
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        strip_h = even(h * 0.2)
        await asyncio.to_thread(caption_strip("", w, strip_h).save, d / "leer.png")
        lines, t = ["ffconcat version 1.0"], 0.0
        for n, (s, e, text) in enumerate(captions):
            if s > t + 0.01:
                lines += ["file leer.png", f"duration {s - t:.3f}"]
            s = max(s, t)
            await asyncio.to_thread(caption_strip(text, w, strip_h).save, d / f"{n}.png")
            lines += [f"file {n}.png", f"duration {max(0.05, e - s):.3f}"]
            t = max(e, s + 0.05)
        lines += ["file leer.png", "duration 1", "file leer.png"]
        (d / "liste.txt").write_text("\n".join(lines), encoding="utf-8")
        vf = f"[0:v]scale={w}:{h}[b];[1:v]format=rgba[c];[b][c]overlay=0:H-h-{int(h * 0.05)}:eof_action=pass[v]"
        return await run([*src(p), "-f", "concat", "-safe", "0", "-i", str(d / "liste.txt"), "-filter_complex", vf, "-map", "[v]",
                          "-map", "0:a?", *X264, *AAC, "-t", f"{i['duration']:.3f}"], out, i["duration"], progress)

