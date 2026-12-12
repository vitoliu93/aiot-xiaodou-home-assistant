"""User memory: facts about the household, distilled from the tape.

Facts live in tasks.db next to the tape. Every change adds a version row; nothing is updated or
deleted, so old versions and retired facts stay readable and can be restored. The current state of
fact N is its newest row.

Three ways in:
- explicit: the user said 「记住」. handle_request writes it at once (remember tool).
- stated: a stable fact the user stated directly. The dream adds it as active.
- habit: a pattern seen in what the user asks. The dream adds it as a candidate; it becomes active
  when its evidence covers two different dates.
"""

import json
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .tape import Entry, Tape, clip, stamp
from .telemetry import emit

SCHEMA = """
create table if not exists facts (
    id integer primary key autoincrement,
    fact integer not null,
    ts real not null,
    text text not null,
    kind text not null,
    status text not null,
    sources text not null default '[]',
    dates text not null default '[]',
    op text not null,
    by text not null,
    note text
);
create index if not exists facts_fact on facts(fact, id);
create trigger if not exists facts_no_update before update on facts
    begin select raise(abort, 'fact versions are append-only'); end;
create trigger if not exists facts_no_delete before delete on facts
    begin select raise(abort, 'fact versions are append-only'); end;
create table if not exists memory_state (key text primary key, value text not null);
create table if not exists memory_test_sessions (session_id text primary key, ts real not null, note text);
"""

KINDS = ("explicit", "stated", "habit")
ORDER = {k: i for i, k in enumerate(KINDS)}  # the front desk gets explicit facts first
DREAM_KINDS = ("user", "assistant", "announce")  # what the dream reads; anchors and back-end rows stay out
FRONT_CHARS = 600
HABIT_DATES = 2
MAX_RETIRE_SHARE = 0.25

SENSITIVE_WORDS = re.compile(
    r"密码|口令|验证码|校验码|动态码|身份证|证件号|护照号|银行卡|信用卡|卡号|安全码|支付码|"
    r"(?<![a-z])(?:cvv|pin|wi-?fi|wlan)(?![a-z])",
    re.I)
LONG_NUMBER = re.compile(r"\d(?:[\s-]?\d){5,}")  # six or more digits: codes, card, id and phone numbers
DATE = re.compile(r"\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}日?")


def sensitive(text: str) -> str | None:
    """Why a text must not be kept, or None. Runs in code on every write, whatever the prompt said."""
    if m := SENSITIVE_WORDS.search(text):
        return f"word:{m.group(0)}"
    if LONG_NUMBER.search(DATE.sub("", text)):
        return "number"
    return None


def mask(text: str) -> str:
    """Dream input: lines with secrets are not shown to the model at all."""
    return "（含敏感内容，已略去）" if sensitive(text) else text


def day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


@dataclass(frozen=True)
class Fact:
    fact: int
    version: int
    ts: float
    text: str
    kind: str
    status: str  # active | candidate | retired
    sources: list[int]
    dates: list[str]
    op: str
    by: str
    note: str | None = None


