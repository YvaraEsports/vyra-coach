"""Opus <-> Ton für TeamSpeak. Nutzt PyAV (FFmpeg) – das ist durch faster-whisper schon installiert."""
from __future__ import annotations

import numpy as np

RATE = 48000
FRAME = 960          # 20 ms
FRAME_S = 0.02
HEAR_RATE = 16000    # so will es die Spracherkennung


def encode_file(path, bitrate: int = 48000) -> list[bytes]:
    """Audiodatei (WAV, MP3 …) -> fertige Opus-Pakete zu je 20 ms, Mono."""
    import av

    enc = av.CodecContext.create("libopus", "w")
    enc.sample_rate, enc.layout, enc.format, enc.bit_rate = RATE, "mono", "s16", bitrate
    enc.options = {"application": "voip", "frame_duration": "20"}
    out: list[bytes] = []
    fifo = av.AudioFifo()
    pts = 0

    def push(frame) -> None:
        nonlocal pts
        frame.pts = pts
        pts += frame.samples
        out.extend(bytes(p) for p in enc.encode(frame))

    with av.open(str(path)) as f:
        res = av.AudioResampler(format="s16", layout="mono", rate=RATE)
        for frame in f.decode(audio=0):
            for r in res.resample(frame):
                r.pts = None
                fifo.write(r)
        for r in res.resample(None):
            r.pts = None
            fifo.write(r)
    while (frame := fifo.read(FRAME)) is not None:
        push(frame)
    rest = fifo.read(0, partial=True)
    if rest is not None and rest.samples:  # letztes Stück mit Stille auffüllen
        pcm = np.zeros((1, FRAME), np.int16)
        pcm[0, :rest.samples] = rest.to_ndarray()[0]
        last = av.AudioFrame.from_ndarray(pcm, format="s16", layout="mono")
        last.sample_rate = RATE
        push(last)
    out.extend(bytes(p) for p in enc.encode(None))
    return [p for p in out if p]


class Decoder:
    """Opus-Pakete eines Sprechers -> Mono float32 mit 16 kHz."""

    def __init__(self) -> None:
        import av

        self._av = av
        self._dec = av.CodecContext.create("libopus", "r")
        self._dec.sample_rate, self._dec.layout = RATE, "mono"
        self._res = av.AudioResampler(format="flt", layout="mono", rate=HEAR_RATE)

    def feed(self, opus: bytes) -> np.ndarray:
        got = [r.to_ndarray().reshape(-1) for f in self._dec.decode(self._av.Packet(opus)) for r in self._resample(f)]
        return np.concatenate(got) if got else np.zeros(0, np.float32)

    def _resample(self, frame):
        frame.pts = None
        return self._res.resample(frame)
