"""One device connection: drives SessionMachine, bridges device audio and cloud audio."""

import array
import asyncio
import logging
import time
import uuid
from collections.abc import Callable

from ..cloud import CloudEvent, CloudSession
from ..gateway import protocol
from .state import Event, SessionMachine, State

log = logging.getLogger(__name__)

DOWNLINK_LEAD_S = 0.2  # how far downlink audio may run ahead of device playback
DOWNLINK_TAIL_WAIT_S = 0.06  # a short last frame goes out after this long without more audio
VOICE_PEAK = 500  # int16 peak; frames below this count as silence for the idle timer


def is_voiced(pcm: bytes) -> bool:
    samples = array.array("h", pcm[: len(pcm) - len(pcm) % 2])
    return bool(samples) and max(map(abs, samples)) >= VOICE_PEAK


class DeviceSession:
    def __init__(self, ws, cloud_factory: Callable[[], CloudSession], idle_timeout_s: float, desk=None) -> None:
        self.ws = ws
        self.cloud_factory = cloud_factory
        self.idle_timeout_s = idle_timeout_s
        self.machine = SessionMachine()
        self.cloud: CloudSession | None = None
        self.last_activity = 0.0  # end of the last voiced audio, in device playback time
        self.play_until = 0.0
        self._tasks: list[asyncio.Task] = []
        self.downlink = bytearray()  # cloud audio waiting to be paced out to the device
        self.downlink_ready = asyncio.Event()
        self.desk = desk  # tasks.FrontDesk: announces finished tasks

    @property
    def state(self) -> State:
        return self.machine.state

    async def on_control(self, msg: dict) -> None:
        t = msg["type"]
        if t == "ping":
            await self.ws.send(protocol.encode("pong", ts=msg.get("ts")))
        elif t == "session.start" and self.state is State.IDLE:
            await self._start()
        elif t == "session.end" and self.state is State.ACTIVE:
            await self._end("user", notify=False)
        elif t == "interrupt" and self.state is State.ACTIVE and self.cloud:
            log.info("interrupt from device")
            self._flush_downlink()
            await self.cloud.interrupt()

    async def on_audio(self, pcm: bytes) -> None:
        if self.state is State.ACTIVE and self.cloud:
            await self.cloud.send_audio(pcm)

    async def _start(self) -> None:
        self.machine.fire(Event.START)
        self.cloud = self.cloud_factory()
        try:
            await self.cloud.start()
        except Exception:
            log.exception("cloud start failed")
            await self._end("error", notify=True)
            return
        self.last_activity = self.play_until = time.monotonic()
        self.downlink.clear()
        self._tasks = [asyncio.create_task(self._pump_down()), asyncio.create_task(self._pace_down()),
                       asyncio.create_task(self._watch_idle())]
        await self.ws.send(protocol.encode("session.started", session_id=uuid.uuid4().hex))
        log.info("session started")
        if self.desk:
            self.desk.sessions.add(self)
            self._tasks.append(asyncio.create_task(self.desk.announce_pending(self)))

    async def _pump_down(self) -> None:
        assert self.cloud
        async for item in self.cloud.receive():
            if isinstance(item, CloudEvent):
                if item.kind == "interrupted":
                    log.info("interrupt from cloud (user barged in)")
                    self._flush_downlink()
                    await self.ws.send(protocol.encode("interrupt"))
                elif item.kind == "closed" and self.state is State.ACTIVE:
                    asyncio.create_task(self._end("error", notify=True))
                    return
                continue
            self.downlink.extend(item)
            self.downlink_ready.set()

    def _flush_downlink(self) -> None:
        self.downlink.clear()
        self.play_until = time.monotonic()

    async def _pace_down(self) -> None:
        """Send downlink audio at playback speed, at most DOWNLINK_LEAD_S ahead of the device's playback."""
        while True:
            if len(self.downlink) < protocol.FRAME_BYTES:
                self.downlink_ready.clear()
                try:
                    await asyncio.wait_for(self.downlink_ready.wait(), DOWNLINK_TAIL_WAIT_S if self.downlink else None)
                    continue
                except asyncio.TimeoutError:
                    pass  # end of a reply: send the short tail
            ahead = self.play_until - time.monotonic()
            if ahead > DOWNLINK_LEAD_S:
                await asyncio.sleep(ahead - DOWNLINK_LEAD_S)
                continue
            frame = bytes(self.downlink[: protocol.FRAME_BYTES])
            del self.downlink[: len(frame)]
            now = time.monotonic()
            self.play_until = max(now, self.play_until) + len(frame) / 32000
            if is_voiced(frame):
                self.last_activity = self.play_until
            await self.ws.send(frame)

    async def _watch_idle(self) -> None:
        while self.state is State.ACTIVE:
            remaining = self.last_activity + self.idle_timeout_s - time.monotonic()
            if remaining <= 0:
                await self._end("idle", notify=True, event=Event.IDLE_TIMEOUT)
                return
            await asyncio.sleep(min(remaining, 1.0))

    async def _end(self, reason: str, notify: bool, event: Event | None = None) -> None:
        if self.state is not State.ACTIVE:
            return
        self.machine.fire(event or (Event.ERROR if reason == "error" else Event.END))
        if self.desk:
            self.desk.sessions.discard(self)
        current = asyncio.current_task()
        for task in self._tasks:
            if task is not current:
                task.cancel()
        self._tasks = []
        if self.cloud:
            try:
                await self.cloud.close()
            except Exception:
                log.exception("cloud close failed")
            self.cloud = None
        log.info("session ended: %s", reason)
        if notify:
            try:
                await self.ws.send(protocol.encode("session.end", reason=reason))
            except Exception:
                pass
        self.machine.fire(Event.CLOSED)

    async def announce(self, text: str) -> bool:
        if self.state is not State.ACTIVE or not self.cloud:
            return False
        try:
            ok = await self.cloud.announce(text)
        except Exception:
            log.exception("announce failed")
            return False
        if ok:
            self.last_activity = max(self.last_activity, time.monotonic())
        return ok

    async def shutdown(self) -> None:
        await self._end("error", notify=False)
