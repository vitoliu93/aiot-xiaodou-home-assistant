"""Run complex tasks with headless Claude Code, several at once (tasks.max_parallel)."""

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from pathlib import Path

from ..telemetry import emit
from .store import Task, TaskStore
from .workdirs import Picker

log = logging.getLogger(__name__)

DEFAULT_PARALLEL = 3
DEFAULT_COMMAND = ["claude", "-p", "--output-format", "stream-json", "--verbose", "--dangerously-skip-permissions"]

PROMPT = """你是家用语音助手「小豆」的后台执行者。用户用语音提出了下面的任务，请独立完成，不要向用户提问；信息不全时按最合理的理解去做，并在结果里说明你的假设。

用户原话：{request}
{context}
要求：
- 需要上网时自己搜索和阅读网页；需要保存到 Google Doc 时用 Google Docs / Google Drive 工具新建文档。
{place}
- 没人在旁边看着你做。对外发送（发消息、发邮件、投递、发布、推送）、删除、修改线上数据这类做了撤不回的事，除非用户原话明确要求，否则不做：把要发的内容准备好放进产物目录，在结果里说清下一步要用户做什么。
- 完成后，最后一条消息只写给用户听的结果摘要：中文、口语化、不超过 80 字。
- 如果产出了文档或网页链接，摘要后另起一行写：LINK: <链接>
"""

STREAM_LINE_LIMIT = 64 * 1024 * 1024  # stream-json lines carry whole tool results

LINK_RE = re.compile(r"^LINK:\s*(\S+)\s*$", re.M)


DEFAULT_PLACE = "- 当前工作目录是本任务专用目录，临时文件和产物都放这里。"
USER_PLACE = """- 当前工作目录 {cwd} 是用户自己的目录，放着这类事的规则和工具。按这个目录的规则做事，规则里提到的 skill、脚本和步骤都可以用。
- 不要在当前目录留临时文件。临时文件和要交给用户的产物放 {outdir}；只有当前目录的规则要求写在这里的内容（例如它规定的记录文件），才写在这里。"""


def prompt(request: str, context: str = "", cwd: Path | None = None, outdir: Path | None = None) -> str:
    extra = f"\n最近的对话和记录（帮你理解原话里的指代，不是新任务）：\n{context}\n" if context else ""
    place = USER_PLACE.format(cwd=cwd, outdir=outdir) if cwd and outdir and cwd != outdir else DEFAULT_PLACE
    return PROMPT.format(request=request, context=extra, place=place)


def parse_result(text: str) -> tuple[str, str | None]:
    m = LINK_RE.search(text)
    link = m.group(1) if m else None
    summary = LINK_RE.sub("", text).strip()
    return summary, link


class Runner:
    def __init__(self, store: TaskStore, workdir: Path, on_finished: Callable[[Task], Awaitable[None]],
                 command: list[str] | None = None, max_parallel: int = DEFAULT_PARALLEL, timeout_s: float = 3600,
                 picker: Picker | None = None) -> None:
        self.store = store
        self.workdir = workdir
        self.on_finished = on_finished
        self.command = command or DEFAULT_COMMAND
        self.sem = asyncio.Semaphore(max_parallel)
        self.timeout_s = timeout_s
        self.wake = asyncio.Event()
        self.running: set[asyncio.Task] = set()
        self.contexts: dict[int, str] = {}  # task id -> recent conversation from the tape, for the prompt
        self.picker = picker  # None: every task runs in its own directory under workdir
        self.picks: dict[int, asyncio.Task] = {}  # task id -> its workdir pick, started on submit

    def submit(self, request: str, session_id: str | None = None, context: str = "") -> Task:
        task = self.store.add(request, session_id)
        if context:
            self.contexts[task.id] = context
        if self.picker:
            try:
                self.picks[task.id] = asyncio.get_running_loop().create_task(self._pick(task))
            except RuntimeError:
                pass  # no loop yet: the run picks before it starts
        self.wake.set()
        return task

    async def _pick(self, task: Task) -> None:
        assert self.picker
        p = await self.picker.pick(task.request, task.id)
        why = f"[{p.fallback}] {p.why}".strip() if p.fallback else p.why
        self.store.set_workdir(task.id, str(p.path) if p.path else None, why)

    async def _cwd(self, task: Task, outdir: Path) -> Path:
        pending = self.picks.pop(task.id, None)
        if pending:
            await pending
        elif self.picker and task.workdir is None and task.workdir_why is None:
            await self._pick(task)
        chosen = self.store.get(task.id).workdir
        if not chosen:
            return outdir
        if not Path(chosen).is_dir():  # removed since the pick
            emit("task.workdir_missing", task_id=task.id, path=chosen)
            self.store.set_workdir(task.id, None, f"[missing] {chosen} 不存在")
            return outdir
        return Path(chosen)

    async def loop(self) -> None:
        while True:
            await self.sem.acquire()
            task = self.store.next_queued()
            if task is None:
                self.sem.release()
                self.wake.clear()
                await self.wake.wait()
                continue
            self.store.start(task.id)
            t = asyncio.create_task(self._run(task))
            self.running.add(t)
            t.add_done_callback(self.running.discard)

    async def _run(self, task: Task) -> None:
        d = self.workdir / str(task.id)
        d.mkdir(parents=True, exist_ok=True)
        result: dict = {}
        try:
            cwd = await self._cwd(task, d)
            log.info("task %d started in %s: %s", task.id, cwd, task.request)
            emit("task.started", task_id=task.id, cwd=str(cwd))
            result = await asyncio.wait_for(self._exec(task, d, cwd), self.timeout_s)
            if result.get("is_error"):
                self.store.fail(task.id, str(result.get("result") or result.get("subtype") or "执行出错")[:500])
            else:
                summary, link = parse_result(result.get("result") or "")
                self.store.finish(task.id, summary or "做完了。", link)
        except asyncio.TimeoutError:
            self.store.fail(task.id, f"超过 {int(self.timeout_s // 60)} 分钟没做完")
        except Exception as e:
            log.exception("task %d crashed", task.id)
            self.store.fail(task.id, f"{type(e).__name__}: {e}"[:500])
        finally:
            self.sem.release()
        done = self.store.get(task.id)
        log.info("task %d %s: %s", task.id, done.status, done.summary or done.error)
        emit("task.finished", task_id=task.id, status=done.status,
             duration_s=(done.finished_at or 0) - (done.started_at or 0), cost_usd=result.get("total_cost_usd"),
             num_turns=result.get("num_turns"), link=done.link, error=done.error)
        try:
            await self.on_finished(done)
        except Exception:
            log.exception("on_finished failed for task %d", task.id)

    async def _exec(self, task: Task, d: Path, cwd: Path | None = None) -> dict:
        cwd = cwd or d
        proc = await asyncio.create_subprocess_exec(
            *self.command, prompt(task.request, self.contexts.pop(task.id, ""), cwd, d), cwd=cwd,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            limit=STREAM_LINE_LIMIT,
        )
        result: dict = {}
        try:
            with open(d / "stream.jsonl", "wb") as f:
                async for line in proc.stdout:
                    f.write(line)
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    if ev.get("type") == "result":
                        result = ev
            await proc.wait()
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        if not result:
            return {"is_error": True, "result": f"执行者没有返回结果（退出码 {proc.returncode}）"}
        return result
