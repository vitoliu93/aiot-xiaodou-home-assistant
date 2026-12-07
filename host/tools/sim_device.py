"""Simulate a device with the computer headset. Speaks docs/protocol.md to the host.

Usage: uv run --extra sim python tools/sim_device.py ws://127.0.0.1:8765/device
Use a headset: there is no AEC here.
"""

import asyncio
import sys

import websockets


async def main(url: str) -> None:
    async with websockets.connect(url) as ws:
        await ws.send('{"type":"hello","device_id":"sim","fw_version":"sim"}')
        await ws.send('{"type":"session.start","trigger":"button"}')
        raise NotImplementedError("POC-3: stream mic PCM, play downlink")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "ws://127.0.0.1:8765/device"))