class Memory:
    def __init__(self, path: Path, readonly: bool = False) -> None:
        if readonly:
            self.db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(path)
            self.db.executescript(SCHEMA)
        self.readonly = readonly
        self._batch = False  # inside Dreamer.apply: one commit at the end

    # ---- read
    def _rows(self, where: str = "", args: tuple = ()) -> list[Fact]:
        sql = ("select fact, id, ts, text, kind, status, sources, dates, op, by, note from facts f "
               f"where id = (select max(id) from facts where fact = f.fact) {where} order by fact")
        try:
            rows = self.db.execute(sql, args).fetchall()
        except sqlite3.OperationalError:  # read-only view of a db made before memory existed
            return []
        return [Fact(r[0], r[1], r[2], r[3], r[4], r[5], json.loads(r[6]), json.loads(r[7]), r[8], r[9], r[10])
                for r in rows]

    def facts(self, *statuses: str) -> list[Fact]:
        if not statuses:
            return self._rows()
        return self._rows(f"and status in ({','.join('?' * len(statuses))})", statuses)

    def get(self, fact: int) -> Fact | None:
        rows = self._rows("and fact = ?", (fact,))
        return rows[0] if rows else None

    def history(self, fact: int) -> list[Fact]:
        rows = self.db.execute("select fact, id, ts, text, kind, status, sources, dates, op, by, note from facts "
                               "where fact = ? order by id", (fact,)).fetchall()
        return [Fact(r[0], r[1], r[2], r[3], r[4], r[5], json.loads(r[6]), json.loads(r[7]), r[8], r[9], r[10])
                for r in rows]

    def front(self, limit: int = FRONT_CHARS) -> tuple[list[str], int, int]:
        """Active facts for the front desk, whole facts only: (texts, chars, facts left out for lack of room)."""
        active = sorted(self.facts("active"), key=lambda f: (ORDER.get(f.kind, 9), f.fact))
        out, chars = [], 0
        for f in active:
            if chars + len(f.text) > limit:
                continue
            out.append(f.text)
            chars += len(f.text)
        return out, chars, len(active) - len(out)

    def active_chars(self) -> int:
        return sum(len(f.text) for f in self.facts("active"))

    def state(self, key: str, default: str | None = None) -> str | None:
        try:
            row = self.db.execute("select value from memory_state where key = ?", (key,)).fetchone()
        except sqlite3.OperationalError:
            return default
        return row[0] if row else default

    def cursor(self) -> int:
        return int(self.state("cursor", "0"))

    def test_sessions(self) -> set[str]:
        try:
            return {r[0] for r in self.db.execute("select session_id from memory_test_sessions")}
        except sqlite3.OperationalError:
            return set()

    # ---- write (each call commits unless inside a batch)
    def _insert(self, fact: int | None, text: str, kind: str, status: str, sources: list[int], dates: list[str],
                op: str, by: str, note: str | None = None) -> int:
        if fact is None:
            fact = (self.db.execute("select coalesce(max(fact), 0) + 1 from facts").fetchone()[0])
        self.db.execute(
            "insert into facts (fact, ts, text, kind, status, sources, dates, op, by, note) values (?,?,?,?,?,?,?,?,?,?)",
            (fact, time.time(), text, kind, status, json.dumps(sorted(set(sources))), json.dumps(sorted(set(dates))),
             op, by, note))
        if not self._batch:
            self.db.commit()
        emit("memory.fact", op=op, fact=fact, fact_kind=kind, status=status, text=text, by=by)
        return fact

    def add(self, text: str, kind: str, sources: list[int], dates: list[str], by: str,
            status: str | None = None, note: str | None = None) -> int:
        if kind not in KINDS:
            raise ValueError(f"unknown kind {kind}")
        if reason := sensitive(text):
            emit("memory.filtered", text_chars=len(text), reason=reason, by=by)
            raise ValueError("sensitive")
        if status is None:
            status = "candidate" if kind == "habit" and len(set(dates)) < HABIT_DATES else "active"
        return self._insert(None, text, kind, status, sources, dates, "add", by, note)

    def revise(self, fact: int, text: str, sources: list[int], dates: list[str], by: str, note: str | None = None) -> None:
        f = self.get(fact)
        if f is None or f.status == "retired":
            raise ValueError(f"no live fact {fact}")
        if reason := sensitive(text):
            emit("memory.filtered", text_chars=len(text), reason=reason, by=by)
            raise ValueError("sensitive")
        self._insert(fact, text, f.kind, f.status, f.sources + sources, f.dates + dates, "revise", by, note)

    def support(self, fact: int, sources: list[int], dates: list[str], by: str) -> bool:
        """New evidence for a candidate. Returns True when it becomes active."""
        f = self.get(fact)
        if f is None or f.status != "candidate":
            raise ValueError(f"no candidate {fact}")
        all_dates = sorted(set(f.dates + dates))
        status = "active" if len(all_dates) >= HABIT_DATES else "candidate"
        self._insert(fact, f.text, f.kind, status, f.sources + sources, all_dates,
                     "promote" if status == "active" else "support", by)
        return status == "active"

    def retire(self, fact: int, by: str, note: str | None = None) -> Fact:
        f = self.get(fact)
        if f is None or f.status == "retired":
            raise ValueError(f"no live fact {fact}")
        self._insert(fact, f.text, f.kind, "retired", f.sources, f.dates, "retire", by, note)
        return f

    def restore(self, fact: int, by: str) -> Fact:
        """Brings back the last live version of a retired fact."""
        live = [v for v in self.history(fact) if v.status != "retired"]
        cur = self.get(fact)
        if not live or cur is None or cur.status != "retired":
            raise ValueError(f"fact {fact} is not retired")
        v = live[-1]
        self._insert(fact, v.text, v.kind, v.status, v.sources, v.dates, "restore", by)
        return v

    def merge(self, ids: list[int], text: str, by: str) -> int:
        """Rewrites the first fact as text and retires the rest. Returns the fact that stays."""
        ids = list(dict.fromkeys(ids))
        facts = [self.get(i) for i in ids]
        if len(ids) < 2 or any(f is None or f.status != "active" for f in facts):
            raise ValueError("merge needs two or more active facts")
        if reason := sensitive(text):
            emit("memory.filtered", text_chars=len(text), reason=reason, by=by)
            raise ValueError("sensitive")
        first, rest = ids[0], ids[1:]
        batch, self._batch = self._batch, True
        try:
            self.revise(first, text, [s for f in facts[1:] for s in f.sources], [d for f in facts[1:] for d in f.dates],
                        by, note=f"合并了 {','.join(map(str, rest))}")
            for i in rest:
                self.retire(i, by, f"合并进 {first}")
            if not batch:
                self.db.commit()
        except Exception:
            if not batch:
                self.db.rollback()
            raise
        finally:
            self._batch = batch
        return first

    def set_state(self, key: str, value: str) -> None:
        self.db.execute("insert into memory_state (key, value) values (?, ?) "
                        "on conflict(key) do update set value = excluded.value", (key, value))

    def mark_test(self, session_ids: list[str], note: str = "") -> list[str]:
        new = [s for s in session_ids if s not in self.test_sessions()]
        self.db.executemany("insert or ignore into memory_test_sessions (session_id, ts, note) values (?, ?, ?)",
                            [(s, time.time(), note) for s in session_ids])
        self.db.commit()
        for s in new:
            emit("memory.test_session", marked=s, note=note)
        return new

    def commit(self) -> None:
        self.db.commit()

    def rollback(self) -> None:
        self.db.rollback()


