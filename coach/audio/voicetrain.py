"""Stimme richtig anlernen: Aufnahmen sammeln, Datensatz bauen und XTTS auf eine Stimme feintunen.

Alles bleibt auf dem eigenen PC: Aufnahmen liegen in data/voices/training/<stimme>/, das trainierte Modell in
data/voices/trained/<stimme>/. Nichts davon wird hochgeladen (Netzwerk-Sperre, siehe safety.py), und
„Alles löschen“ entfernt Aufnahmen, Datensatz und Modell vollständig.

Ablauf:
1. Aufnahmen: Absätze vorlesen, frei reden oder eigene (auch lange) Clips hochladen -> raw/*.wav (22,05 kHz mono)
2. Sofort besser: alle Aufnahmen fließen in die Stimmprobe ein (Stimm-Merkmale aus mehreren Clips gemittelt)
3. Training: Clips an Pausen in Stücke <= 11 s schneiden, mit der Spracherkennung beschriften (ljspeech-Format),
   dann das GPT-Teil von XTTS ein paar Epochen auf genau diese Stimme trainieren (eigener Prozess, Grafikkarte).
   Start von Hand: python -m coach.audio.voicetrain train <stimme>
"""
from __future__ import annotations

import json
import logging
import math
import shutil
import subprocess
import sys
import time
import wave
from pathlib import Path
from typing import Callable

import numpy as np

from .tts import CUSTOM_DIR, VOICES_DIR, slug_voice

log = logging.getLogger(__name__)

TRAIN_DIR = VOICES_DIR / "training"
TRAINED_DIR = VOICES_DIR / "trained"
SR = 22050
MAX_SEG_S = 11.0          # XTTS-Training nimmt höchstens ~11,6 s pro Stück
MIN_SEG_S = 1.2
MIN_TRAIN_S = 5 * 60      # darunter lohnt sich Training nicht
GOOD_TRAIN_S = 10 * 60
PARA_SIZE = 6             # Sätze pro Vorlese-Absatz (~30-40 s)


# ---------------------------------------------------------------- Texte
def paragraphs(lang: str) -> list[str]:
    from .voicetrain_texts import READ_DE, READ_EN

    src = READ_EN if lang == "en" else READ_DE
    return [" ".join(src[i:i + PARA_SIZE]) for i in range(0, len(src), PARA_SIZE)]


def free_prompts(lang: str) -> list[str]:
    from .voicetrain_texts import FREE_DE, FREE_EN

    return FREE_EN if lang == "en" else FREE_DE


# ---------------------------------------------------------------- Audio-Helfer
def decode_any(raw: bytes, rate: int = SR) -> np.ndarray:
    """Beliebige Audio-/Videodatei (webm, ogg, mp3, m4a, wav, mp4 …) -> mono float32 über ffmpeg."""
    out = subprocess.run(["ffmpeg", "-v", "quiet", "-i", "pipe:0", "-vn", "-f", "f32le", "-ac", "1", "-ar", str(rate), "pipe:1"],
                         input=raw, capture_output=True, check=True).stdout
    return np.frombuffer(out, dtype=np.float32).copy()


def read_wav(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path)) as wf:
        rate = wf.getframerate()
        data = np.frombuffer(wf.readframes(wf.getnframes()), dtype="<i2").astype(np.float32) / 32768.0
        if wf.getnchannels() > 1:
            data = data.reshape(-1, wf.getnchannels()).mean(axis=1)
    return data, rate


def write_wav(path: Path, audio: np.ndarray, rate: int = SR) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm = (np.clip(audio, -1, 1) * 32767).astype("<i2")
    tmp = path.with_suffix(".tmp")
    with wave.open(str(tmp), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm.tobytes())
    tmp.replace(path)


def _frame_rms(audio: np.ndarray, rate: int, frame_s: float = 0.02) -> tuple[np.ndarray, int]:
    win = max(1, int(rate * frame_s))
    n = len(audio) // win
    if not n:
        return np.zeros(0, dtype=np.float32), win
    return np.sqrt(np.mean(audio[: n * win].reshape(n, win) ** 2, axis=1)), win


