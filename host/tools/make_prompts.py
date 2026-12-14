"""Synthesize the short fixed prompts in 小豆's cloud voice (costs one tiny Seeduplex call each).

  uv run python tools/make_prompts.py [--config ../config/xiaodou.yaml] [--only offline ...]

Writes PCM int16 mono 16 kHz with silence trimmed:
  ../firmware/main/wake_ack.pcm               「诶？」 played by the device right after the wake word
  ../firmware/main/offline.pcm                「我还没连上电脑，稍等一下。」 played by the device when woken without a host link
  src/xiaodou_host/assets/thinking.pcm        「我想一下」 played by the host while a tool call takes long
"""

import argparse
import array
import asyncio
from pathlib import Path

from xiaodou_host.cloud.base import CloudEvent
from xiaodou_host.cloud.realtime.session import RealtimeSession
from xiaodou_host.config import load_config

HOST = Path(__file__).resolve().parent.parent
PROMPTS = {
    HOST.parent / "firmware/main/wake_ack.pcm": "诶？",
    HOST.parent / "firmware/main/offline.pcm": "我还没连上电脑，稍等一下。",
    HOST / "src/xiaodou_host/assets/thinking.pcm": "我想一下。",
}
SILENCE = 300  # peak below this counts as silence
MARGIN = 480  # keep 30 ms around the voice
FADE = 160  # 10 ms fade in and out


async def synthesize(config, text: str) -> bytes:
    s = config.settings.get("seeduplex", {})
    cloud = RealtimeSession(config.credentials["speech"]["api_key"], voice=s.get("voice", ""), tools={})
    await cloud.start()
    pcm = bytearray()

    async def collect():
        async for item in cloud.receive():
            if isinstance(item, bytes):
                pcm.extend(item)
            elif isinstance(item, CloudEvent) and item.kind == "closed":
                return

    reader = asyncio.create_task(collect())
    ok = await cloud.announce(text)
    await cloud.close()
    await asyncio.wait_for(reader, 10)
    if not ok:
        raise RuntimeError(f"announce failed for {text!r}")
    return bytes(pcm)


def trim(pcm: bytes) -> bytes:
    x = array.array("h", pcm)
    voiced = [i for i, v in enumerate(x) if abs(v) >= SILENCE]
    start, end = max(voiced[0] - MARGIN, 0), min(voiced[-1] + MARGIN, len(x))
    y = x[start:end]
    for i in range(min(FADE, len(y))):
        y[i] = y[i] * i // FADE
        y[-1 - i] = y[-1 - i] * i // FADE
    return y.tobytes()


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(HOST.parent / "config/xiaodou.yaml"))
    ap.add_argument("--only", nargs="+", metavar="NAME", help="file names without .pcm, e.g. offline")
    args = ap.parse_args()
    config = load_config(Path(args.config))
    for path, text in PROMPTS.items():
        if args.only and path.stem not in args.only:
            continue
        pcm = trim(await synthesize(config, text))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(pcm)
        print(f"{path.relative_to(HOST.parent)}: {text} {len(pcm) // 32} ms")


if __name__ == "__main__":
    asyncio.run(main())
