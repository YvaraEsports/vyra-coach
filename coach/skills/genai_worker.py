"""Eigener Prozess, der Bilder/Videos erzeugt. Läuft in data/studio/env, damit PyTorch und die großen Modelle weder die
App noch die Stimme stören und der Grafikspeicher danach sofort wieder frei ist.

Eingabe: ein JSON-Auftrag über stdin. Ausgabe: JSON-Zeilen {"progress":…}, {"note":…}, {"ok":true} oder {"error":…}.
"""
import gc
import json
import sys

MODELS = {
    "flux2-klein": {"repo": "black-forest-labs/FLUX.2-klein-4B", "variant": None},
    "sd15-lcm": {"repo": "stable-diffusion-v1-5/stable-diffusion-v1-5", "variant": "fp16",
                 "lora": "latent-consistency/lcm-lora-sdv1-5"},
    "wan22": {"repo": "Wan-AI/Wan2.2-TI2V-5B-Diffusers", "variant": None},
}
SIZES = {"flux2-klein": {"quer": (1280, 720), "hoch": (720, 1280), "quadrat": (1024, 1024)},
         "sd15-lcm": {"quer": (768, 448), "hoch": (448, 768), "quadrat": (512, 512)},
         "wan22": {"quer": (832, 480), "hoch": (480, 832), "quadrat": (640, 640)}}
OUT = sys.stdout


def say(**kw):
    OUT.write(json.dumps(kw) + "\n")
    OUT.flush()


def steps_cb(total, lo=10, hi=95):
    def cb(pipe, step, t, kwargs):
        say(progress=int(lo + (hi - lo) * min(1, (step + 1) / total)))
        return kwargs
    return cb


