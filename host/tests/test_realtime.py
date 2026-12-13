import asyncio
import base64
import json

import numpy as np
import pytest
import websockets

from xiaodou_host.cloud.base import CloudEvent
from xiaodou_host.cloud.realtime.session import RealtimeSession
from xiaodou_host.skills import REGISTRY, Skill
from xiaodou_host.skills.registry import register


class FakeDuplex:
    """Minimal Seeduplex server: speaks back on audio, supports cancel, tools, close."""

    def __init__(self):
        self.received: list[dict] = []
        self.api_key = None
        self.answer_commits = True

    async def handler(self, ws):
        self.api_key = ws.request.headers.get("X-Api-Key")
        async for raw in ws:
            msg = json.loads(raw)
            self.received.append(msg)
            t = msg["type"]
            if t == "session.create":
                await ws.send(json.dumps({"type": "session.created", "session": {"id": "s1"}}))
            elif t == "input_audio_buffer.append" and sum(m["type"] == t for m in self.received) == 1:
                pcm24 = (np.ones(2400) * 1000).astype("<i2").tobytes()
                await ws.send(json.dumps({"type": "response.output_audio.started"}))
                await ws.send(json.dumps({"type": "response.output_audio.delta", "delta": base64.b64encode(pcm24).decode()}))
            elif t == "speech_text_buffer.commit" and self.answer_commits:
                await ws.send(json.dumps({"type": "response.output_audio.started", "response_id": "ann"}))
                await ws.send(json.dumps({"type": "response.output_audio.done", "response_id": "ann"}))
            elif t == "response.cancel":
                await ws.send(json.dumps({"type": "response.canceled"}))
            elif t == "session.close":
                await ws.send(json.dumps({"type": "session.closed"}))


