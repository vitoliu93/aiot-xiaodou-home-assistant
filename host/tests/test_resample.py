import numpy as np

from xiaodou_host.audio.resample import Resampler24to16


def sine(freq, n, rate=24000, amp=8000):
    return (amp * np.sin(2 * np.pi * freq * np.arange(n) / rate)).astype("<i2").tobytes()


def test_length_ratio():
    out = Resampler24to16().process(sine(440, 24000))
    assert abs(len(out) // 2 - 16000) <= 2


def test_chunking_is_continuous():
    data = sine(1000, 24000)
    whole = np.frombuffer(Resampler24to16().process(data), "<i2")
    r = Resampler24to16()
    rng = np.random.default_rng(0)
    parts, i = [], 0
    while i < len(data):
        n = int(rng.integers(1, 400)) * 2
        parts.append(r.process(data[i:i + n]))
        i += n
    chunked = np.frombuffer(b"".join(parts), "<i2")
    m = min(len(whole), len(chunked))
    assert abs(len(whole) - len(chunked)) <= 1
    assert np.max(np.abs(whole[:m].astype(int) - chunked[:m].astype(int))) <= 1


def test_frequency_preserved():
    out = np.frombuffer(Resampler24to16().process(sine(1000, 24000)), "<i2").astype(float)
    spec = np.abs(np.fft.rfft(out[1000:9000]))
    peak_hz = np.argmax(spec) * 16000 / 8000
    assert abs(peak_hz - 1000) <= 4