# ---- the dream

DREAM_PROMPT = """你在整理家用语音助手「小豆」对一家人的长期记忆。设备分不清是谁在说话，家里的大人和孩子都会用它，所以事实按「这家人」记，主语写清楚（例如「家里养了一只两岁的猫」「这家人住在广州」），不要猜是谁说的。

规则：
1. 只记对话里有依据的事：每条操作都要在 sources 里写出依据的对话编号，只能用下面「新对话」里「用户」说的那几行的编号。
2. 不从话题、语气推断性格、情绪、能力或水平。
3. 一次性的请求不是长期偏好。只有用户说了「总是」「以后」「每次」「记住」这类词才算。
4. 问天气、新闻、价格这类会变的事，只说明问过，不是事实；天气的具体数值不记。
5. 密码、验证码、证件号、银行卡号、Wi-Fi 密码、电话号码一律不记。
6. 小豆自己说的话不是依据，只用来理解用户的话。转写可能有错字，拿不准的不记。
7. 宁缺毋滥。没有值得长期记住的，就返回空的 ops。

事实分两类：
- stated：用户直接说出的稳定事实，如称呼、家庭成员、住在哪、忌口、明确的喜欢和讨厌。依据必须是用户亲口说出这件事本身（例如「我们家住在广州」「我不吃香菜」）。问某地的天气、让小豆做某件事，都不能当 stated：问广州天气不等于住在广州，最多是 habit 候选。
- habit：从用户反复的行为归纳出的习惯，如常问某个城市的天气。习惯先做候选，在两个不同日期都有依据才生效。新对话里又出现了已有候选的依据时，用 support 把依据补上，不要重复新增。

可用的操作（只输出一个 JSON 对象，不要别的文字）：
{"ops": [
  {"op": "add", "type": "stated" 或 "habit", "text": "一句话的事实，不超过 40 字", "sources": [对话编号]},
  {"op": "revise", "id": 事实编号, "text": "改写后的事实", "sources": [对话编号]},
  {"op": "support", "id": 候选编号, "sources": [对话编号]},
  {"op": "retire", "id": 事实编号, "sources": [对话编号], "reason": "为什么停用"},
  {"op": "merge", "ids": [事实编号, ...], "text": "合并后的一句话"}
]}
revise 用于用户更正了旧事实（例如搬家），必须有用户的话做依据。retire 必须有用户的话做依据。
merge 把几条意思相近的生效事实合成一条，不需要新依据，原来的依据会保留；只在总长超出上限或条目重复时用，合并后不能丢掉原来的意思。

生效的事实总长上限 {limit} 字，现在 {used} 字。{over}"""


