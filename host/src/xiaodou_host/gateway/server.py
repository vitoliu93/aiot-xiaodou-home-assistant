import asyncio
import logging

import websockets

from ..config import Config
from . import protocol

log = logging.getLogger(__name__)


async def handle(ws) -> None:
    async for frame in ws:
        if isinstance(frame, bytes):
            continue  # TODO(POC-4): 上行 PCM 交给会话
        msg = protocol.decode(frame)
        log.info("device -> %s", msg["type"])
        if msg["type"] == "ping":
            await ws.send(protocol.encode("pong", ts=msg.get("ts")))


async def serve(config: Config) -> None:
    async with websockets.serve(handle, config.gateway.host, config.gateway.port):
        log.info("gateway on ws://%s:%d/device", config.gateway.host, config.gateway.port)
        await asyncio.Future()
