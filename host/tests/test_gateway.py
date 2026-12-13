import asyncio
import json
import time

import pytest
import websockets

from xiaodou_host.cloud.base import CloudEvent
from xiaodou_host.cloud.fake import FakeCloudSession
from xiaodou_host.gateway.protocol import FRAME_BYTES
from xiaodou_host.gateway.server import make_handler


@pytest.fixture
async def gateway():
    clouds: list[FakeCloudSession] = []

    def factory():
        clouds.append(FakeCloudSession())
        return clouds[-1]

    async def start(idle_timeout_s=30.0, desk=None, volume=None, max_listen_s=120.0):
        server = await websockets.serve(make_handler(factory, idle_timeout_s, desk, volume=volume,
                                                     max_listen_s=max_listen_s), "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        servers.append(server)
        return f"ws://127.0.0.1:{port}/device", clouds

    servers = []
    yield start
    for s in servers:
        s.close()
        await s.wait_closed()


async def recv_json(ws):
    while True:
        frame = await asyncio.wait_for(ws.recv(), 2)
        if isinstance(frame, str):
            return json.loads(frame)


async def test_full_session(gateway):
    url, clouds = await gateway()
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"type": "hello", "device_id": "t", "fw_version": "0"}))
        await ws.send(json.dumps({"type": "session.start", "trigger": "button"}))
        assert (await recv_json(ws))["type"] == "session.started"

        frame = bytes(range(256)) * 2 + bytes(FRAME_BYTES - 512)
        await ws.send(frame)
        assert await asyncio.wait_for(ws.recv(), 2) == frame

        await ws.send(json.dumps({"type": "interrupt"}))
        await ws.send(json.dumps({"type": "ping", "ts": 7}))
        assert await recv_json(ws) == {"type": "pong", "ts": 7}
        assert clouds[0].interrupts == 1

        await ws.send(json.dumps({"type": "session.end", "reason": "user"}))
        await ws.send(json.dumps({"type": "session.start", "trigger": "wake"}))
        assert (await recv_json(ws))["type"] == "session.started"
        assert len(clouds) == 2


async def test_audio_before_session_is_dropped(gateway):
    url, clouds = await gateway()
    async with websockets.connect(url) as ws:
        await ws.send(bytes(FRAME_BYTES))
        await ws.send(json.dumps({"type": "ping", "ts": 1}))
        assert await recv_json(ws) == {"type": "pong", "ts": 1}
    assert clouds == []


async def test_idle_timeout(gateway):
    url, _ = await gateway(idle_timeout_s=0.2)
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"type": "session.start", "trigger": "button"}))
        assert (await recv_json(ws))["type"] == "session.started"
        assert await recv_json(ws) == {"type": "session.end", "reason": "idle"}


async def test_idle_timeout_with_silent_downlink(gateway):
    url, _ = await gateway(idle_timeout_s=0.3)
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"type": "session.start", "trigger": "button"}))
        assert (await recv_json(ws))["type"] == "session.started"

        async def feed():
            while True:
                await ws.send(bytes(FRAME_BYTES))
                await asyncio.sleep(0.02)

        task = asyncio.create_task(feed())
        try:
            assert await recv_json(ws) == {"type": "session.end", "reason": "idle"}
        finally:
            task.cancel()


def test_is_voiced():
    from array import array
    from xiaodou_host.session.controller import is_voiced
    assert not is_voiced(bytes(FRAME_BYTES))
    assert is_voiced(array("h", [0, 3000, -2000]).tobytes())


async def test_idle_waits_for_playback(gateway):
    """A burst of 1 s voiced audio must keep the session alive until it has played."""
    url, clouds = await gateway(idle_timeout_s=0.3)
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"type": "session.start", "trigger": "button"}))
        assert (await recv_json(ws))["type"] == "session.started"
        loud = (b"\x00\x10" * 16000)  # 1 s at 16 kHz, peak 4096
        t0 = asyncio.get_running_loop().time()
        await clouds[0]._out.put(loud)
        assert await recv_json(ws) == {"type": "session.end", "reason": "idle"}
        assert asyncio.get_running_loop().time() - t0 >= 1.25


async def test_cloud_interrupt_and_close_reach_device(gateway):
    url, clouds = await gateway()
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"type": "session.start", "trigger": "button"}))
        assert (await recv_json(ws))["type"] == "session.started"
        await clouds[0]._out.put(CloudEvent("text", "北京晴。"))
        assert await recv_json(ws) == {"type": "reply.text", "text": "北京晴。"}
        await clouds[0]._out.put(CloudEvent("interrupted"))
        assert await recv_json(ws) == {"type": "interrupt"}
        await clouds[0]._out.put(CloudEvent("closed"))
        assert await recv_json(ws) == {"type": "session.end", "reason": "error"}


