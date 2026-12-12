"""Front-desk tools for Seeduplex: hand over a request, check tasks. Plus announcements."""

import asyncio
import logging
import time
from typing import Any

from ..skills.registry import Skill
from ..telemetry import current_session, emit
from . import quick, router
from .runner import Runner
from .store import Task, TaskStore

log = logging.getLogger(__name__)

ANNOUNCE_ATTEMPTS = 3
ANNOUNCE_RETRY_S = 10
ACK_WINDOW_S = 300  # an acknowledgement without a task id applies to a task announced this recently
LIST_LIMIT = 10
SEARCH_LIMIT = 5


def short(text: str, n: int = 20) -> str:
    return text if len(text) <= n else text[:n] + "…"


def when(ts: float | None) -> str | None:
    if not ts:
        return None
    t, now = time.localtime(ts), time.localtime()
    day = "今天" if t[:3] == now[:3] else f"{t.tm_mon}月{t.tm_mday}日"
    return f"{day} {t.tm_hour:02d}:{t.tm_min:02d}"


def announcement(task: Task) -> str:
    if task.status == "done":
        return f"你之前让我做的「{short(task.request)}」完成了。{task.summary or ''}"
    return f"你之前让我做的「{short(task.request)}」没做成：{task.error or '原因不明'}。"


class FrontDesk:
    def __init__(self, store: TaskStore, runner: Runner, ark_key: str, model: str,
                 reasoning_effort: str = "none", threshold: float = 0.7, push: bool = True) -> None:
        self.store = store
        self.runner = runner
        self.ark_key = ark_key
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.threshold = threshold
        self.sessions: set = set()  # active DeviceSessions, for announcements
        self.devices: set = set()  # connected DeviceSessions, idle or active, for push
        self.push = push
        self.last_announced: tuple[int, float] | None = None  # (task id, monotonic time of the attempt)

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
        task = self.runner.submit(request, current_session.get())
        emit("task.submitted", task_id=task.id, request=request)
        return {"type": "task", "task_id": task.id, "message": "已记下，交给后台去做，做完会告诉用户。请用一句话告诉用户任务已记下。"}

    async def list_tasks(self, keyword: str = "") -> dict[str, Any]:
        names = {"queued": "排队中", "running": "进行中", "done": "已完成", "failed": "失败"}
        keyword = keyword.strip()
        tasks = self.store.search(keyword, SEARCH_LIMIT) if keyword else self.store.recent(LIST_LIMIT)
        emit("task.list", keyword=keyword or None, ids=[t.id for t in tasks])
        out = []
        for t in tasks:
            item = {"id": t.id, "request": short(t.request, 60), "status": names[t.status]}
            if when(t.finished_at):
                item["finished"] = when(t.finished_at)
            if t.summary:
                item["summary"] = t.summary
            if t.error:
                item["error"] = t.error
            out.append(item)
        if not out:
            return {"tasks": [], "message": f"没有找到和「{keyword}」相关的任务。" if keyword else "还没有任务。"}
        return {"tasks": out}

    async def acknowledge_task(self, task_id: int | None = None) -> dict[str, Any]:
        if task_id is None and self.last_announced and time.monotonic() - self.last_announced[1] < ACK_WINDOW_S:
            task_id = self.last_announced[0]
        task = self.store.get(task_id) if task_id is not None else None
        if not task:
            return {"ok": False, "message": "没有要确认的任务。只停下即可，不要补充。"}
        self.store.acknowledge(task.id)
        emit("task.acknowledged", task_id=task.id)
        return {"ok": True, "message": "已记下用户知道了，这条不会再播报。用一个短句回应即可，比如「好的」。"}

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
                "list_tasks",
                "用户问之前交给后台的任务进度或结果时调用。只查交给后台的任务，当场回答过的问题（如天气）查不到。"
                "已经播报过的任务也能查到，可以再说一遍结果。用户提到具体的事时，把一两个关键词传进 keyword（如「日报」）；"
                "不传返回最近的任务。用一两句话说出 summary 的要点。",
                {"type": "object", "properties": {"keyword": {"type": "string", "description": "任务内容里的关键词，可不填"}}},
                self.list_tasks,
            ),
            "acknowledge_task": Skill(
                "acknowledge_task",
                "播报任务结果时，用户说「知道了」「OK」「好了」「标记完成」这类话，表示不用再听时调用。"
                "调用后这条任务不会再播报，但之后仍能用 list_tasks 查到。task_id 不填就是刚刚播报的那条。",
                {"type": "object", "properties": {"task_id": {"type": "integer", "description": "任务号，可不填"}}},
                self.acknowledge_task,
            ),
        }

    async def on_task_finished(self, task: Task) -> None:
        for attempt in range(ANNOUNCE_ATTEMPTS):
            if attempt:
                await asyncio.sleep(ANNOUNCE_RETRY_S)
            if not self.sessions:
                await self._push(task)
                return  # the pushed session, or the next one, announces it
            for s in list(self.sessions):
                if await self._announce(s, task):
                    return

    async def _push(self, task: Task) -> None:
        """No active session: ask an idle device to open one, which then announces pending tasks."""
        if not self.push:
            return
        for device in list(self.devices):
            if await device.request_session("push"):
                emit("push.request", task_id=task.id, device_id=device.device.get("device_id"))
                return

    async def _announce(self, session, task: Task) -> bool:
        if self.store.get(task.id).announced:
            return True  # acknowledged meanwhile
        self.last_announced = (task.id, time.monotonic())
        if await session.announce(announcement(task)):
            self.store.mark_announced(task.id)
            return True
        return False

    async def announce_pending(self, session) -> None:
        for task in self.store.unannounced():
            await self._announce(session, task)
