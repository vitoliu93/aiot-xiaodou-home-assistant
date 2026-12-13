"""Front-desk tools for Seeduplex: hand over a request, check tasks. Plus announcements."""

import asyncio
import logging
import time
from typing import Any

import httpx

from ..glossary import Glossary
from ..memory import Memory, day, sensitive
from ..skills.registry import Skill
from ..tape import Tape, back_messages, render, summary_source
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
ARK_URL = "https://ark.cn-beijing.volces.com/api/v3/chat/completions"
SUMMARY_PROMPT = (
    "下面是家用语音助手小豆和用户的对话、查询和任务记录。把它压缩成不超过 300 字的中文摘要，给小豆以后接话用。"
    "保留：用户提过的事和偏好、问过什么、交代过哪些任务和结果、还没办完的事。"
    "天气、新闻、价格这类会变的数据只记问过什么，不记具体数值。只输出摘要。"
)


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
                 reasoning_effort: str = "none", threshold: float = 0.7, push: bool = True,
                 tape: Tape | None = None, context_entries: int = 40, context_chars: int = 4000,
                 keep_recent: int = 10, memory: Memory | None = None, glossary: Glossary | None = None) -> None:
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
        self.tape = tape
        self.context_entries = context_entries  # back-end context budget: entries after the last anchor
        self.context_chars = context_chars
        self.keep_recent = keep_recent  # a new anchor leaves this many newest entries outside its summary
        self._summarizing: asyncio.Task | None = None
        self.memory = memory  # facts about the household; handle_request gets them and can change them
        self.glossary = glossary  # misheard spellings, fixed in code before anything else reads a request

    def _record(self, kind: str, text: str = "", **data: Any) -> None:
        if self.tape:
            self.tape.append(kind, text, current_session.get(), **data)

    def _facts(self) -> tuple[list[dict[str, str]], str]:
        """The same facts the front desk gets, numbered so forget can name them."""
        if not self.memory or not self.tape:
            return [], ""
        texts, chars, _ = self.memory.front(self.tape.front_chars)
        keep = set(texts)
        facts = [f for f in self.memory.facts("active") if f.text in keep]
        if not facts:
            return [], ""
        listing = "\n".join(f"[{f.fact}] {f.text}" for f in facts)
        emit("memory.back", facts=len(facts), chars=chars)
        return ([{"role": "system", "content": f"关于这家人（记忆编号和内容）：\n{listing}"}],
                "关于这家人：\n" + "\n".join(f"- {f.text}" for f in facts) + "\n")

    def _context(self) -> tuple[list[dict[str, str]], str]:
        """Back-end context from the tape: chat messages for Ark and plain text for a task prompt."""
        facts, facts_text = self._facts()
        if not self.tape:
            return facts, facts_text
        anchor, entries, cut = self.tape.window(self.context_entries, self.context_chars)
        if cut:
            self._summarize_later()
        text = "\n".join(c for _, c in (render(e) for e in entries[-10:]))
        emit("tape.context", entries=len(entries), anchor=anchor.id if anchor else None, cut=cut)
        return facts + back_messages(anchor, entries), facts_text + text

    def _summarize_later(self) -> None:
        if self._summarizing is None or self._summarizing.done():
            self._summarizing = asyncio.create_task(self._summarize())

    async def _summarize(self) -> None:
        """Writes an anchor that summarizes everything but the newest entries. Runs outside any request."""
        anchor, entries = self.tape.since_anchor()
        fold = entries[:-self.keep_recent] if self.keep_recent else entries
        if not fold:
            return
        t0 = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=60) as c:
                r = await c.post(ARK_URL, headers={"Authorization": f"Bearer {self.ark_key}"}, json={
                    "model": self.model, "reasoning_effort": self.reasoning_effort, "max_tokens": 600,
                    "messages": [{"role": "system", "content": SUMMARY_PROMPT},
                                 {"role": "user", "content": summary_source(anchor, fold)}]})
                r.raise_for_status()
                summary = (r.json()["choices"][0]["message"].get("content") or "").strip()
        except Exception as e:
            log.warning("tape summary failed: %s", e)
            emit("tape.anchor", ok=False, error=f"{type(e).__name__}: {e}"[:300])
            return
        if not summary:
            return
        aid = self.tape.append("anchor", summary, None, upto=fold[-1].id, entries=len(fold))
        emit("tape.anchor", ok=True, id=aid, upto=fold[-1].id, entries=len(fold), chars=len(summary),
             ms=(time.monotonic() - t0) * 1000)

    def _fix(self, text: str) -> str:
        return self.glossary.apply(text).text if self.glossary and text else text

    async def handle_request(self, request: str) -> dict[str, Any]:
        t0 = time.monotonic()
        usage: dict = {}
        history, recent = self._context()
        heard = request
        if self.glossary:
            fix = self.glossary.apply(request)
            request = fix.text
            history = [{**m, "content": self._fix(m["content"])} for m in history]
            recent = self._fix(recent)
            if fix.replaced:
                emit("glossary.applied", request=heard, fixed=request, replaced=fix.replaced)
        if request != heard:
            self._record("request", heard, fixed=request, replaced=fix.replaced)
        else:
            self._record("request", request)
        try:
            route, conf, usage = await router.classify(request, self.ark_key, self.threshold)
        except Exception as e:
            log.warning("router failed, treating as complex: %s", e)
            route, conf = "complex", 0.0
        emit("route", request=request, route=route, confidence=conf, ms=(time.monotonic() - t0) * 1000)
        self._record("route", route, confidence=round(conf, 3))
        if usage:
            emit("usage", source="router", input_tokens=usage.get("input_tokens"), output_tokens=usage.get("output_tokens"),
                 total_tokens=(usage.get("input_tokens") or 0) + (usage.get("output_tokens") or 0))
        if route == "simple":
            t1 = time.monotonic()
            extra = self.memory_tools()
            result = await quick.answer(request, self.ark_key, self.model, self.reasoning_effort, history=history,
                                        **({"tools": extra} if extra else {}))
            kind = "data" if "data" in result else "answer"
            for name, data in zip(result.get("tools", []), result.get("data", [])):
                self._record("tool", data, name=name)
            if kind == "answer":
                self._record("answer", result["answer"])
            emit("quick", type=kind, ms=(time.monotonic() - t1) * 1000, tools=result.get("tools", []))
            u = result.get("usage") or {}
            if u:
                emit("usage", source="quick", input_tokens=u.get("prompt_tokens"), output_tokens=u.get("completion_tokens"),
                     total_tokens=u.get("total_tokens"))
            if kind == "data":
                return {"type": "data", "data": result["data"]}
            return {"type": "answer", "answer": result["answer"]}
        task = self.runner.submit(request, current_session.get(), recent)
        emit("task.submitted", task_id=task.id, request=request)
        self._record("task.submitted", request, task_id=task.id)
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

    # ---- memory tools, for the quick model behind handle_request (not for Seeduplex)
    def _evidence(self) -> tuple[list[int], list[str]]:
        """The user's latest words in this session, as the source of an explicit fact."""
        if not self.tape:
            return [], []
        sid = current_session.get()
        if sid is None:
            return [], []
        rows = self.tape._entries("where kind = 'user' and session_id = ?", (sid,), order="id desc", limit=1)
        return [r.id for r in rows], [day(r.ts) for r in rows]

    async def remember(self, text: str) -> dict[str, Any]:
        text = text.strip()
        if not text:
            return {"ok": False, "message": "没听清要记什么，请用户再说一遍。"}
        if sensitive(text):
            emit("memory.filtered", text_chars=len(text), reason=sensitive(text), by="voice")
            return {"ok": False, "message": "这类内容（密码、验证码、证件号、卡号、电话号码等）不记。告诉用户不能帮他记这个。"}
        same = [f for f in self.memory.facts("active", "candidate") if f.text == text]
        if same:
            return {"ok": True, "message": "这条已经记着了。"}
        sources, dates = self._evidence()
        self.memory.add(text, "explicit", sources, dates or [day(time.time())], "voice")
        return {"ok": True, "message": "已记住，下次对话起生效。用一句话告诉用户记住了。"}

    async def forget(self, ids: list[int]) -> dict[str, Any]:
        done = []
        for i in ids or []:
            try:
                done.append(self.memory.retire(int(i), "voice", "用户说忘掉").text)
            except (ValueError, TypeError):
                pass
        if not done:
            return {"ok": False, "message": "没找到要忘掉的那条。告诉用户没有记过这件事。"}
        return {"ok": True, "forgotten": done, "message": "已经忘掉了，以后不会再用。用一句话告诉用户。"}

    async def correct(self, id: int, text: str) -> dict[str, Any]:
        text = text.strip()
        f = self.memory.get(int(id)) if isinstance(id, (int, str)) and str(id).isdigit() else None
        if f is None or f.status != "active":
            return {"ok": False, "message": "没有找到要改的那条记忆，什么也没改。告诉用户之前没记过这件事。"}
        if not text:
            return {"ok": False, "message": "没听清要改成什么，请用户再说一遍。"}
        if reason := sensitive(text):
            emit("memory.filtered", text_chars=len(text), reason=reason, by="voice")
            return {"ok": False, "message": "这类内容（密码、验证码、证件号、卡号、电话号码等）不记。告诉用户不能帮他记这个。"}
        sources, dates = self._evidence()
        self.memory.revise(f.fact, text, sources, dates or [day(time.time())], "voice", note=f"用户更正，原为「{f.text}」")
        return {"ok": True, "before": f.text, "after": text, "message": "已经改好了，下次对话起生效。用一句话告诉用户改好了。"}

    async def recall(self) -> dict[str, Any]:
        facts = [f.text for f in self.memory.facts("active")]
        if not facts:
            return {"facts": [], "message": "还没记住关于这家人的事。"}
        return {"facts": facts}

    def _seen(self, words: list[str]) -> dict[str, int]:
        """How often each word appeared in the user's past words: a common one may be an ordinary word."""
        if not self.tape:
            return {}
        return {w: self.tape.db.execute("select count(*) from tape where kind = 'user' and text like ?",
                                        (f"%{w}%",)).fetchone()[0] for w in words}

    async def spelling(self, right: str, wrong: list[str] | None = None, note: str = "") -> dict[str, Any]:
        right, wrong = (right or "").strip(), [w for w in (wrong or []) if isinstance(w, str)]
        if not right:
            return {"ok": False, "message": "没听清正确的写法，请用户再说一遍。"}
        if sensitive(right) or any(sensitive(w) for w in wrong):
            return {"ok": False, "message": "这类内容不记。告诉用户不能帮他记这个。"}
        try:
            term, op = self.glossary.learn(right, wrong, "voice", note or None)
        except ValueError as e:
            return {"ok": False, "message": f"没记：{e}。告诉用户这个写法太短，会改错别的词，请说完整的词。"}
        t = self.glossary.get(term)
        warn = self.glossary.warnings(t.wrong, self._seen(t.wrong))
        emit("glossary.voice", term=term, op=op, warnings=warn)
        out: dict[str, Any] = {"ok": True, "right": t.text, "wrong": t.wrong,
                               "message": "记住了正确写法，以后都按这个写。用一句话告诉用户。"}
        if warn:
            out["warning"] = "；".join(warn)
            out["message"] += "再提醒用户：这个错写可能是常用词，改错了可以说「别再替换某某」。"
        return out

    def memory_tools(self) -> dict[str, Skill] | None:
        tools = {}
        if self.glossary:
            tools["spelling"] = Skill(
                "spelling",
                "用户纠正某个名字或词的写法时调用（「不是张山，是张珊」「珊是珊瑚的珊」「你把李雷听成李蕾了」）。"
                "right 写正确的完整写法；wrong 写被听错或写错的写法，可以几个，从用户的话或最近的对话里找，找不到就留空。"
                "只管写法，不管事实：用户说某件事不对（「不对，猫是三岁」）用 correct。",
                {"type": "object", "properties": {
                    "right": {"type": "string", "description": "正确写法，完整的词"},
                    "wrong": {"type": "array", "items": {"type": "string"}, "description": "听错或写错的写法"},
                    "note": {"type": "string", "description": "这是什么，如「同事的名字」，用户没说就留空"}},
                 "required": ["right"]},
                self.spelling,
            )
        if not self.memory:
            return tools or None
        return tools | {
            "remember": Skill(
                "remember",
                "用户明确要你记住一件关于自己或家人的长期事实（「记住…」「以后…」「总是…」）时调用。"
                "提醒、闹钟、待办、要在某个时间做的事不是事实，不要调用。用户在更正已经记住的某条时用 correct，不要用这个新增。"
                "text 写成一句以「这家人」为主语或主语清楚的事实，"
                "例如「家里养了一只两岁的猫」「这家人不吃香菜」。不记密码、验证码、证件号、卡号、电话号码。"
                "用户纠正后台任务该去哪个目录做（「这个应该去电脑维护那个目录做」「以后这类事去公司那个目录」）也用它记："
                "text 写成「<哪类事>去<目录>做」，「这个」「这类事」按最近的任务原话补全成一类事，"
                "例如「导出和整理聊天记录的事去电脑维护目录做」。「关于这家人」里已有同一类事的目录偏好时，不要调用 remember，改调 correct 改那条。",
                {"type": "object", "properties": {"text": {"type": "string", "description": "要记住的事实，一句话"}},
                 "required": ["text"]},
                self.remember,
            ),
            "forget": Skill(
                "forget",
                "用户要你忘掉某件事时调用。ids 填「关于这家人」里对应条目的编号，可以是多条。",
                {"type": "object", "properties": {"ids": {"type": "array", "items": {"type": "integer"},
                                                          "description": "要忘掉的记忆编号"}},
                 "required": ["ids"]},
                self.forget,
            ),
            "correct": Skill(
                "correct",
                "用户说之前记住的某条不对、要改（「不对，猫是三岁」「把不吃香菜改成不吃葱」）时调用。已记着「某类事去某目录做」、用户又说这类事（或「这个」）应该去另一个目录做时，也调用它改那条：id 填「关于这家人」里对应条目的编号，"
                "text 写改正后的完整一句话。只是某个名字或词写错、听错时用 spelling，不用这个。「关于这家人」里没有对应的条目时不要调用，也不要用 remember 新增，直接告诉用户之前没记过这件事。",
                {"type": "object", "properties": {"id": {"type": "integer", "description": "要改的记忆编号"},
                                                  "text": {"type": "string", "description": "改正后的事实，一句话"}},
                 "required": ["id", "text"]},
                self.correct,
            ),
            "recall": Skill(
                "recall",
                "用户问「你记得我什么」「你知道我们家什么」这类问题时调用，返回记住的全部事实。",
                {"type": "object", "properties": {}},
                self.recall,
            ),
        }

    def tools(self) -> dict[str, Skill]:
        return {
            "handle_request": Skill(
                "handle_request",
                "用户提出任何问题或要求时调用（查天气、算数、查资料、整理文档、执行任务等），把用户原话完整传进来。"
                "用户说「记住…」「忘掉…」、纠正某个名字的写法（「不是张山，是张珊」），或问「你记得我什么」时也必须调用，由后台去记或去忘，不要自己答应。"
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
        if self.tape:
            self.tape.append("task.finished", task.summary or task.error or "", task.session_id, task_id=task.id,
                             status="完成" if task.status == "done" else "失败", link=task.link)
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
