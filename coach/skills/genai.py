"""Bilder und Videos lokal erzeugen: Einrichtung (eigene Python-Umgebung, einmalig) und Aufruf von genai_worker.py.

Nach dem Herunterladen läuft der Prozess mit HF_HUB_OFFLINE=1, Beschreibungen und Bilder verlassen den Computer also nie.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import random
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import SkillError
from .media import NO_WINDOW, tool

log = logging.getLogger(__name__)
WORKER = Path(__file__).with_name("genai_worker.py")
PACKAGES = ["diffusers==0.44.0", "transformers>=5.0,<6", "accelerate>=1.0", "safetensors", "peft>=0.17", "sentencepiece", "ftfy",
            "imageio", "imageio-ffmpeg", "rembg[cpu]>=2.0.70"]
CUDA_INDEX = "https://download.pytorch.org/whl/cu128"
INFO = {"flux2-klein": {"name": "FLUX.2 klein 4B", "gb": 16}, "sd15-lcm": {"name": "Stable Diffusion 1.5 (schnell)", "gb": 3},
        "wan22": {"name": "Wan 2.2 5B", "gb": 35}}
# Keine sexuellen Inhalte: Das gilt für jedes Modell, auch für die ohne eigenen Filter.
BLOCK_RE = re.compile(r"\b(nackt\w*|nude\w*|naked|nsfw|porn\w*|porno\w*|sex|sexy|sexual\w*|sexuell\w*|erotic\w*|erotisch\w*|hentai|"
                      r"topless|undress\w*|ausgezogen\w*|genital\w*|nipple\w*|penis|vagina\w*|lingerie|dessous|fetish\w*|fetisch\w*|"
                      r"loli\w*|shota\w*)\b", re.I)


def blocked(prompt: str) -> bool:
    return bool(BLOCK_RE.search(prompt or ""))


def hardware() -> dict:
    """Grafikkarte und Speicher erkennen (GB)."""
    import psutil

    hw = {"ram": round(psutil.virtual_memory().total / 2**30), "gpu": "", "vram": 0,
          "mac": sys.platform == "darwin" and platform.machine() == "arm64"}
    smi = shutil.which("nvidia-smi")
    if smi:
        try:
            out = subprocess.run([smi, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"], capture_output=True,
                                 text=True, timeout=10, creationflags=NO_WINDOW).stdout.strip().splitlines()
            name, _, mb = out[0].rpartition(",")
            hw.update(gpu=name.strip(), vram=round(int(mb) / 1024))
        except (OSError, ValueError, IndexError, subprocess.SubprocessError) as e:
            log.debug("nvidia-smi: %s", e)
    return hw


def choose(hw: dict) -> dict:
    """Passende Modelle für dieses Gerät. None = geht hier nicht sinnvoll."""
    if hw["vram"] >= 11:
        img, note = "flux2-klein", ""
    elif hw["vram"] >= 4:
        img, note = "sd15-lcm", "Kleineres Modell, weil die Grafikkarte unter 12 GB Speicher hat."
    elif hw["mac"] and hw["ram"] >= 24:
        img, note = "flux2-klein", ""
    elif hw["mac"]:
        img, note = "sd15-lcm", "Kleines Modell, damit dein Mac flüssig bleibt. Schönere Bilder macht der Windows-PC."
    else:
        img, note = None, "Bilder erzeugen braucht eine NVIDIA-Grafikkarte oder einen Mac mit M-Chip."
    vid = "wan22" if hw["vram"] >= 15 and hw["ram"] >= 30 else None
    vnote = "" if vid else "Videos erzeugen braucht eine NVIDIA-Karte mit 16 GB und 32 GB Arbeitsspeicher. " \
                           "Bilder als Video mit Zoom gehen überall."
    return {"image": img, "video": vid, "note": note, "video_note": vnote}


class GenAI:
    def __init__(self, root: Path) -> None:
        self.root = root  # data/studio
        self.env, self.models = root / "env", root / "models"
        self.state = {"busy": "", "progress": 0, "error": ""}
        self._task: asyncio.Task | None = None
        self._hw: dict | None = None

    # ------------------------------------------------------------- Stand
    @property
    def python(self) -> Path:
        return self.env / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")

    def _done_file(self, part: str) -> Path:
        return self.root / f"bereit_{part}"

    def ready(self, part: str) -> bool:
        """part: image | video | cutout"""
        m = choose(self.hw()).get(part) if part != "cutout" else "isnet"
        f = self._done_file(part)
        return bool(m) and self.python.exists() and f.exists() and f.read_text(encoding="utf-8").strip() == m

    def hw(self) -> dict:
        if self._hw is None:
            self._hw = hardware()
        return self._hw

    async def status(self) -> dict:
        hw = await asyncio.to_thread(self.hw)
        c = choose(hw)
        return {**self.state, "hw": hw, "note": c["note"], "video_note": c["video_note"],
                "parts": {p: {"model": INFO[c[p]]["name"], "gb": INFO[c[p]]["gb"] + (0 if self.python.exists() else 6),
                              "ready": self.ready(p)} if c[p] else None for p in ("image", "video")}}

    # -------------------------------------------------------- Einrichtung
    def install(self, part: str) -> None:
        if self._task and not self._task.done():
            raise SkillError("Die Einrichtung läuft schon.")
        model = choose(self.hw()).get(part)
        if not model:
            raise SkillError(choose(self.hw())["video_note" if part == "video" else "note"])
        need = INFO[model]["gb"] + (0 if self.python.exists() else 6) + 5
        self.root.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(self.root).free / 1e9
        if free < need:
            raise SkillError(f"Es sind nur {free:.0f} GB frei, nötig sind etwa {need} GB.")
        self.state = {"busy": "Einrichtung startet", "progress": 0, "error": ""}
        self._task = asyncio.create_task(self._install(part, model))

    def stop_install(self) -> None:
        if self._task:
            self._task.cancel()

    async def _install(self, part: str, model: str) -> None:
        def step(text: str, pct: int) -> None:
            self.state.update(busy=text, progress=pct)
            log.info("Studio-Einrichtung: %s", text)
        try:
            if not self.python.exists() or not self._done_file("pakete").exists():
                step("Eigene Umgebung wird angelegt", 2)
                base = Path(sys.executable)
                if base.name.lower() == "pythonw.exe":
                    base = base.with_name("python.exe")
                await self._cmd([str(base), "-m", "venv", "--clear", str(self.env)])
                step("PyTorch wird geladen (2–3 GB)", 5)
                pip = [str(self.python), "-m", "pip", "install", "--disable-pip-version-check", "--no-input"]
                await self._cmd([*pip, "torch", *(["--index-url", CUDA_INDEX] if self.hw()["vram"] else [])])
                step("Bild-Pakete werden geladen", 25)
                await self._cmd([*pip, *PACKAGES])
                self._done_file("pakete").write_text("ok", encoding="utf-8")
            step(f"{INFO[model]['name']} wird geladen (etwa {INFO[model]['gb']} GB)", 35)
            await self._watch_download(model)
            self._done_file(part).write_text(model, encoding="utf-8")
            if not self._done_file("cutout").exists():
                step("Freisteller wird geladen", 97)
                await self.run({"task": "cutout"}, online=True)
                self._done_file("cutout").write_text("isnet", encoding="utf-8")
            self.state = {"busy": "", "progress": 100, "error": ""}
            log.info("Studio-Einrichtung fertig: %s", INFO[model]["name"])
        except asyncio.CancelledError:
            self.state = {"busy": "", "progress": 0, "error": "Abgebrochen. Beim nächsten Mal geht es dort weiter."}
            raise
        except Exception as e:
            log.warning("Studio-Einrichtung fehlgeschlagen: %s", e)
            self.state = {"busy": "", "progress": 0, "error": str(e)[:300]}

    async def _watch_download(self, model: str) -> None:
        from ..cleanup import size_of

        job = asyncio.create_task(self.run({"task": "download", "model": model}, online=True))
        start, total = await asyncio.to_thread(size_of, self.models), INFO[model]["gb"] * 1e9
        try:
            while not job.done():
                await asyncio.wait({job}, timeout=5)
                got = await asyncio.to_thread(size_of, self.models) - start
                self.state["progress"] = min(95, 35 + int(60 * got / total))
            await job
        finally:
            job.cancel()

    async def _cmd(self, cmd: list[str]) -> None:
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "PIP_TARGET", "PIP_USER")}
        p = await asyncio.create_subprocess_exec(*cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
                                                 creationflags=NO_WINDOW)
        tail: list[str] = []
        try:
            async for line in p.stdout:
                tail = (tail + [line.decode("utf-8", "replace").strip()])[-8:]
            code = await p.wait()
        except asyncio.CancelledError:
            p.kill()
            await p.wait()
            raise
        if code:
            log.warning("Studio-Einrichtung: %s", " | ".join(tail))
            raise SkillError("Installation fehlgeschlagen: " + (tail or ["unbekannter Fehler"])[-1][:250])

    # ------------------------------------------------------------ Erzeugen
    async def run(self, job: dict, progress=None, online: bool = False) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTHON", "DISCORD", "ANTHROPIC")) and k != "VIRTUAL_ENV"}
        env.update(HF_HOME=str(self.models), REMBG_HOME=str(self.models / "rembg"), U2NET_HOME=str(self.models / "rembg"),
                   HF_HUB_DISABLE_TELEMETRY="1", HF_HUB_DISABLE_PROGRESS_BARS="1", PYTORCH_ENABLE_MPS_FALLBACK="1",
                   PYTHONIOENCODING="utf-8")
        if not online:
            env["HF_HUB_OFFLINE"] = "1"
        # -I: Der Ordner coach/skills kommt nicht in den Suchpfad, seine Dateien verdecken also keine Pakete
        with open(self.root / "worker.log", "ab") as err:
            p = await asyncio.create_subprocess_exec(str(self.python), "-I", str(WORKER), stdin=subprocess.PIPE,
                                                     stdout=subprocess.PIPE, stderr=err, env=env, creationflags=NO_WINDOW)
            error, ok = "", False
            try:
                p.stdin.write(json.dumps(job).encode())
                await p.stdin.drain()
                p.stdin.close()
                async for raw in p.stdout:
                    try:
                        d = json.loads(raw)
                    except ValueError:
                        continue
                    error, ok = d.get("error") or error, ok or bool(d.get("ok"))
                    if progress and "progress" in d:
                        progress(d["progress"])
                await p.wait()
            except asyncio.CancelledError:
                p.kill()
                await p.wait()
                raise
        if not ok:
            raise SkillError(error or "Das Bild-Programm ist unerwartet beendet worden (oft zu wenig Speicher). "
                                      "Details stehen in data/studio/worker.log.")

    def _need(self, part: str) -> str:
        m = choose(self.hw()).get(part)
        if not m:
            raise SkillError(choose(self.hw())["video_note" if part == "video" else "note"])
        if not self.ready(part):
            raise SkillError(f"Dafür muss erst „{INFO[m]['name']}“ eingerichtet werden: Tab Studio, Karte "
                             "„Bilder und Videos erzeugen“.")
        return m

    async def image(self, prompt: str, outs: list[Path], fmt: str = "quer", source: Path | None = None, progress=None) -> None:
        if blocked(prompt):
            raise SkillError("Sexuelle Inhalte erzeuge ich nicht.")
        await self.run({"task": "image", "model": self._need("image"), "prompt": prompt[:1500], "format": fmt,
                        "out": [str(o) for o in outs], "seed": random.randrange(2**31),
                        **({"image": str(source)} if source else {})}, progress)

    async def video(self, prompt: str, out: Path, fmt: str = "quer", seconds: float = 3, source: Path | None = None,
                    progress=None) -> None:
        if blocked(prompt):
            raise SkillError("Sexuelle Inhalte erzeuge ich nicht.")
        self._need("video")
        tool("ffmpeg")
        await self.run({"task": "video", "prompt": prompt[:1500], "format": fmt, "seconds": seconds, "out": [str(out)],
                        "seed": random.randrange(2**31), **({"image": str(source)} if source else {})}, progress)

    async def cutout(self, source: Path, out: Path, progress=None) -> None:
        if not self.ready("cutout"):
            raise SkillError("Zum Freistellen muss erst die Bild-KI eingerichtet werden (Tab Studio).")
        await self.run({"task": "cutout", "image": str(source), "out": [str(out)]}, progress)