@pytest.fixture
async def duplex():
    fake = FakeDuplex()
    server = await websockets.serve(fake.handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    yield fake, f"ws://127.0.0.1:{port}"
    server.close()
    await server.wait_closed()


@pytest.fixture
def echo_skill():
    async def run(text: str):
        return {"echo": text}
    register(Skill("echo", "echo", {"type": "object"}, run))
    yield
    REGISTRY.pop("echo")


async def next_item(it):
    return await asyncio.wait_for(it.__anext__(), 2)


async def test_session_audio_cancel_close(duplex):
    fake, url = duplex
    s = RealtimeSession("key", endpoint=url)
    await s.start()
    assert fake.api_key == "key"
    create = fake.received[0]["session"]
    assert create["model"] == "1.2.6.1"
    assert create["audio"]["input"]["format"] == {"type": "pcm", "rate": 16000}
    assert "get_current_weather" in {t["name"] for t in create["tools"]}
    assert "现在是" in create["instructions"]
    assert all(t["type"] == "function" and "parameters" in t for t in create["tools"])

    await s.send_audio(bytes(640))
    it = s.receive()
    pcm16 = await next_item(it)
    assert isinstance(pcm16, bytes) and 1500 <= len(pcm16) // 2 <= 1700  # 2400 @24k -> ~1600 @16k

    await s.interrupt()
    await asyncio.sleep(0.1)
    assert any(m["type"] == "response.cancel" for m in fake.received)

    await s.close()
    assert fake.received[-1]["type"] == "session.close"


async def test_barge_in_after_generation_done(duplex):
    """Audio arrives faster than real time: the device may still be playing after output_audio.done."""
    fake, url = duplex
    s = RealtimeSession("key", endpoint=url)
    await s.start()
    pcm24 = base64.b64encode(bytes(24000 * 2 * 3)).decode()  # 3 s of audio, delivered at once
    await s._handle({"type": "response.output_audio.started", "response_id": "r1"})
    await s._handle({"type": "response.output_audio.delta", "response_id": "r1", "delta": pcm24})
    await s._handle({"type": "response.output_audio.done", "response_id": "r1"})
    assert s.speaking
    await s._handle({"type": "conversation.item.input_audio_transcription.started"})
    items = []
    while not s._out.empty():
        items.append(s._out.get_nowait())
    assert items == [CloudEvent("interrupted")]  # queued audio dropped, interrupt signalled
    assert not s.speaking
    await s.close()


async def test_old_response_audio_dropped_after_interrupt(duplex):
    fake, url = duplex
    s = RealtimeSession("key", endpoint=url)
    await s.start()
    chunk = base64.b64encode(bytes(4800)).decode()
    await s._handle({"type": "response.output_audio.started", "response_id": "r1"})
    await s.interrupt()
    await s._handle({"type": "response.output_audio.delta", "response_id": "r1", "delta": chunk})
    assert s._out.empty() and s.dropped_deltas == 1
    await s._handle({"type": "response.output_audio.started", "response_id": "r2"})
    await s._handle({"type": "response.output_audio.delta", "response_id": "r2", "delta": chunk})
    assert isinstance(s._out.get_nowait(), bytes)
    await s.close()


async def test_barge_in_emits_interrupted(duplex):
    fake, url = duplex
    s = RealtimeSession("key", endpoint=url)
    await s.start()
    s._generating = True
    await s._handle({"type": "conversation.item.input_audio_transcription.started"})
    assert await next_item(s.receive()) == CloudEvent("interrupted")
    await s.close()


async def test_tool_call_roundtrip(duplex, echo_skill):
    fake, url = duplex
    s = RealtimeSession("key", endpoint=url)
    await s.start()
    await s._handle({"type": "response.function_call_arguments.done",
                     "items": [{"call_id": "c1", "name": "echo", "arguments": '{"text": "hi"}'}]})
    for _ in range(20):
        sent = [m for m in fake.received if m["type"] == "conversation.item.create"]
        if sent:
            break
        await asyncio.sleep(0.05)
    item = sent[0]["items"][0]
    assert item["call_id"] == "c1" and item["role"] == "tool"
    assert json.loads(item["content"][0]["text"]) == {"echo": "hi"}
    await s.close()


async def test_custom_tools_and_announce(duplex):
    fake, url = duplex
    calls = []

    async def run(request: str):
        calls.append(request)
        return {"type": "answer", "answer": "晴"}
    tools = {"handle_request": Skill("handle_request", "d", {"type": "object"}, run)}
    s = RealtimeSession("key", endpoint=url, tools=tools)
    await s.start()
    assert [t["name"] for t in fake.received[0]["session"]["tools"]] == ["handle_request"]
    await s._handle({"type": "response.function_call_arguments.done",
                     "items": [{"call_id": "c1", "name": "handle_request", "arguments": '{"request": "天气"}'}]})
    await asyncio.sleep(0.1)
    assert calls == ["天气"]

    s._user_talking = True
    task = asyncio.create_task(s.announce("任务完成了", wait_s=5))
    await asyncio.sleep(0.3)
    assert not any(m["type"] == "speech_text_buffer.commit" for m in fake.received)
    s._user_talking = False
    s._user_done_at = 0
    assert await task
    await asyncio.sleep(0.05)
    assert [m["text"] for m in fake.received if m["type"] == "speech_text_buffer.commit"] == ["任务完成了"]
    await s.close()


async def test_announces_do_not_overlap(duplex):
    fake, url = duplex
    fake.answer_commits = False
    s = RealtimeSession("key", endpoint=url)
    await s.start()
    first = asyncio.create_task(s.announce("一", wait_s=5))
    second = asyncio.create_task(s.announce("二", wait_s=5))
    await asyncio.sleep(0.5)
    commits = [m["text"] for m in fake.received if m["type"] == "speech_text_buffer.commit"]
    assert commits == ["一"]  # second waits for the first one's audio
    await s._handle({"type": "response.output_audio.started", "response_id": "a1"})
    await s._handle({"type": "response.output_audio.done", "response_id": "a1"})
    assert await first
    await asyncio.sleep(0.3)
    commits = [m["text"] for m in fake.received if m["type"] == "speech_text_buffer.commit"]
    assert commits == ["一", "二"]
    await s._handle({"type": "response.output_audio.started", "response_id": "a2"})
    await s._handle({"type": "response.output_audio.done", "response_id": "a2"})
    assert await second
    await s.close()


async def test_announce_interrupted_is_not_delivered(duplex):
    fake, url = duplex
    fake.answer_commits = False
    s = RealtimeSession("key", endpoint=url)
    await s.start()
    task = asyncio.create_task(s.announce("任务完成了", wait_s=5))
    await asyncio.sleep(0.2)
    pcm24 = base64.b64encode(bytes(24000 * 2 * 3)).decode()
    await s._handle({"type": "response.output_audio.started", "response_id": "a1"})
    await s._handle({"type": "response.output_audio.delta", "response_id": "a1", "delta": pcm24})
    await s._handle({"type": "conversation.item.input_audio_transcription.started"})  # user talks over it
    assert await task is False
    await s.close()


async def test_announce_never_started(duplex, monkeypatch):
    from xiaodou_host.cloud.realtime import session as rs
    monkeypatch.setattr(rs, "ANNOUNCE_START_TIMEOUT_S", 0.3)
    fake, url = duplex
    fake.answer_commits = False
    s = RealtimeSession("key", endpoint=url)
    await s.start()
    assert await s.announce("x", wait_s=5) is False
    await s.close()


async def test_no_announce_while_tool_runs(duplex):
    fake, url = duplex
    s = RealtimeSession("key", endpoint=url)
    await s.start()
    s._tools_running = 1
    assert await s.announce("x", wait_s=0.3) is False
    await s.close()


async def test_announce_gives_up(duplex):
    fake, url = duplex
    s = RealtimeSession("key", endpoint=url)
    await s.start()
    s._generating = True
    assert await s.announce("x", wait_s=0.3) is False
    await s.close()


async def test_realtime_emits_events(duplex, tmp_path):
    from xiaodou_host import telemetry
    from xiaodou_host.telemetry.store import TelemetryStore
    store = TelemetryStore(tmp_path / "t.db")
    telemetry.set_sink(store)
    try:
        fake, url = duplex
        token = telemetry.current_session.set("dev1")
        s = RealtimeSession("key", endpoint=url)
        telemetry.current_session.reset(token)
        await s.start()
        await s._handle({"type": "conversation.item.input_audio_transcription.completed", "transcript": "你好"})
        await s._handle({"type": "response.output_audio.started", "response_id": "r1"})
        await s._handle({"type": "response.done", "response": {"usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}}})
        await s.close()
        evs = [(e.session_id, e.kind) for e in store.events()]
        assert evs[:4] == [("dev1", "cloud.session"), ("dev1", "user.text"), ("dev1", "assistant.audio_start"), ("dev1", "usage")]
        assert store.events()[3].data["total_tokens"] == 15
    finally:
        telemetry.set_sink(None)


async def test_start_failure(duplex):
    fake, url = duplex

    async def reject(ws):
        await ws.recv()
        await ws.send(json.dumps({"type": "error", "error": {"message": "bad"}}))
    server = await websockets.serve(reject, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    with pytest.raises(RuntimeError):
        await RealtimeSession("k", endpoint=f"ws://127.0.0.1:{port}").start()
    server.close()


def drain(s):
    items = []
    while not s._out.empty():
        items.append(s._out.get_nowait())
    return items


def tool_call(name="echo", arguments='{"text": "hi"}'):
    return {"type": "response.function_call_arguments.done",
            "items": [{"call_id": "c1", "name": name, "arguments": arguments}]}


async def test_user_text_goes_to_screen(duplex):
    fake, url = duplex
    s = RealtimeSession("key", endpoint=url)
    await s.start()
    await s._handle({"type": "conversation.item.input_audio_transcription.completed", "transcript": "北京天气"})
    assert drain(s) == [CloudEvent("text", "北京天气", role="user")]
    await s.close()


async def test_thinking_shows_dots_and_says_once(duplex, echo_skill):
    fake, url = duplex
    s = RealtimeSession("key", endpoint=url, think_prompt_s=0.1)
    await s.start()
    await s._handle(tool_call())
    await s._handle(tool_call())  # a second call in the same wait does not restart it
    await asyncio.sleep(0.4)
    items = drain(s)
    assert items[0] == CloudEvent("text", "…", role="thinking")
    pcm = b"".join(i for i in items if isinstance(i, bytes))
    assert len(pcm) > 16000  # 「我想一下」, about 1 s
    assert s.speaking
    await s._handle({"type": "response.output_audio.started", "response_id": "r1"})
    assert drain(s) == [CloudEvent("text", "", role="thinking")]
    await s.close()


async def test_no_thinking_prompt_when_answer_is_quick(duplex, echo_skill):
    fake, url = duplex
    s = RealtimeSession("key", endpoint=url, think_prompt_s=0.3)
    await s.start()
    await s._handle(tool_call())
    await s._handle({"type": "response.output_audio.started", "response_id": "r1"})
    await asyncio.sleep(0.5)
    assert not any(isinstance(i, bytes) for i in drain(s))
    await s.close()


async def test_no_thinking_prompt_for_tasks_or_while_user_talks(duplex):
    fake, url = duplex

    async def run(request: str):
        return {"type": "task", "task_id": 1, "message": "已记下"}
    tools = {"handle_request": Skill("handle_request", "d", {"type": "object"}, run)}
    s = RealtimeSession("key", endpoint=url, tools=tools, think_prompt_s=0.2)
    await s.start()
    await s._handle(tool_call("handle_request", '{"request": "写日报"}'))
    await asyncio.sleep(0.4)
    assert not any(isinstance(i, bytes) for i in drain(s))
    await s._handle({"type": "response.output_audio.started", "response_id": "r1"})
    await s._handle({"type": "response.output_audio.done", "response_id": "r1"})

    s.tools = {}
    await s._handle(tool_call("missing"))
    s._user_talking = True
    await asyncio.sleep(0.4)
    assert not any(isinstance(i, bytes) for i in drain(s))
    await s.close()


async def test_interrupt_ends_thinking(duplex, echo_skill):
    fake, url = duplex
    s = RealtimeSession("key", endpoint=url, think_prompt_s=None)
    await s.start()
    await s._handle(tool_call())
    await s.interrupt()
    assert drain(s) == [CloudEvent("text", "…", role="thinking"), CloudEvent("text", "", role="thinking")]
    await s.close()


async def test_realtime_writes_tape_and_injects_recent_turns(duplex, tmp_path):
    from xiaodou_host.tape import Tape
    fake, url = duplex
    tape = Tape(tmp_path / "tasks.db")
    tape.append("user", "北京天气怎么样")
    tape.append("assistant", "北京今天晴")
    s = RealtimeSession("key", endpoint=url, tape=tape, history_turns=5)
    await s.start()
    instructions = fake.received[0]["session"]["instructions"]
    assert "用户：北京天气怎么样" in instructions and "小豆：北京今天晴" in instructions
    await s._handle({"type": "conversation.item.input_audio_transcription.completed", "transcript": "那上海呢"})
    await s._handle({"type": "response.output_audio.started", "response_id": "r1"})
    await s._handle({"type": "response.output_text.done", "text": "上海多云"})
    assert [(e.kind, e.text) for e in tape._entries()][-2:] == [("user", "那上海呢"), ("assistant", "上海多云")]
    await s.close()


async def test_activity_follows_user_speech_and_tools(duplex, echo_skill):
    fake, url = duplex
    s = RealtimeSession("key", endpoint=url)
    await s.start()
    assert s.activity().user_talking is False and s.activity().user_last == 0
    await s._handle({"type": "conversation.item.input_audio_transcription.started"})
    a = s.activity()
    assert a.user_talking and a.user_last > 0
    await asyncio.sleep(0.01)
    await s._handle({"type": "conversation.item.input_audio_transcription.delta", "delta": "帮我"})
    assert s.activity().user_last > a.user_last and s.activity().user_talking
    await s._handle({"type": "conversation.item.input_audio_transcription.failed"})
    assert not s.activity().user_talking
    await s._handle({"type": "conversation.item.input_audio_transcription.started"})
    await s._handle({"type": "conversation.item.input_audio_transcription.completed", "transcript": "帮我查天气"})
    assert not s.activity().user_talking
    await s._handle({"type": "response.function_call_arguments.done",
                     "items": [{"call_id": "c1", "name": "echo", "arguments": "{}"}]})
    for _ in range(100):
        if s.activity().tools_last:
            break
        await asyncio.sleep(0.01)
    assert s.activity().tools_running == 0 and s.activity().tools_last > 0
    await s.close()
