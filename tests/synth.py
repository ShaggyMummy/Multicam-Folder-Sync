"""Synthetic media for the tests: a shared 'gig' soundtrack cut into per-camera clips with known offsets."""
from __future__ import annotations

import subprocess
import wave
from pathlib import Path

import numpy as np

SR = 16000


def colored_noise(seconds: float, seed: int, sr: int = SR) -> np.ndarray:
    """Band-limited noise with a slowly varying loudness (a bit like music or speech)."""
    rng = np.random.default_rng(seed)
    n = int(seconds * sr)
    spec = np.fft.rfft(rng.standard_normal(n))
    f = np.fft.rfftfreq(n, 1 / sr)
    spec[(f < 150) | (f > 3500)] = 0
    x = np.fft.irfft(spec, n)
    env = np.fft.irfft(np.fft.rfft(rng.standard_normal(n)) * (np.fft.rfftfreq(n, 1 / sr) < 1.5), n)
    env = 0.6 + 0.4 * env / (np.abs(env).max() + 1e-9)
    x = x * env
    return (x / np.abs(x).max() * 0.6).astype(np.float32)


class Gig:
    """Master soundtrack covering master time [t_min, t_max] seconds."""

    def __init__(self, t_min=-12.0, t_max=125.0, seed=1, loops=()):
        """loops: (source_t, [dest_t, ...], length) copies of one passage (a repeated song / backing loop)."""
        self.t_min = t_min
        self.sig = colored_noise(t_max - t_min, seed)
        for src, dests, length in loops:
            i0 = int((src - t_min) * SR)
            seg = self.sig[i0:i0 + int(length * SR)].copy()
            for d in dests:
                j0 = int((d - t_min) * SR)
                self.sig[j0:j0 + len(seg)] = seg

    def cut(self, t0: float, t1: float, seed: int, gain=1.0, noise=0.15, stretch=0.0) -> np.ndarray:
        """Master audio from t0 to t1 as one camera hears it. stretch=1e-3 simulates a recorder clock running 0.1 % fast
        (the clip then carries more master time than its length)."""
        i0 = int(round((t0 - self.t_min) * SR))
        n = int(round((t1 - t0) * SR))
        rng = np.random.default_rng(seed)
        if stretch:
            idx = i0 + np.arange(n) * (1.0 + stretch)
            base = np.interp(idx, np.arange(len(self.sig)), self.sig).astype(np.float32)
        else:
            base = self.sig[i0:i0 + n]
        x = base * gain + noise * rng.standard_normal(n).astype(np.float32) * 0.3
        # each camera hears a slightly different (filtered) version
        k = np.array([0.25, 0.5, 0.25], dtype=np.float32) if seed % 2 else np.array([-0.2, 1.4, -0.2], dtype=np.float32)
        return np.convolve(x, k, mode="same").astype(np.float32)


def write_clip(path: Path, audio: np.ndarray | None, seconds: float, fps: str = "30000/1001", tc: str | None = None,
               acodec: str = "pcm_s16le", size: str = "128x72") -> None:
    """Tiny test video (+ optional audio) of exactly `seconds`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate={fps}:duration={seconds}"]
    wav = None
    if audio is not None:
        wav = path.with_suffix(".tmp.wav")
        with wave.open(str(wav), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(SR)
            w.writeframes((np.clip(audio, -1, 1) * 32000).astype("<i2").tobytes())
        cmd += ["-i", str(wav), "-c:a", acodec]
    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-t", str(seconds)]
    if tc:
        cmd += ["-timecode", tc]
    cmd.append(str(path))
    subprocess.run(cmd, check=True)
    if wav:
        wav.unlink()