def fit(size, multiple, max_pixels):
    w, h = size
    k = min(1.0, (max_pixels / (w * h)) ** 0.5)
    return max(multiple, int(w * k) // multiple * multiple), max(multiple, int(h * k) // multiple * multiple)


def download(job):
    from diffusers import DiffusionPipeline

    m = MODELS[job["model"]]
    kw = {"variant": m["variant"], "use_safetensors": True} if m["variant"] else {}
    DiffusionPipeline.download(m["repo"], **kw)
    if m.get("lora"):
        from huggingface_hub import hf_hub_download

        hf_hub_download(m["lora"], "pytorch_lora_weights.safetensors")


def device_dtype():
    import torch

    if torch.cuda.is_available():
        return "cuda", torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
    if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
        return "mps", torch.float16
    return "cpu", torch.float32


def place(pipe, dev):
    if dev == "cuda":
        pipe.enable_model_cpu_offload()  # nur der Teil, der gerade rechnet, liegt im Grafikspeicher
    else:
        pipe.to(dev)
        if hasattr(pipe, "enable_attention_slicing"):
            pipe.enable_attention_slicing()
    return pipe


def image(job):
    import torch
    from PIL import Image, ImageOps

    dev, dtype = device_dtype()
    name, src = job["model"], None
    if job.get("image"):
        src = ImageOps.exif_transpose(Image.open(job["image"])).convert("RGB")
    size = SIZES[name][job.get("format") or "quer"]
    gens = [torch.Generator("cpu").manual_seed(int(job["seed"]) + i) for i in range(len(job["out"]))]
    m = MODELS[name]
    say(progress=2, note="Modell wird geladen")
    if name == "flux2-klein":
        from diffusers import Flux2KleinPipeline

        pipe = place(Flux2KleinPipeline.from_pretrained(m["repo"], torch_dtype=torch.bfloat16 if dev != "cpu" else dtype), dev)
        kw = {"num_inference_steps": 4, "guidance_scale": 1.0}
        if src is not None:
            size = fit(src.size, 16, 1024 * 1024)
            kw["image"] = src.resize(size, Image.Resampling.LANCZOS)
        kw.update(width=size[0], height=size[1])
        total = 4
    else:
        from diffusers import AutoPipelineForImage2Image, AutoPipelineForText2Image, LCMScheduler

        cls = AutoPipelineForImage2Image if src is not None else AutoPipelineForText2Image
        pipe = cls.from_pretrained(m["repo"], torch_dtype=dtype, variant="fp16",
                                   use_safetensors=True)
        pipe.scheduler = LCMScheduler.from_config(pipe.scheduler.config)
        pipe.load_lora_weights(m["lora"])
        pipe.fuse_lora()
        pipe = place(pipe, dev)
        kw = {"num_inference_steps": 6, "guidance_scale": 1.5}
        total = 6
        if src is not None:
            size = fit(src.size, 8, 640 * 640)
            kw.update(image=src.resize(size, Image.Resampling.LANCZOS), strength=0.6, num_inference_steps=10)
        else:
            kw.update(width=size[0], height=size[1])
    n = len(job["out"])
    for i, out in enumerate(job["out"]):
        lo, hi = 10 + 88 * i / n, 10 + 88 * (i + 1) / n
        res = pipe(prompt=job["prompt"], generator=gens[i], callback_on_step_end=steps_cb(total, lo, hi), **kw)
        if (getattr(res, "nsfw_content_detected", None) or [False])[0]:
            raise RuntimeError("Der Inhaltsfilter hat das Bild gesperrt. Formuliere die Beschreibung bitte anders.")
        res.images[0].save(out)
        gc.collect()


def video(job):
    import torch
    from PIL import Image, ImageOps

    from diffusers import AutoencoderKLWan, WanImageToVideoPipeline, WanPipeline
    from diffusers.utils import export_to_video

    dev, dtype = device_dtype()
    if dev != "cuda":
        raise RuntimeError("Videos erzeugen geht nur mit einer NVIDIA-Grafikkarte.")
    repo = MODELS["wan22"]["repo"]
    w, h = SIZES["wan22"][job.get("format") or "quer"]
    frames = min(121, max(25, int(float(job.get("seconds") or 3) * 24) // 4 * 4 + 1))
    kw = {}
    say(progress=2, note="Modell wird geladen")
    vae = AutoencoderKLWan.from_pretrained(repo, subfolder="vae", torch_dtype=torch.float32)
    cls = WanImageToVideoPipeline if job.get("image") else WanPipeline
    if job.get("image"):
        src = ImageOps.exif_transpose(Image.open(job["image"])).convert("RGB")
        w, h = fit(src.size, 32, 832 * 480)
        kw["image"] = src.resize((w, h), Image.Resampling.LANCZOS)
    pipe = cls.from_pretrained(repo, vae=vae, torch_dtype=dtype)
    pipe.enable_model_cpu_offload()
    if hasattr(pipe.vae, "enable_tiling"):
        pipe.vae.enable_tiling()
    steps = 30
    res = pipe(prompt=job["prompt"], negative_prompt="blurry, distorted, low quality, watermark, text, jpeg artifacts, static",
               width=w, height=h, num_frames=frames, num_inference_steps=steps, guidance_scale=5.0,
               generator=torch.Generator("cpu").manual_seed(int(job["seed"])), callback_on_step_end=steps_cb(steps, 8, 92), **kw)
    export_to_video(res.frames[0], job["out"][0], fps=24)


def cutout(job):
    from PIL import Image, ImageOps
    from rembg import new_session, remove

    # isnet: freie Lizenz. Das Standard-Modell von rembg (bria) wäre für Teams mit Einnahmen kostenpflichtig.
    ses = new_session("isnet-general-use")
    if job.get("out"):
        remove(ImageOps.exif_transpose(Image.open(job["image"])).convert("RGB"), session=ses).save(job["out"][0])


def main():
    global OUT
    OUT = sys.stdout
    sys.stdout = sys.stderr  # Bibliotheken dürfen das Protokoll nicht stören
    job = json.loads(sys.stdin.read())
    try:
        {"download": download, "image": image, "video": video, "cutout": cutout}[job["task"]](job)
        say(ok=True, progress=100)
    except Exception as e:
        import traceback

        traceback.print_exc()
        msg = f"{type(e).__name__}: {e}"
        if "out of memory" in msg.lower():
            msg = "Der Grafikspeicher reicht gerade nicht. Schließ Spiele und andere große Programme und versuch es noch einmal."
        say(error=msg[:400])
        sys.exit(1)


if __name__ == "__main__":
    main()
