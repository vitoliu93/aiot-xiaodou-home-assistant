"""Front-desk tools for Seeduplex: hand over a request, check tasks. Plus announcements."""

import asyncio
import logging
import time
from typing import Any

from ..skills.registry import Skill
from ..telemetry import emit
from . import quick, router
from .runner import Runner
from .store import Task, TaskStore

log = logging.getLogger(__name__)

ANNOUNCE_ATTEMPTS = 3
ANNOUNCE_RETRY_S = 10


def short(text: str, n: int = 20) -> str:
    return text if len(text) <= n else text[:n] + "…"


def announcement(task: Task) -> str:
    if task.status == "done":
        return f"你之前让我做的「{short(task.request)}」完成了。{task.summary or ''}"
    return f"你之前让我做的「{short(task.request)}」没做成：{task.error or '原因不明'}。"


class FrontDesk:
    def __init__(self, store: TaskStore, runner: Runner, ark_key: str, model: str,
                 reasoning_effort: str = "none", threshold: float = 0.7) -> None:
        self.store = store
        self.runner = runner
        self.ark_key = ark_key
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.threshold = threshold
        self.sessions: set = set()  # active DeviceSessions, for announcements

    async def handle_request(self, request: str) -> dict[str, Any]:
        t0 = time.monotonic()
        usage: dict = {}
        try:
            route, conf, usage = await router.classify(request, self.ark_key, self.threshold)
        except Exception as e:
            log.warning("router failed, treating as complex: %s", e)
            route, conf = "complex", 0.0
        emit("route", request=request, route=route, confidence=conf, ms=(time.monotonic() - t0) * 1000)
        if usage:
            emit("usage", source="router", input_tokens=usage.get("input_tokens"), output_tokens=usage.get("output_tokens"),
                 total_tokens=(usage.get("input_tokens") or 0) + (usage.get("output_tokens") or 0))
        if route == "simple":
            t1 = time.monotonic()
            result = await quick.answer(request, self.ark_key, self.model, self.reasoning_effort)
            kind = "data" if "data" in result else "answer"
            emit("quick", type=kind, ms=(time.monotonic() - t1) * 1000, tools=result.get("tools", []))
            u = result.get("usage") or {}
            if u:
                emit("usage", source="quick", input_tokens=u.get("prompt_tokens"), output_tokens=u.get("completion_tokens"),
                     total_tokens=u.get("total_tokens"))
            if kind == "data":
                return {"type": "data", "data": result["data"]}
            return {"type": "answer", "answer": result["answer"]}
        task = self.runner.submit(request)
        emit("task.submitted", task_id=task.id, request=request)
        return {"type": "task", "task_id": task.id, "message": "已记下，交给后台去做，做完会告诉用户。请用一句话告诉用户任务已记下。"}

    async def list_tasks(self) -> dict[str, Any]:
        names = {"queued": "排队中", "running": "进行中", "done": "已完成", "failed": "失败"}
        return {"tasks": [
            {"id": t.id, "request": short(t.request, 30), "status": names[t.status],
             **({"summary": t.summary} if t.summary else {}), **({"error": t.error} if t.error else {})}
            for t in self.store.recent(5)
        ]}

    def tools(self) -> dict[str, Skill]:
        return {
            "handle_request": Skill(
                "handle_request",
                "用户提出任何问题或要求时调用（查天气、算数、查资料、整理文档、执行任务等），把用户原话完整传进来。"
                "返回 type=answer 时把 answer 念给用户；type=data 时用一两句口语说出 data 里的要点；type=task 时告诉用户任务已记下，做完会通知。纯闲聊不要调用。",
                {"type": "object", "properties": {"request": {"type": "string", "description": "用户原话，补全指代"}},
                 "required": ["request"]},
                self.handle_request,
            ),
            "list_tasks": Skill(
                "list_tasks", "用户问之前交代的任务进度或结果时调用。",
                {"type": "object", "properties": {}}, self.list_tasks,
            ),
        }

    async def on_task_finished(self, task: Task) -> None:
        for attempt in range(ANNOUNCE_ATTEMPTS):
            if attempt:
                await asyncio.sleep(ANNOUNCE_RETRY_S)
            if not self.sessions:
                return  # announced when the next session starts
            for s in list(self.sessions):
                if await s.announce(announcement(task)):
                    self.store.mark_announced(task.id)
                    return

    async def announce_pending(self, session) -> None:
        for task in self.store.unannounced():
            if await session.announce(announcement(task)):
                self.store.mark_announced(task.id)