async def test_bad_message(gateway):
    url, _ = await gateway()
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"type": "nope"}))
        assert (await recv_json(ws))["code"] == "bad_message"


async def test_pending_results_announced_on_session_start(gateway, tmp_path):
    from xiaodou_host.tasks.frontdesk import FrontDesk
    from xiaodou_host.tasks.runner import Runner
    from xiaodou_host.tasks.store import TaskStore

    store = TaskStore(tmp_path / "t.db")
    desk = FrontDesk(store, Runner(store, tmp_path / "w", lambda t: None), "k", "m")
    t = store.add("查 HN 新闻")
    store.finish(t.id, "整理好了。", None)
    url, clouds = await gateway(desk=desk)
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"type": "session.start", "trigger": "button"}))
        assert (await recv_json(ws))["type"] == "session.started"
        for _ in range(20):
            if clouds[0].announced:
                break
            await asyncio.sleep(0.05)
        assert "整理好了" in clouds[0].announced[0]
        assert store.unannounced() == [] and len(desk.sessions) == 1
        await ws.send(json.dumps({"type": "session.end", "reason": "user"}))
        await asyncio.sleep(0.1)
        assert desk.sessions == set()


async def recv_audio(ws, until_s):
    frames, times = [], []
    loop = asyncio.get_running_loop()
    end = loop.time() + until_s
    while loop.time() < end:
        try:
            f = await asyncio.wait_for(ws.recv(), max(0.01, end - loop.time()))
        except asyncio.TimeoutError:
            break
        if isinstance(f, bytes):
            frames.append(f)
            times.append(loop.time())
    return frames, times


async def test_downlink_paced_at_playback_speed(gateway):
    url, _ = await gateway()
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"type": "session.start", "trigger": "button"}))
        assert (await recv_json(ws))["type"] == "session.started"
        reply = (b"\x10\x27" * 16000) + bytes(100)  # 1 s of loud audio plus a short tail, arriving at once
        await ws.send(reply)
        frames, times = await recv_audio(ws, 1.5)
        assert b"".join(frames) == reply
        assert all(len(f) == FRAME_BYTES for f in frames[:-1]) and len(frames[-1]) == 100
        assert times[-1] - times[0] >= 0.7  # 1 s of audio, at most 0.2 s ahead


async def test_interrupt_drops_queued_downlink(gateway):
    url, _ = await gateway()
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"type": "session.start", "trigger": "button"}))
        assert (await recv_json(ws))["type"] == "session.started"
        await ws.send(b"\x10\x27" * 32000)  # 2 s
        before, _ = await recv_audio(ws, 0.3)
        await ws.send(json.dumps({"type": "interrupt"}))
        after, _ = await recv_audio(ws, 0.5)
        assert len(before) >= 10 and len(after) <= 3


async def test_request_session_only_when_idle():
    from xiaodou_host.session.controller import DeviceSession
    from xiaodou_host.session.state import Event

    class WS:
        sent = []

        async def send(self, m):
            self.sent.append(m)
    s = DeviceSession(WS(), lambda: None, 30)
    assert await s.request_session("push")
    assert json.loads(WS.sent[-1]) == {"type": "session.request", "reason": "push"}
    s.machine.fire(Event.START)
    assert not await s.request_session("push")


async def test_volume_sent_after_hello(gateway):
    url, _ = await gateway(volume=85)
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"type": "hello", "device_id": "t", "fw_version": "0"}))
        assert await recv_json(ws) == {"type": "volume", "level": 85}


async def test_no_volume_without_config(gateway):
    url, _ = await gateway()
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"type": "hello", "device_id": "t", "fw_version": "0"}))
        await ws.send(json.dumps({"type": "ping", "ts": 1}))
        assert await recv_json(ws) == {"type": "pong", "ts": 1}


async def test_user_and_thinking_text_reach_device(gateway):
    url, clouds = await gateway()
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"type": "session.start", "trigger": "wake", "ack": True}))
        assert (await recv_json(ws))["type"] == "session.started"
        await clouds[0]._out.put(CloudEvent("text", "北京天气", role="user"))
        assert await recv_json(ws) == {"type": "reply.text", "text": "北京天气", "role": "user"}
        await clouds[0]._out.put(CloudEvent("text", "…", role="thinking"))
        assert await recv_json(ws) == {"type": "reply.text", "text": "…", "role": "thinking"}
        await clouds[0]._out.put(CloudEvent("text", "", role="thinking"))
        assert await recv_json(ws) == {"type": "reply.text", "text": "", "role": "thinking"}


