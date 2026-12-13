"""Seeduplex Realtime WebSocket session (main path).

Spec: https://docs.volcengine.com/docs/6561/2549778 and access guide 6561/2549732.
Uplink: PCM 16 kHz int16, base64 in input_audio_buffer.append.
Downlink: response.output_audio.delta, pcm_s16le 24 kHz, resampled to 16 kHz here.
Tools: session.tools; on response.function_call_arguments.done we run the skill and
reply with conversation.item.create (role=tool, same call_id).
"""

import asyncio
import base64
import json
import logging
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import websockets

from ...audio.resample import Resampler24to16
from ...clock import today
from ...skills import REGISTRY, Skill, call
from ...tape import Tape, front_context
from ...telemetry import current_session, emit
from ..base import Activity, CloudEvent

log = logging.getLogger(__name__)

ENDPOINT = "wss://openspeech.bytedance.com/api/v3/duplex/realtime/dialogue"
MODEL = "1.2.6.1"
DEFAULT_VOICE = "zh_female_vv_uranus_bigtts"
DEFAULT_INSTRUCTIONS = (
    "你是小豆，一个家用语音助手，负责和用户对话、接收任务。说话简短、口语化。"
    "用户提问或提要求时（查天气、算数、查资料、做事情），调用 handle_request，不要自己编答案；"
    "用户问之前交代的任务进度或结果时，调用 list_tasks，播报过的任务也能查。闲聊、讲故事、出主意直接回答，不要调用工具。"
    "用户说「好了」「知道了」「OK」「行」这类话时，马上停下，最多回一个短句，不要接着补充或总结；"
    "如果这时正在播报任务结果，先调用 acknowledge_task。"
)
ANNOUNCE_GRACE_S = 1.5  # wait this long after the user stops talking before announcing
ANNOUNCE_START_TIMEOUT_S = 5  # after a commit, treat as busy until its audio starts, at most this long
THINK_PROMPT_S = 1.5  # say 「我想一下」 when a tool call keeps the user waiting this long
THINKING_PCM = Path(__file__).resolve().parents[2] / "assets" / "thinking.pcm"  # tools/make_prompts.py