@dataclass
class Plan:
    """What one dream would do. dry_run plans are printed, never applied."""
    upto: int  # cursor after this run
    entries: int  # tape entries read
    used: int  # entries shown to the model (not test sessions)
    test_skipped: int
    ops: list[dict[str, Any]] = field(default_factory=list)  # validated, in order
    dropped: list[dict[str, Any]] = field(default_factory=list)  # with "why"
    rejected: str | None = None
    raw: str = ""


Chat = Callable[[list[dict[str, str]]], Awaitable[str]]
ARK_URL = "https://ark.cn-beijing.volces.com/api/v3/chat/completions"


def ark_chat(api_key: str, model: str, reasoning_effort: str = "none") -> Chat:
    async def chat(messages: list[dict[str, str]]) -> str:
        import httpx
        async with httpx.AsyncClient(timeout=120) as c:
            r = await c.post(ARK_URL, headers={"Authorization": f"Bearer {api_key}"}, json={
                "model": model, "reasoning_effort": reasoning_effort, "max_tokens": 1500,
                "messages": messages})
            r.raise_for_status()
            return r.json()["choices"][0]["message"].get("content") or ""
    return chat


def parse_ops(text: str) -> list[dict[str, Any]]:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("no JSON object in the reply")
    ops = json.loads(m.group(0)).get("ops", [])
    if not isinstance(ops, list):
        raise ValueError("ops is not a list")
    return [o for o in ops if isinstance(o, dict)]


