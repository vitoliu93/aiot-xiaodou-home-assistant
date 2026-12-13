"""The tape: one append-only record of everything said and done, shared by every session.

The back-end agent (handle_request) reads the part after the last anchor as its context; an anchor
holds a summary of everything before it. The front-desk voice model gets only the last few turns.
"""

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA = """
create table if not exists tape (
    id integer primary key autoincrement,
    ts real not null,
    session_id text,
    kind text not null,
    text text not null default '',
    data text
);
create index if not exists tape_kind on tape(kind, id);
create trigger if not exists tape_no_update before update on tape
    begin select raise(abort, 'the tape is append-only'); end;
create trigger if not exists tape_no_delete before delete on tape
    begin select raise(abort, 'the tape is append-only'); end;
"""

# What each kind is. user / assistant / announce come from the front desk; the rest from the back end.
KINDS = {
    "user": "用户说的话（云端转写）",
    "assistant": "小豆的回复",
    "announce": "播完的任务播报",
    "request": "前台转给后台的请求",
    "route": "后台的难易判定",
    "tool": "快答调用的工具和结果",
    "answer": "后台的快答",
    "task.submitted": "交给后台执行者的任务",
    "task.finished": "任务做完或失败",
    "anchor": "锚点：之前记录的摘要，data.upto 是它覆盖到的最后一条",
}
SAY = ("user", "assistant", "announce")
TEXT_LIMIT = 300  # one entry's text in a context, in characters


@dataclass(frozen=True)
class Entry:
    id: int
    ts: float
    session_id: str | None
    kind: str
    text: str
    data: dict[str, Any]


def stamp(ts: float) -> str:
    t = time.localtime(ts)
    return f"{t.tm_mon}月{t.tm_mday}日 {t.tm_hour:02d}:{t.tm_min:02d}"


def clip(text: str, n: int = TEXT_LIMIT) -> str:
    return text if len(text) <= n else text[:n] + "…"


class Tape:
    def __init__(self, path: Path, readonly: bool = False) -> None:
        if readonly:
            self.db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(path)
            self.db.executescript(SCHEMA)
        self.memory = None  # memory.Memory: facts about the household
        self.front_chars = 600  # cap on the facts the front desk gets
        self.glossary = None  # glossary.Glossary: how misheard names are really written
        self.glossary_chars = 300  # cap on the glossary lines the front desk gets, apart from the facts

    def append(self, kind: str, text: str = "", session_id: str | None = None, **data: Any) -> int:
        cur = self.db.execute(
            "insert into tape (ts, session_id, kind, text, data) values (?, ?, ?, ?, ?)",
            (time.time(), session_id, kind, text, json.dumps(data, ensure_ascii=False) if data else None))
        self.db.commit()
        return cur.lastrowid

    def _entries(self, where: str = "", args: tuple = (), order: str = "id", limit: int | None = None) -> list[Entry]:
        sql = f"select id, ts, session_id, kind, text, data from tape {where} order by {order}"
        if limit is not None:
            sql += f" limit {int(limit)}"
        return [Entry(i, ts, sid, k, t, json.loads(d) if d else {}) for i, ts, sid, k, t, d in self.db.execute(sql, args)]

    def last_anchor(self) -> Entry | None:
        rows = self._entries("where kind = 'anchor'", order="id desc", limit=1)
        return rows[0] if rows else None

    def since_anchor(self) -> tuple[Entry | None, list[Entry]]:
        """The last anchor and every non-anchor entry after the point it summarizes."""
        anchor = self.last_anchor()
        upto = anchor.data.get("upto", anchor.id) if anchor else 0
        return anchor, self._entries("where id > ? and kind != 'anchor'", (upto,))

    def window(self, max_entries: int, max_chars: int) -> tuple[Entry | None, list[Entry], bool]:
        """Context for the back end: (anchor, newest entries that fit, whether older ones were left out).

        Without a usable anchor this is simply the last entries within the budget."""
        anchor, entries = self.since_anchor()
        out, chars = [], 0
        for e in reversed(entries):
            n = len(clip(e.text))
            if len(out) >= max_entries or (out and chars + n > max_chars):
                break
            out.append(e)
            chars += n
        out.reverse()
        return anchor, out, len(out) < len(entries)

    def recent_turns(self, turns: int) -> list[tuple[Entry | None, list[Entry]]]:
        """The last few exchanges for the front desk: (what the user said, what 小豆 said after it).

        An announcement with no user line before it is a turn of its own."""
        rows = self._entries(f"where kind in ({','.join('?' * len(SAY))})", SAY, order="id desc",
                             limit=turns * 6)
        rows.reverse()
        pairs: list[tuple[Entry | None, list[Entry]]] = []
        for e in rows:
            if e.kind == "user":
                pairs.append((e, []))
            elif pairs:
                pairs[-1][1].append(e)
            else:
                pairs.append((None, [e]))
        return pairs[-turns:] if turns > 0 else []

    def user_facts(self, stats: dict | None = None) -> list[str]:
        """Active facts about the household for the front desk: whole facts within front_chars."""
        if self.memory is None:
            return []
        facts, chars, left_out = self.memory.front(self.front_chars)
        if stats is not None:
            stats.update(facts=len(facts), chars=chars, left_out=left_out, limit=self.front_chars)
        return facts

    def terms(self, stats: dict | None = None) -> list[str]:
        """Glossary lines for the front desk, within glossary_chars."""
        if self.glossary is None:
            return []
        lines, chars, left_out = self.glossary.front(self.glossary_chars)
        if stats is not None:
            stats.update(terms=len(lines), chars=chars, left_out=left_out, limit=self.glossary_chars)
        return lines


