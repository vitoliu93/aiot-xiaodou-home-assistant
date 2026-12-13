"""Pick where a background task runs: one of the user's working directories, or the default task directory.

The user's directories carry their own rules (AGENTS.md) and skills. A text model reads the table, the facts
about the household (spoken corrections land there) and the request, and picks one or none."""

import json
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..memory import Memory
from ..telemetry import emit

Chat = Callable[[list[dict[str, str]]], Awaitable[str]]

PICK_PROMPT = """你给家用语音助手的后台挑工作目录。用户口述了一个任务，执行者会在选中的目录里启动，读那里的规则和工具。

可选目录（路径：什么事去这里做）：
{table}
{facts}
规则：
- 按任务要做的事选最合适的一个目录。用户不会提目录名，要从事情本身判断。
- 「关于这家人」里如果有用户说过的「某类事去某个目录做」，优先照办；同一类事有几条说法时，以排在后面的为准。
- 哪个都不合适（例如提醒、闹钟、和这些目录无关的事），path 写空字符串，在默认的空目录里做。
- 只输出 JSON：{{"path": "从上面原样抄一个路径，或空字符串", "why": "一句话理由"}}"""


@dataclass(frozen=True)
class Workdir:
    path: Path
    about: str


@dataclass
class Pick:
    path: Path | None  # None: the default task directory
    why: str = ""
    fallback: str | None = None  # none_fit | missing | error
    candidates: int = 0
    ms: float = 0.0


def load_workdirs(rows: Any) -> list[Workdir]:
    out = []
    for r in rows or []:
        if isinstance(r, dict) and r.get("path") and r.get("about"):
            out.append(Workdir(Path(str(r["path"])).expanduser(), str(r["about"]).strip()))
    return out


def parse_pick(text: str) -> tuple[str, str]:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("no JSON object in the reply")
    obj = json.loads(m.group(0))
    return str(obj.get("path") or "").strip(), str(obj.get("why") or "")


class Picker:
    def __init__(self, workdirs: list[Workdir], chat: Chat | None, memory: Memory | None = None) -> None:
        self.workdirs = workdirs
        self.chat = chat
        self.memory = memory

    def messages(self, request: str) -> list[dict[str, str]]:
        table = "\n".join(f"- {w.path}：{w.about}" for w in self.workdirs)
        facts = [f.text for f in sorted(self.memory.facts("active"), key=lambda f: f.fact)] if self.memory else []
        listing = ("\n关于这家人（含用户说过的目录偏好）：\n" + "\n".join(f"- {t}" for t in facts) + "\n") if facts else ""
        return [{"role": "system", "content": PICK_PROMPT.format(table=table, facts=listing)},
                {"role": "user", "content": f"任务原话：{request}"}]

    async def pick(self, request: str, task_id: int | None = None) -> Pick:
        t0 = time.monotonic()
        p = Pick(None, candidates=len(self.workdirs))
        if not self.workdirs or self.chat is None:
            p.fallback = "none_fit"
        else:
            try:
                path, p.why = parse_pick(await self.chat(self.messages(request)))
                match = [w.path for w in self.workdirs if path and Path(path).expanduser() == w.path]
                if match:
                    p.path = match[0]
                elif path:
                    raise ValueError(f"not in the table: {path}")
                else:
                    p.fallback = "none_fit"
            except Exception as e:
                p.fallback, p.why = "error", f"{type(e).__name__}: {e}"[:300]
        if p.path is not None and not p.path.is_dir():
            emit("task.workdir_missing", task_id=task_id, path=str(p.path))
            p.why = f"{p.path} 不存在；{p.why}"
            p.path, p.fallback = None, "missing"
        p.ms = (time.monotonic() - t0) * 1000
        emit("task.workdir", task_id=task_id, path=str(p.path) if p.path else None, candidates=p.candidates,
             ms=p.ms, fallback=p.fallback, why=p.why)
        return p
