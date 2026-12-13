import asyncio
import logging
from collections.abc import Callable
from pathlib import Path

import websockets

from ..cloud import CloudSession, create_session
from ..config import Config
from ..session.controller import MAX_LISTEN_S, DeviceSession
from . import protocol

log = logging.getLogger(__name__)


def make_handler(cloud_factory: Callable[[], CloudSession], idle_timeout_s: float, desk=None,
                 audio_root: Path | None = None, volume: int | None = None, max_listen_s: float = MAX_LISTEN_S):
    async def handle(ws) -> None:
        session = DeviceSession(ws, cloud_factory, idle_timeout_s, desk, audio_root, volume, max_listen_s)
        if desk:
            desk.devices.add(session)
        try:
            async for frame in ws:
                if isinstance(frame, bytes):
                    await session.on_audio(frame)
                    continue
                try:
                    msg = protocol.decode(frame)
                except ValueError as e:
                    await ws.send(protocol.encode("error", code="bad_message", message=str(e)))
                    continue
                await session.on_control(msg)
        except websockets.ConnectionClosed:
            pass
        finally:
            if desk:
                desk.devices.discard(session)
            await session.shutdown()

    return handle


async def serve(config: Config, ready: asyncio.Event | None = None, desk=None, audio_root: Path | None = None) -> None:
    tools = desk.tools() if desk else None
    volume = config.settings.get("device", {}).get("volume")
    if volume is not None:
        volume = max(0, min(100, int(volume)))
    tape = desk.tape if desk else None
    handler = make_handler(lambda: create_session(config, tools, tape), config.session.idle_timeout_s, desk, audio_root,
                           volume, config.session.max_listen_s)
    async with websockets.serve(handler, config.gateway.host, config.gateway.port):
        log.info("gateway on ws://%s:%d/device", config.gateway.host, config.gateway.port)
        if ready:
            ready.set()
        await asyncio.Future()