def clean(audio: np.ndarray, rate: int = SR) -> np.ndarray:
    """Stille vorn/hinten weg, Lautstärke angleichen (Spitze -1 dB)."""
    audio = np.nan_to_num(np.asarray(audio, dtype=np.float32))
    rms, win = _frame_rms(audio, rate)
    if len(rms):
        thr = max(1e-4, float(np.percentile(rms, 95)) * 0.05)
        voiced = np.where(rms > thr)[0]
        if len(voiced):
            audio = audio[max(0, voiced[0] - 10) * win: min(len(rms), voiced[-1] + 15) * win]
    peak = float(np.max(np.abs(audio))) if len(audio) else 0.0
    return audio / peak * 0.89 if peak > 1e-4 else audio


def speech_seconds(audio: np.ndarray, rate: int = SR) -> float:
    rms, win = _frame_rms(audio, rate)
    if not len(rms):
        return 0.0
    thr = max(0.01, float(np.percentile(rms, 95)) * 0.08)
    return float(np.sum(rms > thr)) * win / rate


def split_segments(audio: np.ndarray, rate: int = SR, max_s: float = MAX_SEG_S, min_s: float = MIN_SEG_S) -> list[np.ndarray]:
    """An Sprechpausen in Stücke von höchstens max_s schneiden (für das Training)."""
    rms, win = _frame_rms(audio, rate)
    if not len(rms):
        return []
    thr = max(1e-3, float(np.percentile(rms, 90)) * 0.1)
    quiet = rms < thr
    max_f, min_f = int(max_s * rate / win), int(min_s * rate / win)
    segs, start, i, n = [], None, 0, len(rms)
    while i < n:
        if start is None:
            if not quiet[i]:
                start = max(0, i - 5)
            i += 1
            continue
        # Pause von >= 0,3 s oder Maximallänge erreicht -> schneiden
        j = i
        while j < n and quiet[j]:
            j += 1
        gap = j - i
        if (gap >= 15 and i - start >= min_f) or j >= n:
            segs.append((start, min(n, i + 5)))
            start = None
            i = j
            continue
        if j - start > max_f:  # zu lang ohne Pause: an der leisesten Stelle im hinteren Teil schneiden
            lo = start + max(min_f, max_f // 2)
            hi = start + max_f
            cut = lo + int(np.argmin(rms[lo:hi])) if hi > lo else hi
            segs.append((start, cut))
            start = cut
            i = cut + 1
            continue
        i = j if gap else i + 1
    out = []
    for a, b in segs:
        piece = audio[a * win: b * win]
        if min_s * rate <= len(piece) <= (max_s + 0.6) * rate:
            out.append(piece)
    return out


def _resample(audio: np.ndarray, src: int, dst: int) -> np.ndarray:
    if src == dst or not len(audio):
        return audio
    n = int(len(audio) * dst / src)
    return np.interp(np.linspace(0, len(audio) - 1, n), np.arange(len(audio)), audio).astype(np.float32)


# ---------------------------------------------------------------- Datensatz einer Stimme
class VoiceData:
    def __init__(self, name: str) -> None:
        self.name = (name or "").strip() or "stimme"
        self.slug = slug_voice(self.name)
        self.dir = TRAIN_DIR / self.slug
        self.raw = self.dir / "raw"
        self.trained = TRAINED_DIR / self.slug

    # --- Metadaten
    @property
    def meta_file(self) -> Path:
        return self.dir / "clips.json"

    def meta(self) -> dict:
        try:
            return json.loads(self.meta_file.read_text(encoding="utf-8"))
        except Exception:
            return {"name": self.name, "clips": {}}

    def _save(self, meta: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.meta_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.meta_file)

    # --- Aufnahmen
    def add(self, cid: str, audio: np.ndarray, lang: str, source: str, prompt: str = "") -> float:
        cid = slug_voice(cid)[:60] or f"clip{int(time.time())}"
        audio = clean(audio, SR)
        secs = speech_seconds(audio, SR)
        if secs < 1.0:
            raise ValueError("Aufnahme ist (fast) stumm – bitte Mikrofon prüfen")
        write_wav(self.raw / f"{cid}.wav", audio)
        meta = self.meta()
        meta["name"] = self.name
        meta.setdefault("clips", {})[cid] = {"seconds": round(len(audio) / SR, 1), "speech": round(secs, 1),
                                             "lang": lang if lang in ("de", "en") else "auto", "source": source,
                                             "prompt": prompt[:200], "ts": time.time()}
        self._save(meta)
        self.ensure_custom_wav()
        return secs

    def remove(self, cid: str) -> None:
        meta = self.meta()
        if meta.get("clips", {}).pop(cid, None) is not None:
            (self.raw / f"{cid}.wav").unlink(missing_ok=True)
            self._save(meta)

    def clips(self) -> dict:
        return self.meta().get("clips", {})

    def seconds(self) -> float:
        return float(sum(c.get("speech", c.get("seconds", 0)) for c in self.clips().values()))

    def summary(self) -> dict:
        clips = self.clips()
        by_lang: dict[str, float] = {}
        for c in clips.values():
            by_lang[c["lang"]] = by_lang.get(c["lang"], 0) + c.get("speech", 0)
        return {"name": self.name, "slug": self.slug, "seconds": round(self.seconds(), 1), "by_lang": by_lang,
                "clips": [{"id": k, **v} for k, v in sorted(clips.items(), key=lambda kv: kv[1].get("ts", 0))],
                "trained": self.is_trained(), "trained_info": self.trained_info(), "status": self.status(),
                "min_s": MIN_TRAIN_S, "good_s": GOOD_TRAIN_S}

    # --- Sofort-Verbesserung: mehrere Clips als Stimmprobe
    def reference_files(self, limit: int = 10) -> list[Path]:
        """Bis zu `limit` Aufnahmen, abwechselnd frei gesprochen / vorgelesen / hochgeladen (mehr Stimmlage)."""
        groups: dict[str, list[Path]] = {}
        for cid, c in sorted(self.clips().items(), key=lambda kv: -kv[1].get("speech", 0)):
            p = self.raw / f"{cid}.wav"
            if p.exists():
                groups.setdefault(c.get("source", "read"), []).append(p)
        out: list[Path] = []
        while len(out) < limit and any(groups.values()):
            for k in ("free", "upload", "read"):
                if groups.get(k) and len(out) < limit:
                    out.append(groups[k].pop(0))
        return out

    def ensure_custom_wav(self) -> None:
        """Gibt es noch keine eigene Stimme mit diesem Namen, aus den Aufnahmen eine Stimmprobe (30 s) bauen."""
        target = CUSTOM_DIR / f"{self.slug}.wav"
        meta = self.meta()
        if target.exists() and not meta.get("made_custom"):
            return
        parts, total = [], 0
        for p in self.reference_files(6):
            a, r = read_wav(p)
            a = _resample(a, r, SR)
            parts.append(a)
            parts.append(np.zeros(int(0.3 * SR), dtype=np.float32))
            total += len(a)
            if total > 30 * SR:
                break
        if not parts:
            return
        write_wav(target, np.concatenate(parts)[: 30 * SR])
        if not meta.get("made_custom"):
            meta["made_custom"] = True
            self._save(meta)

    # --- Training
    @property
    def status_file(self) -> Path:
        return self.dir / "train_status.json"

    def status(self) -> dict:
        try:
            st = json.loads(self.status_file.read_text(encoding="utf-8"))
        except Exception:
            return {"state": "idle"}
        if st.get("state") in ("running", "preparing") and time.time() - st.get("updated", 0) > 900:
            st["state"], st["message"] = "error", "Training reagiert nicht mehr (abgestürzt?)"
        return st

    def set_status(self, **kw) -> None:
        st = self.status() if self.status_file.exists() else {}
        st.update(kw, updated=time.time())
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.status_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.status_file)

    def is_trained(self) -> bool:
        return (self.trained / "model.pth").exists() and (self.trained / "config.json").exists()

    def trained_info(self) -> dict:
        try:
            return json.loads((self.trained / "info.json").read_text(encoding="utf-8"))
        except Exception:
            return {}

    def prepare_dataset(self, transcribe: Callable[[np.ndarray, str | None], tuple[str, str]]) -> dict:
        """Clips in Stücke schneiden und beschriften -> dataset/wavs + metadata_<lang>.csv (ljspeech-Format)."""
        ds = self.dir / "dataset"
        if ds.exists():
            shutil.rmtree(ds)
        (ds / "wavs").mkdir(parents=True)
        rows: dict[str, list[str]] = {"de": [], "en": []}
        clips = self.clips()
        for k, (cid, c) in enumerate(clips.items()):
            p = self.raw / f"{cid}.wav"
            if not p.exists():
                continue
            audio, rate = read_wav(p)
            audio = _resample(audio, rate, SR)
            for n, seg in enumerate(split_segments(audio, SR)):
                forced = c["lang"] if c["lang"] in ("de", "en") else None
                try:
                    text, lang = transcribe(_resample(seg, SR, 16000), forced)
                except Exception as e:
                    log.debug("Beschriften fehlgeschlagen: %s", e)
                    continue
                text = " ".join((text or "").replace("|", " ").split())
                lang = forced or (lang if lang in ("de", "en") else "de")
                if len(text) < 3 or len(text) > 190:
                    continue
                sid = f"{cid}_{n:03d}"
                write_wav(ds / "wavs" / f"{sid}.wav", seg)
                rows[lang].append(f"{sid}|{text}|{text}")
            self.set_status(state="preparing", message=f"bereitet Aufnahmen vor ({k + 1}/{len(clips)})",
                            progress=0.1 * (k + 1) / max(1, len(clips)))
        counts = {}
        for lang, lines in rows.items():
            if lines:
                (ds / f"metadata_{lang}.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
                counts[lang] = len(lines)
        return counts

    def delete_all(self) -> None:
        """Alles zu dieser Stimme löschen: Aufnahmen, Datensatz, trainiertes Modell (und die daraus gebaute Stimmprobe)."""
        made = self.meta().get("made_custom")
        for d in (self.dir, self.trained):
            if d.exists():
                shutil.rmtree(d, ignore_errors=True)
        if made:
            (CUSTOM_DIR / f"{self.slug}.wav").unlink(missing_ok=True)


def trained_model_dir(voice: str) -> Path | None:
    """Für „custom:<name>“: Ordner des feingetunten Modells, falls vorhanden."""
    if not voice.startswith("custom:"):
        return None
    vd = VoiceData(voice[7:])
    return vd.trained if vd.is_trained() else None


# ---------------------------------------------------------------- Training (eigener Prozess)
HF_BASE = "https://huggingface.co/coqui/XTTS-v2/resolve/main/"


def _ensure_file(base: Path, name: str) -> Path:
    for d in (base, TRAINED_DIR / "_base"):
        if (d / name).exists():
            return d / name
    import urllib.request

    dst = TRAINED_DIR / "_base" / name
    dst.parent.mkdir(parents=True, exist_ok=True)
    log.info("Lade %s für das Training (einmalig) …", name)
    tmp = dst.with_suffix(".part")
    with urllib.request.urlopen(HF_BASE + name, timeout=120) as r, open(tmp, "wb") as f:
        shutil.copyfileobj(r, f)
    tmp.replace(dst)
    return dst


def run_training(slug: str, epochs: int | None = None, batch: int = 2) -> None:
    vd = VoiceData(slug)
    vd.set_status(state="running", message="startet Training …", progress=0.1, started=time.time())
    try:
        import torch

        if not torch.cuda.is_available():
            raise RuntimeError("Keine Nvidia-Grafikkarte mit CUDA gefunden – Training auf der CPU würde Tage dauern")
        from trainer import Trainer, TrainerArgs
        from TTS.config.shared_configs import BaseDatasetConfig
        from TTS.tts.datasets import load_tts_samples
        from TTS.tts.layers.xtts.trainer.gpt_trainer import GPTArgs, GPTTrainer, GPTTrainerConfig
        try:
            from TTS.tts.configs.xtts_config import XttsAudioConfig
        except ImportError:  # ältere coqui-tts-Versionen
            from TTS.tts.layers.xtts.trainer.gpt_trainer import XttsAudioConfig

        from .tts import xtts_model_dir

        base = xtts_model_dir()
        ds = vd.dir / "dataset"
        sets = [BaseDatasetConfig(formatter="ljspeech", dataset_name=f"{slug}_{lang}", path=str(ds),
                                  meta_file_train=f"metadata_{lang}.csv", language=lang)
                for lang in ("de", "en") if (ds / f"metadata_{lang}.csv").exists()]
        if not sets:
            raise RuntimeError("Keine beschrifteten Aufnahmen gefunden")
        dvae = _ensure_file(base, "dvae.pth")
        mel = _ensure_file(base, "mel_stats.pth")
        out = vd.dir / "run"
        if out.exists():
            shutil.rmtree(out, ignore_errors=True)
        model_args = GPTArgs(
            max_conditioning_length=132300, min_conditioning_length=66150, debug_loading_failures=False,
            max_wav_length=255995, max_text_length=200, mel_norm_file=str(mel), dvae_checkpoint=str(dvae),
            xtts_checkpoint=str(base / "model.pth"), tokenizer_file=str(base / "vocab.json"),
            gpt_num_audio_tokens=1026, gpt_start_audio_token=1024, gpt_stop_audio_token=1025,
            gpt_use_masking_gt_prompt_approach=True, gpt_use_perceiver_resampler=True)
        audio_cfg = XttsAudioConfig(sample_rate=22050, dvae_sample_rate=22050, output_sample_rate=24000)
        n = sum(len((ds / f"metadata_{c.language}.csv").read_text(encoding="utf-8").splitlines()) for c in sets)
        if n < 20:
            raise RuntimeError(f"Zu wenig verwertbare Aufnahmen ({n} Stücke) – bitte mehr aufnehmen")
        epochs = epochs or (12 if n < 150 else 8 if n < 400 else 5)
        total = max(1, epochs * math.ceil(n * 0.9 / batch))
        config = GPTTrainerConfig(datasets=sets,
            output_path=str(out), model_args=model_args, run_name="yvara_voice", project_name="yvara",
            run_description="Yvara AI Stimme", dashboard_logger="tensorboard", logger_uri=None, audio=audio_cfg,
            batch_size=batch, batch_group_size=48, eval_batch_size=batch, num_loader_workers=0, eval_split_max_size=64,
            print_step=25, plot_step=1000, log_model_step=100000, save_step=100000, save_n_checkpoints=1,
            save_checkpoints=True, print_eval=False, epochs=epochs, optimizer="AdamW", optimizer_wd_only_on_weights=True,
            optimizer_params={"betas": [0.9, 0.96], "eps": 1e-8, "weight_decay": 1e-2}, lr=5e-06,
            lr_scheduler="MultiStepLR", lr_scheduler_params={"milestones": [900000], "gamma": 0.5, "last_epoch": -1},
            test_sentences=[])
        model = GPTTrainer(config)
        try:  # coqui-tts >= 0.28: Datensätze stehen in der Config
            train, evals = load_tts_samples(config, eval_split=True, eval_split_max_size=64, eval_split_size=0.1)
        except (TypeError, AttributeError):  # ältere Versionen: Liste der Datensätze
            train, evals = load_tts_samples(sets, eval_split=True, eval_split_max_size=64, eval_split_size=0.1)

        def on_step(tr) -> None:
            done = getattr(tr, "total_steps_done", 0)
            if done % 10 == 0:
                vd.set_status(state="running", progress=round(0.1 + 0.85 * min(1.0, done / total), 3),
                              message=f"trainiert … Epoche {getattr(tr, 'epochs_done', 0) + 1}/{epochs}, Schritt {done}/{total}")
        args = TrainerArgs(restore_path=None, skip_train_epoch=False, start_with_eval=False, grad_accum_steps=1)
        extra: dict = {}
        try:  # kein Tensorboard nötig (sonst fehlt evtl. ein Paket)
            from trainer.logging import DummyLogger

            extra["dashboard_logger"] = DummyLogger()
        except ImportError:
            subprocess.run([sys.executable, "-m", "pip", "install", "-q", "tensorboard"], check=False)
        try:
            tr = Trainer(args, config, output_path=str(out), model=model, train_samples=train, eval_samples=evals,
                         callbacks={"on_train_step_end": on_step}, **extra)
        except TypeError:
            tr = Trainer(args, config, output_path=str(out), model=model, train_samples=train, eval_samples=evals, **extra)
        vd.set_status(message=f"trainiert … {n} Stücke, {epochs} Epochen")
        tr.fit()
        vd.set_status(message="speichert die Stimme …", progress=0.97)
        export(vd, base, Path(tr.output_path), n, epochs)
        shutil.rmtree(out, ignore_errors=True)
        vd.set_status(state="done", message="fertig – die Stimme klingt jetzt nach dir", progress=1.0)
    except Exception as e:
        log.exception("Stimmen-Training fehlgeschlagen")
        vd.set_status(state="error", message=f"Fehler: {e}")
        raise


def export(vd: VoiceData, base: Path, run_dir: Path, samples: int = 0, epochs: int = 0) -> None:
    """Trainer-Checkpoint -> schlankes XTTS-Modell (ohne Optimizer und DVAE) zum Sprechen."""
    import torch

    cands = sorted(run_dir.rglob("best_model*.pth")) or sorted(run_dir.rglob("checkpoint_*.pth"),
                                                                key=lambda p: p.stat().st_mtime)
    if not cands:
        raise RuntimeError("Kein Trainings-Ergebnis gefunden")
    ckpt = torch.load(str(cands[-1]), map_location="cpu", weights_only=False)
    ckpt.pop("optimizer", None)
    ckpt.pop("scaler", None)
    state = ckpt.get("model", ckpt)
    for k in [k for k in state if "dvae" in k]:
        del state[k]
    tmp = vd.trained.with_name(vd.trained.name + ".new")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    torch.save(ckpt, str(tmp / "model.pth"))
    for f in ("config.json", "vocab.json", "speakers_xtts.pth"):
        if (base / f).exists():
            shutil.copy2(base / f, tmp / f)
    (tmp / "info.json").write_text(json.dumps({"trained": time.time(), "samples": samples, "epochs": epochs,
                                               "seconds": round(vd.seconds())}), encoding="utf-8")
    if vd.trained.exists():
        shutil.rmtree(vd.trained)
    tmp.replace(vd.trained)


def start_process(slug: str, root: Path) -> subprocess.Popen:
    """Training als eigenen Prozess starten (Yvara AI bleibt bedienbar)."""
    vd = VoiceData(slug)
    logf = open(vd.dir / "train.log", "w", encoding="utf-8")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.Popen([sys.executable, "-m", "coach.audio.voicetrain", "train", slug], cwd=str(root),
                            stdout=logf, stderr=subprocess.STDOUT, creationflags=flags)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if len(sys.argv) >= 3 and sys.argv[1] == "train":
        run_training(sys.argv[2])
    else:
        print("Benutzung: python -m coach.audio.voicetrain train <stimme>")