class RealtimeSession:
    def __init__(self, api_key: str, voice: str = "", instructions: str = "", endpoint: str = ENDPOINT,
                 on_event=None, tools: dict[str, Skill] | None = None,
                 think_prompt_s: float | None = THINK_PROMPT_S, tape: Tape | None = None,
                 history_turns: int = 5) -> None:
        self.api_key = api_key
        self.voice = voice or DEFAULT_VOICE
        self.instructions = instructions or DEFAULT_INSTRUCTIONS
        self.endpoint = endpoint
        self.on_event = on_event or (lambda kind, data: None)
        self.tag = current_session.get()  # device session id, for events emitted from other tasks
        self.tools = tools if tools is not None else REGISTRY
        self._user_talking = False
        self._user_done_at = 0.0
        self._user_last = 0.0
        self._tools_running = 0
        self._tools_last = 0.0
        self._commit_sent_at = 0.0  # an announcement sent, its audio not started yet
        self._announce_lock = asyncio.Lock()
        self._interrupts = 0
        self._responses_started = 0
        self.ws = None
        self.session_id: str | None = None
        self._out: asyncio.Queue[bytes | CloudEvent] = asyncio.Queue()
        self._reader: asyncio.Task | None = None
        self._resampler = Resampler24to16()
        self._generating = False
        self._play_until = 0.0  # when the device finishes playing what we sent (audio arrives faster than real time)
        self._response_id: str | None = None
        self._dropped_response: str | None = None
        self._closed = asyncio.Event()
        self.dropped_deltas = 0
        self.think_prompt_s = think_prompt_s  # None or 0: never say 「我想一下」
        self.tape = tape  # what was said goes on it; the last history_turns turns go into the instructions
        self.history_turns = history_turns
        self._thinking_since: float | None = None  # a tool call started and no answer audio yet
        self._think_said = False
        self._think_is_task = False  # handle_request handed the request to a background task

    @property
    def speaking(self) -> bool:
        return self._generating or time.monotonic() < self._play_until

    def _session_body(self) -> dict[str, Any]:
        stats: dict[str, Any] = {}
        term_stats: dict[str, Any] = {}
        context = front_context(self.tape, self.history_turns, stats, term_stats)
        if self.tape is not None:
            self._emit("memory.front", **stats, instructions_chars=len(self.instructions) + len(context))
        if term_stats:
            self._emit("glossary.front", **term_stats)
        return {
            "model": MODEL,
            "instructions": f"{self.instructions}\n现在是 {today()}。{context}",
            "audio": {
                "input": {"format": {"type": "pcm", "rate": 16000}},
                "output": {"format": {"type": "pcm_s16le", "rate": 24000}, "voice": self.voice},
            },
            "tools": [s.as_tool() for s in self.tools.values()],
        }

    async def start(self) -> None:
        self.ws = await websockets.connect(self.endpoint, additional_headers={"X-Api-Key": self.api_key},
                                           open_timeout=10, max_size=None)
        await self._send({"type": "session.create", "session": self._session_body()})
        msg = json.loads(await asyncio.wait_for(self.ws.recv(), 10))
        if msg.get("type") != "session.created":
            await self.ws.close()
            raise RuntimeError(f"session.create failed: {json.dumps(msg, ensure_ascii=False)[:500]}")
        self.session_id = (msg.get("session") or {}).get("id")
        self._emit("cloud.session", cloud_session_id=self.session_id)
        self._reader = asyncio.create_task(self._read())

    async def _send(self, event: dict[str, Any]) -> None:
        await self.ws.send(json.dumps(event, ensure_ascii=False))

    async def send_audio(self, pcm: bytes) -> None:
        if self._closed.is_set():
            return
        await self._send({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm).decode()})

    async def mute(self, muted: bool) -> None:
        await self._send({"type": "input_audio_mute.commit" if muted else "input_audio_unmute.commit"})

    async def announce(self, text: str, wait_s: float = 60) -> bool:
        """Speak text via speech_text_buffer.commit once nobody is talking.
        True only when it played to the end; False if it never got a turn, never started, or was interrupted."""
        deadline = time.monotonic() + wait_s
        async with self._announce_lock:
            while self._busy():
                if self._closed.is_set() or time.monotonic() > deadline:
                    return False
                await asyncio.sleep(0.2)
            if self._closed.is_set():
                return False
            before = self._interrupts
            responses = self._responses_started
            self._commit_sent_at = time.monotonic()
            await self._send({"type": "speech_text_buffer.commit", "text": text})
            start_by = time.monotonic() + ANNOUNCE_START_TIMEOUT_S
            while self._responses_started == responses and time.monotonic() < start_by and self._interrupts == before:
                await asyncio.sleep(0.05)
            started = self._responses_started > responses
            if started and self._interrupts == before:
                await self._out.put(CloudEvent("text", text))
            while self.speaking and self._interrupts == before and not self._closed.is_set():
                await asyncio.sleep(0.2)
            ok = started and self._interrupts == before and not self._closed.is_set()
            self._emit("announce", text=text, ok=ok)
            if ok:
                self._record("announce", text)
            return ok

    def activity(self) -> Activity:
        return Activity(self._user_talking, self._user_last, self._tools_running, self._tools_last)

    def _busy(self) -> bool:
        now = time.monotonic()
        return (self.speaking or self._user_talking or self._tools_running > 0
                or now < self._user_done_at + ANNOUNCE_GRACE_S
                or now < self._commit_sent_at + ANNOUNCE_START_TIMEOUT_S)

    async def receive(self) -> AsyncIterator[bytes | CloudEvent]:
        while True:
            item = await self._out.get()
            yield item
            if isinstance(item, CloudEvent) and item.kind == "closed":
                return

    async def interrupt(self) -> None:
        self._stop_playback()
        await self._end_thinking("interrupt")
        if self._generating:
            self._generating = False
            await self._send({"type": "response.cancel"})

    def _stop_playback(self) -> None:
        self._interrupts += 1
        self._drain_audio()
        self._play_until = time.monotonic()
        self._dropped_response = self._response_id

    def _drain_audio(self) -> None:
        kept = []
        while not self._out.empty():
            item = self._out.get_nowait()
            if isinstance(item, CloudEvent):
                kept.append(item)
        for item in kept:
            self._out.put_nowait(item)

    async def _read(self) -> None:
        try:
            async for raw in self.ws:
                await self._handle(json.loads(raw))
        except websockets.ConnectionClosed:
            pass
        except Exception:
            log.exception("realtime reader failed")
        finally:
            self._closed.set()
            if self._thinking_since is not None:
                self._emit("thinking.end", reason="closed", ms=(time.monotonic() - self._thinking_since) * 1000,
                           said=self._think_said, task=self._think_is_task)
                self._thinking_since = None
            await self._out.put(CloudEvent("closed"))

    async def _handle(self, msg: dict[str, Any]) -> None:
        t = msg.get("type", "")
        if t != "response.output_audio.delta":
            log.debug("event %s %s", t, json.dumps(msg, ensure_ascii=False)[:300])
        if t == "response.output_audio.started":
            self._generating = True
            self._responses_started += 1
            self._commit_sent_at = 0.0
            self._response_id = msg.get("response_id")
            self._emit("assistant.audio_start", response_id=self._response_id)
            await self._end_thinking("answer")
            if self._response_id != self._dropped_response:
                self._dropped_response = None
        elif t == "response.output_audio.delta":
            rid = msg.get("response_id")
            if self._dropped_response is not None and rid in (self._dropped_response, None):
                self.dropped_deltas += 1
                return
            pcm16 = self._resampler.process(base64.b64decode(msg.get("delta", "")))
            if pcm16:
                now = time.monotonic()
                self._play_until = max(now, self._play_until) + len(pcm16) / 32000
                await self._out.put(pcm16)
        elif t in ("response.output_audio.done", "response.canceled"):
            self._generating = False
            self._emit("assistant.audio_done" if t.endswith("done") else "assistant.canceled", response_id=msg.get("response_id"))
        elif t == "response.done":
            usage = (msg.get("response") or {}).get("usage") or {}
            if usage:
                self._emit("usage", source="seeduplex", input_tokens=usage.get("input_tokens"),
                           output_tokens=usage.get("output_tokens"), total_tokens=usage.get("total_tokens"),
                           details={k: v for k, v in usage.items() if k.endswith("details")})
        elif t == "conversation.item.input_audio_transcription.started":
            self._user_talking = True
            self._user_last = time.monotonic()
            self._emit("user.speech_start")
            if self.speaking:  # user barges in while the model talks or the device still plays
                was_generating = self._generating
                self._stop_playback()
                await self._out.put(CloudEvent("interrupted"))
                await self._end_thinking("interrupt")
                if was_generating:
                    self._generating = False
                    await self._send({"type": "response.cancel"})
        elif t == "conversation.item.input_audio_transcription.delta":
            self._user_last = time.monotonic()
        elif t == "conversation.item.input_audio_transcription.failed":
            self._user_talking = False
            self._user_last = self._user_done_at = time.monotonic()
            self._emit("user.speech_failed", error=msg.get("error"))
        elif t == "conversation.item.input_audio_transcription.completed":
            self._user_talking = False
            self._user_last = self._user_done_at = time.monotonic()
            text = msg.get("transcript") or msg.get("text") or ""
            self._emit("user.text", text=text)
            self._record("user", text)
            if text:
                await self._out.put(CloudEvent("text", text, role="user"))
        elif t == "response.output_text.done":
            text = msg.get("text") or ""
            self._emit("assistant.text", text=text)
            self._record("assistant", text)
            if text and self.speaking:  # a reply cut off before its text arrived is not shown
                await self._out.put(CloudEvent("text", text))
        elif t == "response.function_call_arguments.done":
            await self._start_thinking(msg)
            asyncio.create_task(self._run_tools(msg))
        elif t == "error":
            log.error("realtime error: %s", json.dumps(msg, ensure_ascii=False)[:500])
            self._emit("cloud.error", error=msg.get("error") or msg)
        elif t == "session.closed":
            await self.ws.close()

    async def _run_tools(self, msg: dict[str, Any]) -> None:
        self._tools_running += 1
        try:
            await self._run_tool_items(msg.get("items") or [msg])
        finally:
            self._tools_running -= 1
            self._tools_last = time.monotonic()

    async def _run_tool_items(self, items: list[dict[str, Any]]) -> None:
        for it in items:
            name, args, call_id = it.get("name", ""), it.get("arguments", "{}"), it.get("call_id", "")
            self._emit("tool.call", name=name, arguments=args, call_id=call_id)
            t0 = time.monotonic()
            result = await call(name, args, self.tools)
            self._emit("tool.result", name=name, call_id=call_id, ms=(time.monotonic() - t0) * 1000, result=result[:2000])
            if name == "handle_request" and '"type": "task"' in result:
                self._think_is_task = True
            await self._send({
                "type": "conversation.item.create",
                "items": [{"call_id": call_id, "role": "tool", "content": [{"type": "input_text", "text": result}]}],
            })

    async def _start_thinking(self, msg: dict[str, Any]) -> None:
        """A tool call keeps the user waiting: show 「…」 and, if it takes long, say 「我想一下」 once."""
        if self._thinking_since is not None:
            return
        since = self._thinking_since = time.monotonic()
        self._think_said = self._think_is_task = False
        names = [it.get("name", "") for it in (msg.get("items") or [msg])]
        self._emit("thinking.start", tools=names)
        await self._out.put(CloudEvent("text", "…", role="thinking"))
        if self.think_prompt_s:
            asyncio.create_task(self._think_prompt(since))

    async def _think_prompt(self, since: float) -> None:
        await asyncio.sleep(self.think_prompt_s)
        if (self._thinking_since != since or self._think_said or self._think_is_task or self._user_talking
                or self.speaking or self._closed.is_set()):
            return
        try:
            pcm = THINKING_PCM.read_bytes()
        except OSError:
            log.warning("no %s; run tools/make_prompts.py", THINKING_PCM)
            return
        self._think_said = True
        self._play_until = max(time.monotonic(), self._play_until) + len(pcm) / 32000
        for i in range(0, len(pcm), 640):
            await self._out.put(pcm[i:i + 640])
        self._emit("thinking.say", after_ms=(time.monotonic() - since) * 1000)

    async def _end_thinking(self, reason: str) -> None:
        if self._thinking_since is None:
            return
        ms = (time.monotonic() - self._thinking_since) * 1000
        self._thinking_since = None
        self._emit("thinking.end", reason=reason, ms=ms, said=self._think_said, task=self._think_is_task)
        await self._out.put(CloudEvent("text", "", role="thinking"))

    def _record(self, kind: str, text: str) -> None:
        if self.tape and text:
            self.tape.append(kind, text, self.tag)

    def _emit(self, kind: str, **data: Any) -> None:
        emit(kind, session_id=self.tag, **data)
        self.on_event(kind, data)

    async def close(self) -> None:
        if self.ws is None or self._closed.is_set():
            return
        try:
            await self._send({"type": "session.close"})
            await asyncio.wait_for(self._closed.wait(), 5)
        except Exception:
            pass
        finally:
            await self.ws.close()