class Dreamer:
    def __init__(self, memory: Memory, tape: Tape, chat: Chat, front_chars: int = FRONT_CHARS,
                 batch: int = 200) -> None:
        self.memory = memory
        self.tape = tape
        self.chat = chat
        self.front_chars = front_chars
        self.batch = batch

    def pending(self) -> bool:
        """New tape entries after the cursor and after the last attempt."""
        after = max(self.memory.cursor(), int(self.memory.state("attempted", "0")))
        kinds = ",".join("?" * len(DREAM_KINDS))
        row = self.tape.db.execute(f"select max(id) from tape where id > ? and kind in ({kinds})",
                                   (after, *DREAM_KINDS)).fetchone()
        return bool(row and row[0])

    def _input(self) -> tuple[list[Entry], list[Entry], int]:
        kinds = ",".join("?" * len(DREAM_KINDS))
        entries = self.tape._entries(f"where id > ? and kind in ({kinds})", (self.memory.cursor(), *DREAM_KINDS),
                                     limit=self.batch)
        tests = self.memory.test_sessions()
        used = [e for e in entries if e.session_id not in tests]
        return entries, used, len(entries) - len(used)

    def _messages(self, used: list[Entry]) -> list[dict[str, str]]:
        used_chars = self.memory.active_chars()
        over = (f"已经超出上限 {used_chars - self.front_chars} 字：用 revise 合并相近的条目、retire 被合并掉的，让总长回到上限以内。"
                if used_chars > self.front_chars else "")
        system = (DREAM_PROMPT.replace("{limit}", str(self.front_chars)).replace("{used}", str(used_chars))
                  .replace("{over}", over))
        facts = [f"[{f.fact}] ({'候选' if f.status == 'candidate' else '生效'}，{f.kind}，依据日期 {'、'.join(f.dates) or '-'}) {f.text}"
                 for f in self.memory.facts("active", "candidate")]
        who = {"user": "用户", "assistant": "小豆", "announce": "小豆（播报）"}
        lines = [f"#{e.id} [{stamp(e.ts)}] {who[e.kind]}：{clip(mask(e.text), 200)}" for e in used]
        user = ("已有的事实：\n" + ("\n".join(facts) if facts else "（还没有）")
                + "\n\n新对话：\n" + "\n".join(lines))
        return [{"role": "system", "content": system}, {"role": "user", "content": user}]

    async def plan(self) -> Plan:
        entries, used, skipped = self._input()
        p = Plan(upto=entries[-1].id if entries else self.memory.cursor(), entries=len(entries), used=len(used),
                 test_skipped=skipped)
        if not any(e.kind == "user" for e in used):
            return p
        p.raw = await self.chat(self._messages(used))
        try:
            ops = parse_ops(p.raw)
        except (ValueError, json.JSONDecodeError) as e:
            p.rejected = f"bad reply: {e}"
            return p
        self._validate(ops, used, p)
        return p

    def _validate(self, ops: list[dict[str, Any]], used: list[Entry], p: Plan) -> None:
        evidence = {e.id: e for e in used if e.kind == "user"}
        live = {f.fact: f for f in self.memory.facts("active", "candidate")}
        texts = {f.text for f in live.values()}
        retiring: set[int] = set()
        for o in ops:
            op = o.get("op")
            src = [s for s in o.get("sources") or [] if isinstance(s, int) and s in evidence]
            dates = sorted({day(evidence[s].ts) for s in src})
            fid = o.get("id")
            text = (o.get("text") or "").strip()
            why = None
            if op == "merge":
                ids = [i for i in o.get("ids") or [] if isinstance(i, int)]
                if len(set(ids)) < 2 or any(i not in live or live[i].status != "active" or i in retiring for i in ids):
                    why = "merge needs two or more live active facts"
                elif not text:
                    why = "no text"
                elif r := sensitive(text):
                    why = f"sensitive:{r}"
                    emit("memory.filtered", text_chars=len(text), reason=r, by="dream")
                if why:
                    p.dropped.append({**o, "why": why})
                    continue
                ids = list(dict.fromkeys(ids))
                retiring.update(ids[1:])
                p.ops.append({"op": "merge", "ids": ids, "text": text})
                continue
            if op not in ("add", "revise", "support", "retire"):
                why = "unknown op"
            elif op in ("add", "revise") and not text:
                why = "no text"
            elif op in ("add", "revise") and (r := sensitive(text)):
                why = f"sensitive:{r}"
                emit("memory.filtered", text_chars=len(text), reason=r, by="dream")
            elif op == "add" and o.get("type") not in ("stated", "habit"):
                why = "bad type"
            elif op == "add" and text in texts:
                why = "duplicate"
            elif op != "add" and fid not in live:
                why = "no such fact"
            elif op == "support" and live[fid].status != "candidate":
                why = "not a candidate"
            elif op in ("revise", "retire", "support") and fid in retiring:
                why = "already retiring"
            elif not src:
                why = "no evidence in the user's words"
            if why:
                p.dropped.append({**o, "why": why})
                continue
            o = {**o, "sources": src, "dates": dates, "text": text}
            if op == "add":
                texts.add(text)
            if op == "retire":
                retiring.add(fid)
            p.ops.append(o)
        active = len(self.memory.facts("active"))
        # Facts merged away count too: a merge rewrites what the front desk hears.
        n = sum(1 for o in p.ops if o["op"] == "retire" and live[o["id"]].status == "active")
        n += sum(len(o["ids"]) - 1 for o in p.ops if o["op"] == "merge")
        if n and n > active * MAX_RETIRE_SHARE:
            p.rejected = f"would retire {n} of {active} active facts (limit {MAX_RETIRE_SHARE:.0%})"

    def apply(self, p: Plan) -> dict[str, int]:
        counts: dict[str, int] = {}
        m = self.memory
        m._batch = True
        try:
            for o in p.ops:
                op = o["op"]
                if op == "add":
                    m.add(o["text"], o["type"], o["sources"], o["dates"], "dream")
                elif op == "revise":
                    m.revise(o["id"], o["text"], o["sources"], o["dates"], "dream")
                elif op == "support":
                    if m.support(o["id"], o["sources"], o["dates"], "dream"):
                        counts["promote"] = counts.get("promote", 0) + 1
                elif op == "retire":
                    m.retire(o["id"], "dream", o.get("reason"))
                elif op == "merge":
                    m.merge(o["ids"], o["text"], "dream")
                counts[op] = counts.get(op, 0) + 1
            m.set_state("cursor", str(p.upto))
            m.commit()
        except Exception:
            m.rollback()
            raise
        finally:
            m._batch = False
        return counts

    async def keep(self, busy: Callable[[], bool], idle_s: float, poll_s: float = 30) -> None:
        """Dreams once at start, then whenever no session has run for idle_s and the tape has new entries."""
        import asyncio
        import logging
        log = logging.getLogger(__name__)

        async def attempt(reason: str) -> None:
            if not self.pending():
                return
            try:
                await self.run(reason)
            except Exception as e:  # the next idle spell tries again
                log.warning("dream failed: %s", e)

        await attempt("startup")
        last_try = time.time()
        while True:
            await asyncio.sleep(poll_s)
            if busy() or not self.pending():
                continue
            newest = self.tape.db.execute("select max(ts) from tape").fetchone()[0] or 0
            if time.time() - max(newest, last_try) >= idle_s:  # quiet since the last words and the last try
                await attempt("idle")
                last_try = time.time()

    async def run(self, reason: str = "manual") -> Plan:
        t0 = time.monotonic()
        emit("memory.dream.start", reason=reason, cursor=self.memory.cursor())
        try:
            p = await self.plan()
        except Exception as e:
            emit("memory.dream.end", ok=False, reason=reason, error=f"{type(e).__name__}: {e}"[:300],
                 ms=(time.monotonic() - t0) * 1000)
            raise
        self.memory.set_state("attempted", str(p.upto))
        if p.rejected:
            self.memory.commit()  # the cursor stays; this batch is not retried until new entries arrive
            emit("memory.dream.rejected", reason=p.rejected, ops=len(p.ops), upto=p.upto)
            emit("memory.dream.end", ok=False, reason=reason, rejected=p.rejected, ms=(time.monotonic() - t0) * 1000)
            return p
        counts = self.apply(p)
        emit("memory.dream.end", ok=True, reason=reason, entries=p.entries, used=p.used, test_skipped=p.test_skipped,
             dropped=len(p.dropped), upto=p.upto, active_chars=self.memory.active_chars(),
             ms=(time.monotonic() - t0) * 1000, **counts)
        return p