class Sink:
    def __init__(self):
        self.rows = []

    def write(self, ts, session_id, kind, data):
        self.rows.append((kind, data))

    def ends(self):
        return [d for k, d in self.rows if k == "session.end"]


@pytest.fixture
def sink():
    from xiaodou_host import telemetry
    s = Sink()
    telemetry.set_sink(s)
    yield s
    telemetry.set_sink(None)


async def start_session(ws):
    await ws.send(json.dumps({"type": "session.start", "trigger": "button"}))
    assert (await recv_json(ws))["type"] == "session.started"


async def talk(act, seconds):
    """Play a user talking: the cloud sends partial text every 0.1 s."""
    act.user_talking = True
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        act.user_last = time.monotonic()
        await asyncio.sleep(0.1)


async def test_user_talking_keeps_session_open(gateway, sink):
    """The user talks longer than idle_timeout_s: the session stays; once they stop, 小豆 gets idle_timeout_s."""
    url, clouds = await gateway(idle_timeout_s=0.3)
    loop = asyncio.get_running_loop()
    async with websockets.connect(url) as ws:
        await start_session(ws)
        talker = asyncio.create_task(talk(clouds[0].act, 1.0))
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(ws.recv(), 1.0)
        await talker
        clouds[0].act.user_talking = False
        clouds[0].act.user_last = time.monotonic()
        t0 = loop.time()
        assert await recv_json(ws) == {"type": "session.end", "reason": "idle"}
        assert loop.time() - t0 >= 0.25
    held = [d for k, d in sink.rows if k == "session.idle_held"]
    assert held and held[0]["user_talking"] is True
    end = sink.ends()[0]
    assert end["cap"] is False and end["user_talking"] is False
    assert end["last_voice_ago_s"] >= 1.3 and end["last_user_ago_s"] < 0.5


async def test_start_without_end_does_not_hold(gateway, sink):
    """A false start the cloud never closes holds the session only idle_timeout_s past the start."""
    url, clouds = await gateway(idle_timeout_s=0.3)
    loop = asyncio.get_running_loop()
    async with websockets.connect(url) as ws:
        await start_session(ws)
        await asyncio.sleep(0.15)
        clouds[0].act.user_talking = True
        clouds[0].act.user_last = time.monotonic()
        t0 = loop.time()
        assert await recv_json(ws) == {"type": "session.end", "reason": "idle"}
        assert 0.25 <= loop.time() - t0 < 0.6
    assert sink.ends()[0]["user_talking"] is True and sink.ends()[0]["cap"] is False


async def test_both_quiet_ends_after_idle_timeout(gateway, sink):
    url, _ = await gateway(idle_timeout_s=0.3)
    loop = asyncio.get_running_loop()
    async with websockets.connect(url) as ws:
        t0 = loop.time()
        await start_session(ws)
        assert await recv_json(ws) == {"type": "session.end", "reason": "idle"}
        assert 0.25 <= loop.time() - t0 < 1.0
    end = sink.ends()[0]
    assert end["cap"] is False and end["last_user_ago_s"] is None


async def test_running_tool_keeps_session_open(gateway):
    url, clouds = await gateway(idle_timeout_s=0.3)
    async with websockets.connect(url) as ws:
        await start_session(ws)
        clouds[0].act.tools_running = 1
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(ws.recv(), 0.8)
        clouds[0].act.tools_running = 0
        clouds[0].act.tools_last = time.monotonic()
        assert await recv_json(ws) == {"type": "session.end", "reason": "idle"}


async def test_endless_noise_ends_at_cap(gateway, sink):
    """The cloud keeps hearing speech (a TV) and 小豆 never answers: the session ends after max_listen_s."""
    url, clouds = await gateway(idle_timeout_s=0.3, max_listen_s=1.0)
    loop = asyncio.get_running_loop()
    async with websockets.connect(url) as ws:
        t0 = loop.time()
        await start_session(ws)
        talker = asyncio.create_task(talk(clouds[0].act, 5.0))
        assert await asyncio.wait_for(recv_json(ws), 3) == {"type": "session.end", "reason": "idle"}
        talker.cancel()
        assert 0.95 <= loop.time() - t0 < 1.6
    end = sink.ends()[0]
    assert end["cap"] is True and end["user_talking"] is True
