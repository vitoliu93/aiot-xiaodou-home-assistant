"""Talk to Seeduplex with a synthesized utterance, no hardware needed. Uses real cloud calls.

  uv run python tools/converse_file.py "北京今天天气怎么样" [--out /tmp/xiaodou_reply.wav]

Speech comes from macOS `say`; the reply audio (16 kHz) is saved to --out.
"""

import argparse
import asyncio
import logging
import subprocess
import tempfile
import time
import wave
from pathlib import Path

from xiaodou_host.cloud.realtime.session import RealtimeSession
from xiaodou_host.config import load_config
from xiaodou_host.app import build_desk

FRAME = 640  # 20 ms @ 16 kHz int16


def synth(text: str) -> bytes:
    with tempfile.TemporaryDirectory() as d:
        aiff, wav_path = Path(d) / "q.aiff", Path(d) / "q.wav"
        subprocess.run(["say", "-v", "Tingting", "-o", str(aiff), text], check=True)
        subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", str(aiff), str(wav_path)], check=True)
        with wave.open(str(wav_path)) as w:
            return w.readframes(w.getnframes())


def wav_slice(spec: str) -> bytes:
    """path[:start:end] in seconds; the file must be 16 kHz mono int16, like a session up.wav."""
    path, *rng = spec.split(":")
    with wave.open(path) as w:
        pcm = w.readframes(w.getnframes())
    if rng:
        a, b = (int(float(x) * 32000) & ~1 for x in rng)
        pcm = pcm[a:b]
    return pcm


async def main(text: str, out: Path, config_path: Path, wait_s: float, barge: str, barge_at: float, data_dir: str,
               barge_wav: str = "", barge_cancel: bool = False) -> None:
    config = load_config(config_path)
    config.settings.setdefault("tasks", {})["data_dir"] = data_dir
    desk = build_desk(config)
    runner = asyncio.create_task(desk.runner.loop())
    t0 = time.monotonic()
    log = lambda kind, s: print(f"[{time.monotonic() - t0:5.2f}s] {kind}: {s}")
    s = RealtimeSession(config.credentials["speech"]["api_key"], voice=config.settings.get("seeduplex", {}).get("voice", ""), on_event=lambda kind, data: log(kind, data), tools=desk.tools(), tape=desk.tape, history_turns=int(config.settings.get("tape", {}).get("front_turns", 5)))
    await s.start()
    log("session", s.session_id)

    speech = synth(text)
    stream = bytes(FRAME * 25) + speech + bytes(int(16000 * 2 * wait_s))
    reply = bytearray()
    first_audio = None

    async def collect():
        nonlocal first_audio
        async for item in s.receive():
            if isinstance(item, bytes):
                if first_audio is None:
                    first_audio = time.monotonic() - t0
                    log("audio", "first reply audio")
                reply.extend(item)
            else:
                log("event", item.kind)

    task = asyncio.create_task(collect())
    speech_end = (FRAME * 25 + len(speech)) / 32000
    barge_pcm = wav_slice(barge_wav) if barge_wav else synth(barge) if barge else b""
    barge = barge or barge_wav
    start = time.monotonic()
    sent, i = 0, 0
    while i < len(stream):
        if barge_pcm and first_audio is not None and time.monotonic() - t0 >= first_audio + barge_at:
            log("barge", barge)
            if barge_cancel:
                await s.interrupt()
                log("barge", "sent response.cancel first, as a device-side interrupt does")
            stream = stream[:i] + barge_pcm + stream[i:]
            barge_pcm = b""
        await s.send_audio(stream[i:i + FRAME])
        i += FRAME
        sent += FRAME
        delay = start + sent / 32000 - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
    await s.close()
    await asyncio.wait_for(task, 5)
    runner.cancel()
    for t in desk.store.recent(3):
        print(f"task {t.id} {t.status}: {t.request}")
    with wave.open(str(out), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(bytes(reply))
    lat = f"{first_audio - speech_end:.2f}s after speech end" if first_audio else "none"
    print(f"reply audio: {len(reply) / 32000:.1f}s -> {out}; first audio {lat}; stale deltas dropped: {s.dropped_deltas}")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("text")
    p.add_argument("--out", type=Path, default=Path("/tmp/xiaodou_reply.wav"))
    p.add_argument("--config", type=Path, default=Path("../config/xiaodou.yaml"))
    p.add_argument("--wait", type=float, default=10.0, help="seconds of silence streamed after the question")
    p.add_argument("--barge", default="", help="second utterance injected while the model is talking")
    p.add_argument("--barge-wav", default="", help="path[:start:end]: inject recorded audio instead of --barge")
    p.add_argument("--barge-cancel", action="store_true", help="cancel the reply before the barge audio, like a device-side interrupt")
    p.add_argument("--barge-at", type=float, default=1.5, help="seconds after first reply audio")
    p.add_argument("--data-dir", default="/tmp/xiaodou-converse", help="task store for this run (not the real one)")
    p.add_argument("-v", action="store_true", help="log every server event")
    a = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.v else logging.WARNING, format="%(name)s %(message)s")
    logging.getLogger("websockets").setLevel(logging.WARNING)
    logging.getLogger("xiaodou_host.tasks").setLevel(logging.INFO)
    asyncio.run(main(a.text, a.out, a.config, a.wait, a.barge, a.barge_at, a.data_dir, a.barge_wav, a.barge_cancel))
