"""Simulate a device with the computer mic and speaker. Speaks docs/protocol.md to the host.

  uv run --extra sim python tools/sim_device.py [url]           # mic + speaker, use a headset (no AEC)
  uv run python tools/sim_device.py [url] --silent              # no audio devices, sends silence

Enter: interrupt.  Ctrl-C: end session and quit.
"""

import argparse
import asyncio
import json
import sys

import websockets

RATE = 16000
FRAME = RATE * 20 // 1000  # samples per 20 ms


async def run(url: str, silent: bool) -> None:
    loop = asyncio.get_running_loop()
    up: asyncio.Queue[bytes] = asyncio.Queue()
    play = bytearray()

    if not silent:
        import sounddevice as sd

        def on_mic(indata, frames, t, status):
            loop.call_soon_threadsafe(up.put_nowait, bytes(indata))

        def on_spk(outdata, frames, t, status):
            n = min(len(outdata), len(play))
            outdata[:n] = play[:n]
            outdata[n:] = b"\0" * (len(outdata) - n)
            del play[:n]

        streams = [
            sd.RawInputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=FRAME, callback=on_mic),
            sd.RawOutputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=FRAME, callback=on_spk),
        ]
        for s in streams:
            s.start()

    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"type": "hello", "device_id": "sim", "fw_version": "sim"}))
        await ws.send(json.dumps({"type": "session.start", "trigger": "button"}))
        active = asyncio.Event()

        async def uplink():
            await active.wait()
            while True:
                if silent:
                    await asyncio.sleep(0.02)
                    frame = bytes(FRAME * 2)
                else:
                    frame = await up.get()
                await ws.send(frame)

        async def keyboard():
            while True:
                if not await loop.run_in_executor(None, sys.stdin.readline):
                    return
                play.clear()
                await ws.send(json.dumps({"type": "interrupt"}))
                print("[interrupt]")

        tasks = [asyncio.create_task(uplink()), asyncio.create_task(keyboard())]
        try:
            async for frame in ws:
                if isinstance(frame, bytes):
                    play.extend(frame)
                    continue
                msg = json.loads(frame)
                print("[host]", msg)
                if msg["type"] == "session.started":
                    active.set()
                elif msg["type"] == "interrupt":
                    play.clear()
                elif msg["type"] == "session.end":
                    break
        except asyncio.CancelledError:
            await ws.send(json.dumps({"type": "session.end", "reason": "user"}))
        finally:
            for t in tasks:
                t.cancel()


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("url", nargs="?", default="ws://127.0.0.1:8765/device")
    p.add_argument("--silent", action="store_true")
    args = p.parse_args()
    try:
        asyncio.run(run(args.url, args.silent))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