def front_context(tape: Tape | None, turns: int, stats: dict | None = None, term_stats: dict | None = None) -> str:
    """Text added to the front desk's instructions when a session opens.
    stats gets the facts' count and size, term_stats the glossary's."""
    if tape is None:
        return ""
    parts = []
    facts = tape.user_facts(stats)
    if facts:
        parts.append("关于这家人（以前聊天时记下的，用来称呼和接话，不用主动念出来）：\n" + "\n".join(f"- {f}" for f in facts))
    terms = tape.terms(term_stats)
    if terms:
        parts.append("这些名字和词的正确写法（用户纠正过；转述用户的话、调用 handle_request 时照这个写）：\n"
                     + "\n".join(f"- {t}" for t in terms))
    lines = []
    for user, replies in tape.recent_turns(turns) if turns > 0 else []:
        first = user or replies[0]
        lines.append(f"（{stamp(first.ts)}）")
        if user:
            lines.append(f"用户：{clip(user.text, 200)}")
        for r in replies:
            lines.append(f"小豆{'（播报）' if r.kind == 'announce' else ''}：{clip(r.text, 200)}")
    if lines:
        parts.append("最近几轮对话，只用来接上话题：\n" + "\n".join(lines))
    if not parts:
        return ""
    return ("\n\n" + "\n\n".join(parts)
            + "\n天气、新闻、时间、价格这类会变的事，历史里的答案已经过时，要重新调用 handle_request 查，不要照搬。")


def render(e: Entry) -> tuple[str, str]:
    """One entry as an Ark chat message (role, content) for the back end."""
    t = f"[{stamp(e.ts)}] "
    if e.kind == "user":
        return "user", t + clip(e.text)
    if e.kind == "assistant":
        return "assistant", t + clip(e.text)
    if e.kind == "announce":
        return "assistant", t + "（播报）" + clip(e.text)
    if e.kind == "request":
        return "user", t + "（前台转来的请求）" + clip(e.text)
    if e.kind == "route":
        return "assistant", t + f"（判定：{e.text}）"
    if e.kind == "tool":
        return "assistant", t + f"（调用 {e.data.get('name', '')}：{clip(e.text, 200)}）"
    if e.kind == "answer":
        return "assistant", t + clip(e.text)
    if e.kind == "task.submitted":
        return "assistant", t + f"（交给后台任务 #{e.data.get('task_id')}：{clip(e.text, 120)}）"
    if e.kind == "task.finished":
        return "assistant", t + f"（任务 #{e.data.get('task_id')} {e.data.get('status', '')}：{clip(e.text, 200)}）"
    return "assistant", t + clip(e.text)


def back_messages(anchor: Entry | None, entries: list[Entry]) -> list[dict[str, str]]:
    """History for the back end as chat messages; neighbours with the same role are merged."""
    msgs: list[dict[str, str]] = []
    if anchor and anchor.text:
        msgs.append({"role": "system", "content": f"更早的记录摘要（到 {stamp(anchor.ts)}）：{anchor.text}"})
    for e in entries:
        if e.kind == "route":  # bookkeeping; shown to the model it gets copied into spoken answers
            continue
        role, content = render(e)
        if msgs and msgs[-1]["role"] == role:
            msgs[-1]["content"] += "\n" + content
        else:
            msgs.append({"role": role, "content": content})
    return msgs


def summary_source(anchor: Entry | None, entries: list[Entry]) -> str:
    parts = [f"之前的摘要：{anchor.text}"] if anchor and anchor.text else []
    parts += [f"{r}：{c}" for r, c in (render(e) for e in entries)]
    return "\n".join(parts)
