"""Streaming 24 kHz -> 16 kHz resampler. Keeps filter history and phase across chunks,
so the device's AEC reference stays continuous."""

import numpy as np

IN_RATE, OUT_RATE = 24000, 16000
STEP = IN_RATE / OUT_RATE  # 1.5 input samples per output sample
TAPS = 31


def _lowpass(taps: int, cutoff_hz: float, rate: int) -> np.ndarray:
    n = np.arange(taps) - (taps - 1) / 2
    h = np.sinc(2 * cutoff_hz / rate * n) * np.hamming(taps)
    return h / h.sum()


class Resampler24to16:
    def __init__(self) -> None:
        self.h = _lowpass(TAPS, 7000, IN_RATE)
        self.hist = np.zeros(TAPS - 1)
        self.pos = 0.0  # next output position, in filtered-sample index
        self.filtered_tail = np.zeros(0)

    def process(self, pcm: bytes) -> bytes:
        x = np.frombuffer(pcm[: len(pcm) - len(pcm) % 2], dtype="<i2").astype(np.float64)
        if x.size == 0:
            return b""
        buf = np.concatenate([self.hist, x])
        self.hist = buf[-(TAPS - 1):]
        y = np.concatenate([self.filtered_tail, np.convolve(buf, self.h, mode="valid")])
        n_out = int(np.floor((y.size - 1 - self.pos) / STEP)) + 1 if y.size - 1 >= self.pos else 0
        t = self.pos + STEP * np.arange(n_out)
        i = np.floor(t).astype(int)
        frac = t - i
        out = y[i] * (1 - frac) + y[np.minimum(i + 1, y.size - 1)] * frac
        nxt = self.pos + STEP * n_out
        keep = int(np.floor(nxt))
        self.filtered_tail = y[keep:]
        self.pos = nxt - keep
        return np.clip(np.round(out), -32768, 32767).astype("<i2").tobytes()
