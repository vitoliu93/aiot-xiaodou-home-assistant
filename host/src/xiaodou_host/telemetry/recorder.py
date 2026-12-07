"""Per-session audio: up.wav (what the device sent, after AEC) and down.wav (what the device was told to play).

Both files follow wall-clock time from the session start, with silence filling the gaps, so they line up.
"""

import shutil
import time
import wave
from datetime import date, datetime, timedelta
from pathlib import Path

RATE = 16000
GAP_FILL_SAMPLES = RATE // 100  # gaps under 10 ms are network jitter, not silence


class TimedWav:
    def __init__(self, path: Path, t0: float) -> None:
        self.w = wave.open(str(path), "wb")
        self.w.setnchannels(1)
        self.w.setsampwidth(2)
        self.w.setframerate(RATE)
        self.t0 = t0
        self.written = 0

    def write(self, pcm: bytes, at: float | None = None) -> None:
        """at: monotonic time the audio starts playing (or was captured); default now."""
        at = time.monotonic() if at is None else at
        gap = int((at - self.t0) * RATE) - self.written
        if gap > GAP_FILL_SAMPLES:
            self.w.writeframes(bytes(gap * 2))
            self.written += gap
        self.w.writeframes(pcm)
        self.written += len(pcm) // 2

    def close(self) -> None:
        self.w.close()


class SessionRecorder:
    def __init__(self, root: Path, session_id: str) -> None:
        self.dir = root / date.today().isoformat() / session_id
        self.dir.mkdir(parents=True, exist_ok=True)
        t0 = time.monotonic()
        self.up = TimedWav(self.dir / "up.wav", t0)
        self.down = TimedWav(self.dir / "down.wav", t0)

    def close(self) -> None:
        self.up.close()
        self.down.close()


def purge(root: Path, keep_days: int, today: date | None = None) -> list[Path]:
    """Delete day folders older than keep_days. Returns what was deleted."""
    cutoff = (today or date.today()) - timedelta(days=keep_days)
    removed = []
    if not root.exists():
        return removed
    for d in root.iterdir():
        try:
            day = datetime.strptime(d.name, "%Y-%m-%d").date()
        except ValueError:
            continue
        if d.is_dir() and day < cutoff:
            shutil.rmtree(d)
            removed.append(d)
    return removed
