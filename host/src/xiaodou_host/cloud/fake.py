"""Loopback cloud for tests and sim_device: plays back what it hears, after a delay."""

import asyncio
from collections.abc import AsyncIterator

from .base import Activity, CloudEvent


class FakeCloudSession:
    def __init__(self, delay_s: float = 0.0) -> None:
        self.delay_s = delay_s
        self.started = False
        self.announced: list[str] = []
        self.interrupts = 0
        self.act = Activity()  # tests set it to play a talking user or a running tool
        self._out: asyncio.Queue[bytes | CloudEvent] = asyncio.Queue()

    async def start(self) -> None:
        self.started = True

    async def send_audio(self, pcm: bytes) -> None:
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        await self._out.put(pcm)

    async def receive(self) -> AsyncIterator[bytes | CloudEvent]:
        while True:
            item = await self._out.get()
            yield item
            if isinstance(item, CloudEvent) and item.kind == "closed":
                return

    async def announce(self, text: str) -> bool:
        self.announced.append(text)
        return True

    def activity(self) -> Activity:
        return self.act

    async def interrupt(self) -> None:
        self.interrupts += 1
        while not self._out.empty():
            self._out.get_nowait()

    async def close(self) -> None:
        await self._out.put(CloudEvent("closed"))
