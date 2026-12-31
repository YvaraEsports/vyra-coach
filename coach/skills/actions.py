"""Alle Fähigkeiten, die die KI im Studio benutzen darf.

Jede Fähigkeit bekommt ein Job-Objekt (ctx, siehe studio.py) und geprüfte Werte. Dateien nennt die KI nur über Kürzel (F1, F2 …),
die sie vorher von uns bekommen hat. Einen beliebigen Pfad kann sie also gar nicht angeben.

ask: None = läuft ohne Rückfrage (es entsteht höchstens eine neue Datei im Studio)
     "change" = verändert oder öffnet etwas auf dem Computer, fragt jedes Mal
     "internet" = geht ins Internet, fragt einmal pro Auftrag (nach dem Lesen eigener Dateien wieder jedes Mal)
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import SkillError, files, images, media, research


@dataclass
class Action:
    name: str
    doc: str  # für die KI (Englisch, kleine Modelle verstehen das besser)
    label: str  # für den Nutzer
    fn: Callable
    params: dict[str, tuple] = field(default_factory=dict)  # name -> (typ, Beschreibung, Standard)
    ask: str | None = None
    needs: str | None = None  # "pc" = PC-Zugriff eingeschaltet, "image"/"video"/"cutout" = Bild-KI eingerichtet
    heavy: bool = False  # nie zwei gleichzeitig, nicht während Call of Duty läuft


REQ = object()  # Pflichtwert
ACTIONS: dict[str, Action] = {}


def action(name, doc, label, params=None, **kw):
    def deco(fn):
        ACTIONS[name] = Action(name, doc, label, fn, params or {}, **kw)
        return fn
    return deco


def parse_time(v: Any) -> float | None:
    """83, "1:23", "0:01:23.5", "1m20s" -> Sekunden"""
    if v is None or isinstance(v, (int, float)):
        return None if v is None else float(v)
    s = str(v).strip().lower().replace(",", ".")
    if s in ("", "none", "null", "end", "ende", "start", "anfang"):
        return None
    if re.fullmatch(r"\d+(\.\d+)?( ?(s|sek|sec|sekunden|seconds))?", s):
        return float(re.match(r"[\d.]+", s).group())
    if re.fullmatch(r"\d+(:\d{1,2}){1,2}(\.\d+)?", s):
        t = 0.0
        for x in s.split(":"):
            t = t * 60 + float(x)
        return t
    m = re.fullmatch(r"(?:(\d+) ?h[a-z]*)? ?(?:(\d+) ?m[a-z]*)? ?(?:(\d+(?:\.\d+)?) ?s[a-z]*)?", s)
    if m and any(m.groups()):
        h, mi, se = (float(x or 0) for x in m.groups())
        return h * 3600 + mi * 60 + se
    raise SkillError(f"„{v}“ ist keine Zeitangabe (Beispiel: 1:23).")


def convert_args(act: Action, raw: dict, ctx) -> dict:
    """Werte der KI prüfen und umwandeln. Fehler gehen als Satz an die KI zurück, damit sie es richtig macht."""
    unknown = [k for k in raw if k not in act.params]
    if unknown:
        raise SkillError(f"{act.name} kennt {', '.join(unknown)} nicht. Möglich: {', '.join(act.params) or 'nichts'}.")
    out = {}
    for k, (typ, _doc, default) in act.params.items():
        v = raw.get(k)
        if isinstance(v, str) and not v.strip():
            v = None
        if typ.startswith("file"):
            want = typ.partition(":")[2]
            if typ.startswith("files"):
                refs = re.findall(r"\bF\d+\b", str(v or ""), re.I)
                out[k] = [ctx.file(r, want) for r in refs] if refs else [p for p in ctx.inputs() if not want or media.kind(p) == want]
            else:
                out[k] = ctx.file(str(v), want) if v else (ctx.only(want) if default is REQ else None)
            continue
        if v is None:
            if default is REQ:
                raise SkillError(f"{act.name} braucht „{k}“.")
            out[k] = default
        elif typ == "time":
            out[k] = parse_time(v)
        elif typ == "num":
            m = re.search(r"-?\d+(?:[.,]\d+)?", str(v))
            if not m and default is not REQ:
                out[k] = default  # „mittel“ statt einer Zahl: lieber der Standard als ein Abbruch
                continue
            if not m:
                raise SkillError(f"„{k}“ muss eine Zahl sein.")
            out[k] = float(m.group().replace(",", "."))
        elif typ.startswith("choice:"):
            opts = typ[7:].split("|")
            hit = next((o for o in opts if o.lower() == str(v).strip().lower()), None)
            if hit is None:
                raise SkillError(f"„{k}“ muss eins davon sein: {', '.join(opts)}.")
            out[k] = hit
        else:
            out[k] = str(v)[:8000]
    return out


# ---------------------------------------------------------------- Ansehen und verstehen
@action("file_info", "Length, size, resolution of a file.", "Datei prüfen", {"file": ("file", "file", REQ)})
async def file_info(ctx, file: Path):
    k, mb = media.kind(file), file.stat().st_size / 1e6
    if k in ("video", "audio"):
        i = await media.probe(file)
        return (f"{k}, {media.clock(i['duration'])} ({i['duration']:.1f}s), {i['width']}x{i['height']}, {i['fps']} fps, "
                f"{'with' if i['audio'] else 'no'} sound, {mb:.1f} MB")
    if k == "bild":
        im = await asyncio.to_thread(images.load, file)
        return f"image {im.width}x{im.height}, {mb:.1f} MB"
    return f"{file.suffix} file, {mb:.2f} MB"


@action("look_at", "Look at an image or video and answer a question about what is visible.", "Ansehen",
        {"file": ("file", "image or video", REQ), "question": ("text", "what to find out", "What is visible?")})
async def look_at(ctx, file: Path, question: str):
    k = media.kind(file)
    if k == "bild":
        pics = [("", await asyncio.to_thread(images.load, file))]
    elif k == "video":
        pics = await ctx.studio.video_frames(file, 6)
    else:
        raise SkillError("Ansehen kann ich nur Bilder und Videos.")
    return await ctx.studio.see(pics, question)


@action("listen_to", "Transcribe the speech in a video or audio file with timestamps. Use it to find where something is said.",
        "Anhören", {"file": ("file", "video or audio", REQ)}, heavy=True)
async def listen_to(ctx, file: Path):
    ctx.read_private = True
    segs = await ctx.studio.transcribe(file)
    text = "\n".join(f"[{media.clock(s)}-{media.clock(e)}] {t}" for s, e, t in segs)
    return text[:6000] or "no speech found"


@action("read_document", "Read a text, Word or PDF file.", "Dokument lesen", {"file": ("file", "document", REQ)})
async def read_document(ctx, file: Path):
    ctx.read_private = True
    return await asyncio.to_thread(files.read_text, file)


@action("write_document", "Write a text into a new file (letters, lists, scripts, descriptions).", "Text schreiben",
        {"name": ("text", "file name without extension", "Text"), "text": ("text", "the complete text", REQ),
         "format": ("choice:txt|md|csv", "file type", "txt")})
async def write_document(ctx, name: str, text: str, format: str):
    p = ctx.out(name, "." + format)
    p.write_text(text, encoding="utf-8-sig" if format == "csv" else "utf-8")
    return ctx.made(p)


# ---------------------------------------------------------------- Video
V = ("file:video", "video", REQ)


def _video(name, doc, label, params, call):
    @action(name, doc, label, {"file": V, **params}, heavy=True)
    async def fn(ctx, file: Path, **kw):
        p = ctx.out(f"{file.stem} {label.lower()}", ".mp4")
        await call(file, p, progress=ctx.progress, **kw)
        return ctx.made(p)


@action("cut_video", "Keep only the part from start to end (video or audio).", "Zuschneiden",
        {"file": ("file", "video or audio", REQ), "start": ("time", "like 0:12", None), "end": ("time", "like 0:45", None)}, heavy=True)
async def cut_video(ctx, file: Path, start, end):
    p = ctx.out(f"{file.stem} geschnitten", ".mp4" if media.kind(file) == "video" else ".mp3")
    await media.cut(file, p, start, end, ctx.progress)
    return ctx.made(p)


_video("remove_part", "Remove the part from start to end, keep the rest.", "Gekürzt",
       {"start": ("time", "like 0:12", REQ), "end": ("time", "like 0:45", REQ)}, media.remove_part)
_video("change_speed", "Speed up or slow down. factor 2 = twice as fast, 0.5 = slow motion.", "Tempo",
       {"factor": ("num", "0.1 to 20", REQ)}, media.speed)
_video("change_format", "Change the format: vertical / portrait / hochkant 9:16 for TikTok, Reels, Shorts, or 16:9, 1:1, 4:5.", "Format",
       {"fmt": ("choice:9:16|16:9|1:1|4:5", "target format", "9:16"),
        "fill": ("choice:blur|crop", "blur = whole picture with blurred borders, crop = cut out the middle", "blur")}, media.reframe)
_video("fade_video", "Fade in at the start and fade out at the end.", "Blende", {"seconds": ("num", "length of the fade", 1.0)}, media.fade)
_video("rotate_video", "Turn a video that lies on its side or upside down. Not for vertical format or TikTok: use change_format.", "Gedreht", {"degrees": ("num", "90, 180 or 270", 90)}, media.rotate)
_video("video_colors", "Change brightness (-1 to 1, 0 = same), contrast and saturation (1 = same, saturation 0 = black and white).",
       "Farben", {"brightness": ("num", "", 0.0), "contrast": ("num", "", 1.0), "saturation": ("num", "", 1.0)}, media.look)
_video("compress_video", "Make the file smaller, e.g. 10 MB for Discord.", "Verkleinert", {"target_mb": ("num", "size in MB", 10)},
       media.compress)


@action("join_videos", "Put several videos one after another, in the given order.", "Zusammenfügen",
        {"files": ("files:video", "like F1,F2,F3", REQ)}, heavy=True)
async def join_videos(ctx, files: list[Path]):
    p = ctx.out("Zusammengefügt", ".mp4")
    await media.join(files, p, ctx.progress)
    return ctx.made(p)


@action("highlights", "Automatically cut the loudest moments (cheering, callouts, shots) into one highlight video.", "Highlights",
        {"file": V, "count": ("num", "how many moments", 5), "seconds": ("num", "length of each", 8)}, heavy=True)
async def highlights(ctx, file: Path, count, seconds):
    p = ctx.out(f"{file.stem} Highlights", ".mp4")
    _, parts = await media.highlights(file, p, int(count), seconds, ctx.progress)
    return ctx.made(p) + " moments: " + ", ".join(f"{media.clock(a)}-{media.clock(b)}" for a, b in parts)


@action("subtitles", "Listen to the video and burn subtitles into it. Also creates an .srt file.", "Untertitel", {"file": V}, heavy=True)
async def subtitles(ctx, file: Path):
    caps = media.split_captions(await ctx.studio.transcribe(file))
    if not caps:
        raise SkillError("In dem Video wird nichts gesprochen, das ich verstehe.")
    p = ctx.out(f"{file.stem} mit Untertiteln", ".mp4")
    await media.burn_captions(file, p, caps, ctx.progress)
    s = files.free_name(p.with_suffix(".srt"))
    s.write_text(media.srt(caps), encoding="utf-8")
    return ctx.made(p) + " " + ctx.made(s)


@action("video_text", "Write text onto the video.", "Text im Video",
        {"file": V, "text": ("text", "the words", REQ), "position": ("text", "oben, mitte or unten", "unten"),
         "start": ("time", "from", None), "end": ("time", "until", None), "color": ("text", "color", "weiß")}, heavy=True)
async def video_text(ctx, file: Path, text, position, start, end, color):
    i = await media.need_video(file)
    layer = ctx.temp("text.png")
    im = await asyncio.to_thread(images.text_layer, text[:300], (i["width"], i["height"]), position, color)
    im.save(layer)
    p = ctx.out(f"{file.stem} mit Text", ".mp4")
    await media.overlay_png(file, p, layer, start, end, ctx.progress)
    return ctx.made(p)


@action("add_music", "Put music or another sound under a video.", "Musik",
        {"file": V, "music": ("file:audio", "audio file", REQ), "volume": ("num", "0.1 quiet to 1 loud", 0.25),
         "keep_sound": ("choice:yes|no", "keep the original sound", "yes")}, heavy=True)
async def add_music(ctx, file: Path, music: Path, volume, keep_sound):
    p = ctx.out(f"{file.stem} mit Musik", ".mp4")
    await media.music(file, music, p, volume, keep_sound == "yes", ctx.progress)
    return ctx.made(p)


@action("change_sound", "normalize = even, good loudness; volume = change by factor; mute = remove sound; extract = save sound as mp3.",
        "Ton", {"file": ("file", "video or audio", REQ), "mode": ("choice:normalize|volume|mute|extract", "", "normalize"),
                "volume": ("num", "factor for mode volume, 2 = twice as loud", 1.0)}, heavy=True)
async def change_sound(ctx, file: Path, mode, volume):
    p = ctx.out(f"{file.stem} Ton", ".mp3" if mode == "extract" or media.kind(file) == "audio" else ".mp4")
    if p.suffix == ".mp4" and file.suffix.lower() not in (".mp4", ".mov", ".m4v"):  # Bild wird nur kopiert: Hülle muss passen
        p = ctx.out(f"{file.stem} Ton", ".mkv")
    await media.sound(file, p, mode, volume, ctx.progress)
    return ctx.made(p)


@action("video_to_gif", "Turn a part (max 15 seconds) into a GIF.", "GIF",
        {"file": V, "start": ("time", "from", None), "end": ("time", "until", None), "width": ("num", "pixels", 480)}, heavy=True)
async def video_to_gif(ctx, file: Path, start, end, width):
    p = ctx.out(file.stem, ".gif")
    await media.gif(file, p, start, end, int(min(1280, max(64, width))), ctx.progress)
    return ctx.made(p)


@action("video_frame", "Save one frame of a video as an image, e.g. as the base for a thumbnail.", "Standbild",
        {"file": V, "time": ("time", "like 0:12", None)})
async def video_frame(ctx, file: Path, time):
    p = ctx.out(f"{file.stem} Standbild", ".png")
    await media.frame(file, p, time)
    return ctx.made(p)


@action("convert_file", "Convert to another file type: mp4, mov, mkv, webm, mp3, wav, m4a, png, jpg, webp.", "Umwandeln",
        {"file": ("file", "file", REQ), "to": ("choice:mp4|mov|mkv|webm|mp3|wav|m4a|ogg|flac|png|jpg|webp", "file type", REQ)}, heavy=True)
async def convert_file(ctx, file: Path, to):
    if file.suffix.lower() in ("." + to, ".jpeg" if to == "jpg" else ""):
        return f"nothing to do, the file already is {to}"
    p = ctx.out(file.stem, "." + to)
    if media.kind(file) == "bild":
        if "." + to not in media.IMAGE:
            raise SkillError("Ein Bild kann ich in png, jpg oder webp umwandeln. Für ein Video nimm slideshow.")
        await asyncio.to_thread(lambda: images.save(images.load(file), p))
    else:
        await media.convert(file, p, ctx.progress)
    return ctx.made(p)


@action("slideshow", "Make a video out of one or more images with a slow zoom.", "Diashow",
        {"files": ("files:bild", "like F1,F2", REQ), "seconds": ("num", "per image", 3), "fmt": ("choice:16:9|9:16|1:1", "", "16:9")}, heavy=True)
async def slideshow(ctx, files: list[Path], seconds, fmt):
    if not files:
        raise SkillError("Dafür brauche ich mindestens ein Bild.")
    p = ctx.out("Diashow", ".mp4")
    # erst normalisieren: durchsichtige oder gedrehte Fotos kann ffmpeg sonst nicht richtig lesen
    clean = []
    for n, f in enumerate(files[:60]):
        q = ctx.temp(f"dia{n}.png")
        await asyncio.to_thread(lambda f=f, q=q: images.load(f).convert("RGB").save(q))
        clean.append(q)
    await media.slideshow(clean, p, seconds, fmt, ctx.progress)
    return ctx.made(p)


# ---------------------------------------------------------------- Bild
B = ("file:bild", "image", REQ)


async def _image(ctx, file: Path, title: str, fn, ext: str = ""):
    p = ctx.out(f"{file.stem} {title}", ext or (file.suffix.lower() if file.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp") else ".png"))
    await asyncio.to_thread(lambda: images.save(fn(images.load(file)), p))
    return ctx.made(p)


@action("crop_image", "Crop an image to an aspect ratio (from the middle).", "Bild zuschneiden",
        {"file": B, "ratio": ("choice:16:9|9:16|1:1|4:5|4:3|3:1", "", "16:9")})
async def crop_image(ctx, file, ratio):
    return await _image(ctx, file, "zugeschnitten", lambda im: images.crop_ratio(im, ratio))


@action("resize_image", "Change the size in pixels. Give width or height or both.", "Bildgröße",
        {"file": B, "width": ("num", "pixels", 0), "height": ("num", "pixels", 0)})
async def resize_image(ctx, file, width, height):
    return await _image(ctx, file, "Größe", lambda im: images.resize(im, int(width), int(height)))


@action("adjust_image", "Change the look. 1 = unchanged, 1.3 = more, 0.7 = less. saturation 0 = black and white. blur in pixels.",
        "Bild anpassen", {"file": B, "brightness": ("num", "", 1.0), "contrast": ("num", "", 1.0), "saturation": ("num", "", 1.0),
                          "sharpness": ("num", "", 1.0), "blur": ("num", "", 0.0)})
async def adjust_image(ctx, file, **kw):
    return await _image(ctx, file, "angepasst", lambda im: images.adjust(im, **kw))


@action("rotate_image", "Rotate clockwise by degrees or mirror.", "Bild drehen", {"file": B, "how": ("text", "90, 180, 270 or mirror", "90")})
async def rotate_image(ctx, file, how):
    return await _image(ctx, file, "gedreht", lambda im: images.turn(im, how))


@action("image_text", "Write text onto an image (thumbnail, meme, poster).", "Text im Bild",
        {"file": B, "text": ("text", "the words", REQ), "position": ("text", "oben/mitte/unten + links/rechts", "unten"),
         "color": ("text", "color", "weiß"), "size": ("text", "small, normal, big or pixels", "normal")})
async def image_text(ctx, file, text, position, color, size):
    return await _image(ctx, file, "mit Text", lambda im: images.draw_text(im, text[:300], position, size, color))


@action("place_logo", "Put a logo or another image on top of an image.", "Logo einsetzen",
        {"file": B, "logo": ("file:bild", "the logo", REQ), "position": ("text", "oben/mitte/unten + links/rechts", "unten rechts"),
         "percent": ("num", "width in percent of the image", 18)})
async def place_logo(ctx, file, logo, position, percent):
    return await _image(ctx, file, "mit Logo", lambda im: images.place(im, images.load(logo), position, percent))


@action("collage", "Put several images into one grid.", "Collage",
        {"files": ("files:bild", "like F1,F2,F3", REQ), "columns": ("num", "0 = automatic", 0)})
async def collage(ctx, files, columns):
    p = ctx.out("Collage", ".jpg")
    await asyncio.to_thread(lambda: images.save(images.collage([images.load(f) for f in files[:36]], int(columns)), p))
    return ctx.made(p)


@action("remove_background", "Cut out the main subject, background becomes transparent.", "Freistellen", {"file": B}, needs="cutout", heavy=True)
async def remove_background(ctx, file):
    p = ctx.out(f"{file.stem} freigestellt", ".png")
    await ctx.studio.genai.cutout(file, p, ctx.progress)
    return ctx.made(p)


@action("generate_image", "Create new images from a description. Write a detailed description in ENGLISH: subject, style, light, colors.",
        "Bild erzeugen", {"prompt": ("text", "English description", REQ), "fmt": ("choice:quer|hoch|quadrat", "landscape/portrait/square", "quer"),
                          "count": ("num", "1 to 4", 1)}, needs="image", heavy=True)
async def generate_image(ctx, prompt, fmt, count):
    outs = [ctx.out("Bild " + " ".join(re.sub(r"[^\w ]", "", prompt).split()[:5]), ".png") for _ in range(int(min(4, max(1, count))))]
    await ctx.studio.genai.image(prompt, outs, fmt, None, ctx.progress)
    return " ".join(ctx.made(p) for p in outs)


@action("edit_image_ai", "Change the content of an image with AI (replace, add, remove things, change style). Describe the change in ENGLISH.",
        "Bild umgestalten", {"file": B, "change": ("text", "English instruction", REQ)}, needs="image", heavy=True)
async def edit_image_ai(ctx, file, change):
    p = ctx.out(f"{file.stem} umgestaltet", ".png")
    await ctx.studio.genai.image(change, [p], "quer", file, ctx.progress)
    return ctx.made(p)


@action("generate_video", "Create a new short video (2 to 5 seconds) from an ENGLISH description, or bring an image to life.",
        "Video erzeugen", {"prompt": ("text", "English description incl. movement", REQ), "image": ("file:bild", "optional start image", None),
                           "fmt": ("choice:quer|hoch|quadrat", "", "quer"), "seconds": ("num", "2 to 5", 3)}, needs="video", heavy=True)
async def generate_video(ctx, prompt, image, fmt, seconds):
    p = ctx.out("Video " + " ".join(re.sub(r"[^\w ]", "", prompt).split()[:5]), ".mp4")
    await ctx.studio.genai.video(prompt, p, fmt, seconds, image, ctx.progress)
    return ctx.made(p)


# ---------------------------------------------------------------- Dieser Computer
@action("find_files", "Search files in the user's allowed folders, newest first. Leave name empty for the newest files.", "Dateien suchen",
        {"name": ("text", "part of the file name", ""), "kind": ("choice:video|audio|bild|datei", "bild = image, datei = any", "datei"),
         "folder": ("text", "folder, empty = all", "")}, needs="pc")
async def find_files(ctx, name, kind, folder):
    ctx.read_private = True  # danach fragt jede Internet-Anfrage einzeln
    hits = await asyncio.to_thread(ctx.scope.find, name, kind, folder)
    if not hits:
        return f"nothing found. Allowed folders: {', '.join(ctx.scope.roots) or 'none'}"
    import datetime as dt

    return "\n".join(f"{ctx.add(p)}: {p.name} (folder {p.parent.name}, {p.stat().st_size / 1e6:.1f} MB, "
                     f"{dt.datetime.fromtimestamp(p.stat().st_mtime):%d.%m.%Y %H:%M})" for p in hits)


@action("look_at_screen", "Take a screenshot and answer a question about what is on the screen right now.", "Bildschirm ansehen",
        {"question": ("text", "what to find out", "What is on the screen?")}, needs="pc")
async def look_at_screen(ctx, question):
    ctx.read_private = True
    return await ctx.studio.see([("", await ctx.studio.screenshot())], question)


@action("move_files", "Move files into an allowed folder.", "Dateien verschieben",
        {"files": ("files", "like F1,F2", REQ), "folder": ("text", "like Videos/Scrims, new subfolders are created", REQ)}, needs="pc", ask="change")
async def move_files(ctx, files, folder):
    return await _transfer(ctx, files, folder, "move")


@action("copy_files", "Copy files into an allowed folder, e.g. to save a result there.", "Dateien kopieren",
        {"files": ("files", "like F1,F2", REQ), "folder": ("text", "like Videos/Scrims", REQ)}, needs="pc", ask="change")
async def copy_files(ctx, files, folder):
    return await _transfer(ctx, files, folder, "copy")


async def _transfer(ctx, paths, folder, how):
    d = ctx.scope.folder(folder, create=True)
    for p in paths:
        new = await asyncio.to_thread(getattr(files, how), ctx.scope.need(p), d)
        if how == "move":
            ctx.moved(p, new)
    return f"{len(paths)} files {'moved' if how == 'move' else 'copied'} to {folder}"


@action("rename_file", "Rename a file. The extension stays the same.", "Umbenennen",
        {"file": ("file", "file", REQ), "name": ("text", "new name", REQ)}, needs="pc", ask="change")
async def rename_file(ctx, file, name):
    new = files.rename(ctx.scope.need(file), name)
    ctx.moved(file, new)
    return f"renamed to {new.name}"


@action("trash_files", "Move files to the recycle bin.", "In den Papierkorb", {"files": ("files", "like F1,F2", REQ)}, needs="pc", ask="change")
async def trash_files(ctx, files):
    from .files import trash

    for p in files:
        await asyncio.to_thread(trash, ctx.scope.need(p))
        ctx.moved(p, None)
    return f"{len(files)} files moved to the recycle bin"


@action("open_file", "Open a file on the user's computer with its normal program.", "Datei öffnen", {"file": ("file", "file", REQ)},
        needs="pc", ask="change")
async def open_file(ctx, file):
    files.open_file(ctx.scope.need(file))
    return "opened"


@action("open_app", "Start a program on the user's computer.", "Programm öffnen", {"name": ("text", "program name", REQ)}, needs="pc", ask="change")
async def open_app(ctx, name):
    label, path = await asyncio.to_thread(files.find_app, name)
    files.open_app(path)
    return f"{label} started"


# ---------------------------------------------------------------- Internet und Lernen
@action("web_search", "Search the internet for current information or instructions.", "Im Internet suchen",
        {"query": ("text", "search words, no private data", REQ)}, ask="internet")
async def web_search(ctx, query):
    return "\n".join(f"{ctx.web(r['url'], r['title'])}: {r['title']} ({r['url'][:90]})\n   {r['snippet'][:260]}"
                     for r in await research.search(query))


@action("read_page", "Read a page from the search results.", "Webseite lesen", {"page": ("text", "like W1", REQ)}, ask="internet")
async def read_page(ctx, page):
    return await research.read_page(ctx.page(page))


@action("learn_skill", "Learn how to do something new from YouTube tutorials or web pages and remember it as a skill. Use it when the user wants "
        "you to learn something or when you do not know how to do a task well.", "Neuen Skill lernen",
        {"topic": ("text", "what to learn, as a search phrase", REQ), "link": ("text", "optional YouTube link from the user", "")}, ask="internet")
async def learn_skill(ctx, topic, link):
    return await ctx.studio.skills.learn(topic, ctx.checked_link(link), ctx)


@action("suggest_new_tool", "When no action can do the job: let the AI write a new function (plugin). The user must read it and switch it on.",
        "Neue Funktion entwerfen", {"wish": ("text", "what the function should do", REQ)})
async def suggest_new_tool(ctx, wish):
    pm = getattr(ctx.studio.coach, "plugins", None)
    if pm is None:
        raise SkillError("Die Werkstatt ist nicht geladen.")
    d = await pm.draft(wish)
    name = d["name"]
    n = 2
    while pm.path(name).exists():
        name, n = f"{d['name'][:36]}_{n}", n + 1
    pm.save(name, d["code"])
    if not d["check"]["ok"]:
        return f"draft '{name}' saved in Werkstatt but it still has an error: {d['check']['error']}. Tell the user honestly."
    return f"draft '{name}' saved in the tab Werkstatt, switched OFF. Tell the user to read it there and switch it on."


def describe(act: Action) -> str:
    ps = []
    for k, (typ, doc, default) in act.params.items():
        t = typ.partition(":")[2].replace("|", "/") if typ.startswith("choice") else typ.partition(":")[0]
        ps.append(f"{k}{'' if default is REQ else '?'} ({t}{', ' + doc if doc and not typ.startswith('choice') else ''})")
    return f"- {act.name}: {act.doc} Args: {'; '.join(ps) or 'none'}"


# ------------------------------------------------------- Auswahl für kleine Modelle
def step_schema(acts: list[Action], own: list[dict], finish: str, handles: dict[str, str]) -> dict:
    """Format für genau einen Schritt. Ollama erzwingt es beim Schreiben: Die KI kann weder eine Angabe erfinden noch eine Datei,
    die es nicht gibt. handles: F1 -> Art der Datei. Fähigkeiten ohne passende Datei fallen weg."""
    def one(name, props, need):
        return {"type": "object", "properties": {"action": {"const": name}, "args": {"type": "object", "properties": props, "required": need,
                                                                                     "additionalProperties": False}},
                "required": ["action", "args"], "additionalProperties": False}
    out = [{"type": "object", "properties": {"action": {"const": finish}, "reply": {"type": "string"}}, "required": ["action", "reply"],
            "additionalProperties": False}]
    for a in acts:
        props, need = {}, []
        for k, (typ, _doc, default) in a.params.items():
            if typ.startswith("file"):
                want = typ.partition(":")[2]
                fit = [h for h, kind in handles.items() if not want or kind == want]
                if not fit:
                    if default is REQ:
                        break
                    continue
                props[k] = {"type": "string"} if typ.startswith("files") else {"enum": fit[-30:]}
            elif typ == "num":
                props[k] = {"type": "number"}
            elif typ.startswith("choice:"):
                props[k] = {"enum": typ[7:].split("|")}
            else:
                props[k] = {"type": "string"}
            if default is REQ:
                need.append(k)
        else:
            out.append(one(a.name, props, need))
    out += [one(t["name"], {k: {"type": "string"} for k in t["input_schema"]["properties"]}, list(t["input_schema"].get("required") or [])) for t in own]
    return {"anyOf": out}


_G = {
    "video": "file_info look_at listen_to cut_video remove_part change_speed change_format fade_video rotate_video video_colors compress_video join_videos "
             "highlights subtitles video_text add_music change_sound video_to_gif video_frame convert_file slideshow generate_video",
    "image": "file_info look_at crop_image resize_image adjust_image rotate_image image_text place_logo collage remove_background generate_image "
             "edit_image_ai convert_file slideshow",
    "doc": "file_info read_document", "write": "write_document",
    "pc": "find_files read_document look_at look_at_screen move_files copy_files rename_file trash_files open_file open_app",
    "web": "web_search read_page",
    "learn": "learn_skill suggest_new_tool",
}
_VIDEO = re.compile(r"\b(videos?|clips?|vods?|film\w*|gifs?|untertitel\w*|highlights?|musik|tonspur|ton|tiktoks?|shorts|reels?|montage|zeitlupe|subtitles?|sound|music)\b", re.I)
_IMAGE = re.compile(r"\b(bild(er|es)?|fotos?|thumbnails?|logos?|posters?|banner|collage|wallpaper|meme|zeichn\w*|male?|images?|pictures?|photos?|draw)\b", re.I)
_DOC = re.compile(r"\b(dokument\w*|pdfs?|text ?datei\w*|tabelle|liste|csv|markdown|document|spreadsheet|zusammenfass\w*|fass)\b", re.I)
_WRITE = re.compile(r"\b(schreib\w*|speicher\w*|erstell\w*|notier\w*|als (datei|pdf|word|text|tabelle)|write|save|create)\b", re.I)


def fitting(acts: list[Action], request: str, kinds: set[str], pc: bool, web: bool, learn: bool, edit: bool, extra: str = "") -> list[Action]:
    """Nur die Fähigkeiten, die zum Auftrag passen: Kleine Modelle verlaufen sich sonst zwischen 46 Möglichkeiten.
    Ohne klaren Hinweis bleiben alle. Der Agent bekommt sie auch alle, sobald etwas schiefgeht."""
    g = set()
    if kinds & {"video", "audio"} or (_VIDEO.search(request) and (edit or not pc)):
        g.add("video")
    if "bild" in kinds or (_IMAGE.search(request) and (edit or not pc)):
        g.add("image")
    if "datei" in kinds or _DOC.search(request):
        g.add("doc")
    if _WRITE.search(request):
        g.add("write")
    g |= {n for n, on in (("pc", pc), ("web", web), ("learn", learn)) if on}
    if not g:
        return acts
    names = {n for x in g for n in _G[x].split()}
    return [a for a in acts if a.name in names or a.name in extra]
