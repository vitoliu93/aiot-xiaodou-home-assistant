import asyncio
import sqlite3

import pytest

from xiaodou_host.tape import Tape, back_messages, front_context
from xiaodou_host.tasks import frontdesk as fd_mod
from xiaodou_host.tasks.frontdesk import FrontDesk
from xiaodou_host.tasks.runner import Runner, prompt
from xiaodou_host.tasks.store import TaskStore


@pytest.fixture
def tape(tmp_path):
    return Tape(tmp_path / "tasks.db")


async def done(task):
    pass


def test_append_only(tape):
    i = tape.append("user", "北京天气怎么样", "s1")
    assert tape.append("assistant", "北京晴", "s1") == i + 1
    with pytest.raises(sqlite3.DatabaseError):
        tape.db.execute("update tape set text = 'x' where id = ?", (i,))
    with pytest.raises(sqlite3.DatabaseError):
        tape.db.execute("delete from tape")
    assert [e.text for e in tape._entries()] == ["北京天气怎么样", "北京晴"]


def test_tape_shares_tasks_db_with_tasks(tmp_path):
    store = TaskStore(tmp_path / "tasks.db")
    tape = Tape(tmp_path / "tasks.db")
    store.add("写日报")
    tape.append("request", "写日报")
    assert store.get(1).request == "写日报" and len(tape._entries()) == 1


def test_window_after_anchor_and_budget(tape):
    for i in range(6):
        tape.append("user", f"问题{i}")
    anchor, entries, cut = tape.window(max_entries=40, max_chars=4000)
    assert anchor is None and len(entries) == 6 and not cut
    tape.append("anchor", "用户问过问题0到3", upto=4)
    tape.append("user", "问题6")
    anchor, entries, cut = tape.window(max_entries=40, max_chars=4000)
    assert anchor.text == "用户问过问题0到3"
    assert [e.text for e in entries] == ["问题4", "问题5", "问题6"] and not cut
    anchor, entries, cut = tape.window(max_entries=2, max_chars=4000)
    assert [e.text for e in entries] == ["问题5", "问题6"] and cut
    anchor, entries, cut = tape.window(max_entries=40, max_chars=5)
    assert [e.text for e in entries] == ["问题6"] and cut  # character budget, newest first


def test_window_without_anchor_is_last_entries(tape):
    for i in range(50):
        tape.append("user", f"q{i}")
    anchor, entries, cut = tape.window(max_entries=10, max_chars=4000)
    assert anchor is None and cut and [e.text for e in entries] == [f"q{i}" for i in range(40, 50)]


def test_back_messages_merge_roles_and_carry_summary(tape):
    tape.append("anchor", "用户家住北京", upto=0)
    tape.append("user", "北京天气")
    tape.append("request", "北京今天天气")
    tape.append("tool", '{"weather": "晴"}', name="get_current_weather")
    tape.append("assistant", "北京晴")
    anchor, entries, _ = tape.window(40, 4000)
    msgs = back_messages(anchor, entries)
    assert msgs[0]["role"] == "system" and "用户家住北京" in msgs[0]["content"]
    assert [m["role"] for m in msgs[1:]] == ["user", "assistant"]
    assert "北京天气" in msgs[1]["content"] and "前台转来的请求" in msgs[1]["content"]
    assert "get_current_weather" in msgs[2]["content"] and "北京晴" in msgs[2]["content"]


def test_front_turns_pairing(tape):
    tape.append("announce", "日报写好了")  # no user line before it: a turn of its own
    for i in range(7):
        tape.append("user", f"问{i}")
        tape.append("request", f"请求{i}")  # back-end entries stay out of the front context
        tape.append("assistant", f"答{i}")
    turns = tape.recent_turns(5)
    assert [(u.text, [r.text for r in rs]) for u, rs in turns] == [(f"问{i}", [f"答{i}"]) for i in range(2, 7)]
    text = front_context(tape, 5)
    assert "用户：问6" in text and "小豆：答6" in text and "问1" not in text and "请求" not in text
    assert "重新调用 handle_request" in text
    assert front_context(tape, 0) == "" and front_context(None, 5) == ""


def test_front_turns_keep_announcement_turn(tape):
    tape.append("announce", "日报写好了")
    tape.append("user", "好的")
    turns = tape.recent_turns(5)
    assert turns[0][0] is None and turns[0][1][0].text == "日报写好了"
    assert "小豆（播报）：日报写好了" in front_context(tape, 5)


def test_front_context_empty_tape(tape):
    assert front_context(tape, 5) == ""
    assert tape.user_facts() == []


def test_task_prompt_carries_context():
    p = prompt("把刚才那个写进文档", "[12月12日 10:00] 北京晴")
    assert "把刚才那个写进文档" in p and "北京晴" in p
    assert "最近的对话" not in prompt("写日报")


async def test_frontdesk_writes_and_reads_the_tape(tmp_path, monkeypatch):
    store = TaskStore(tmp_path / "tasks.db")
    tape = Tape(tmp_path / "tasks.db")
    seen = []

    async def classify(req, key, threshold):
        return ("simple", 0.9, {}) if "天气" in req else ("complex", 0.9, {})

    async def answer(req, key, model, effort, history=None):
        seen.append(history)
        return {"data": ['{"weather": "晴"}'], "tools": ["get_current_weather"]}

    monkeypatch.setattr(fd_mod.router, "classify", classify)
    monkeypatch.setattr(fd_mod.quick, "answer", answer)
    runner = Runner(store, tmp_path / "work", done)
    desk = FrontDesk(store, runner, "k", "m", tape=tape)
    tape.append("user", "北京天气怎么样")
    await desk.handle_request("北京今天天气怎么样")
    tape.append("assistant", "北京晴")
    tape.append("user", "那上海呢")
    await desk.handle_request("上海今天天气怎么样")
    assert any("北京" in m["content"] for m in seen[1])
    r = await desk.handle_request("把这两个城市写进文档")
    tid = r["task_id"]
    assert "北京" in runner.contexts[tid] and "上海" in runner.contexts[tid]
    kinds = [e.kind for e in tape._entries()]
    assert kinds.count("request") == 3 and kinds.count("tool") == 2 and kinds.count("route") == 3
    assert kinds[-1] == "task.submitted"
    store.finish(tid, "写好了", None)
    await desk.on_task_finished(store.get(tid))
    last = tape._entries()[-1]
    assert last.kind == "task.finished" and last.text == "写好了" and last.data["task_id"] == tid


async def test_summary_anchor_written_outside_the_request(tmp_path, monkeypatch):
    store = TaskStore(tmp_path / "tasks.db")
    tape = Tape(tmp_path / "tasks.db")
    desk = FrontDesk(store, Runner(store, tmp_path / "w", done), "k", "m", tape=tape,
                     context_entries=5, keep_recent=2)
    for i in range(8):
        tape.append("user", f"问{i}")

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": "用户问了问0到问5"}}]}

    class Client:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def post(self, *a, **kw):
            await asyncio.sleep(0.05)
            return Resp()
    monkeypatch.setattr(fd_mod.httpx, "AsyncClient", Client)
    msgs, _ = desk._context()
    assert len(msgs) == 1 and "问3" in msgs[0]["content"] and "问2" not in msgs[0]["content"]
    assert tape.last_anchor() is None  # the summary does not hold up this request
    await desk._summarizing
    anchor = tape.last_anchor()
    assert anchor.text == "用户问了问0到问5" and anchor.data["upto"] == 6
    anchor, entries, cut = tape.window(5, 4000)
    assert [e.text for e in entries] == ["问6", "问7"] and not cut


async def test_summary_failure_falls_back_to_last_entries(tmp_path, monkeypatch):
    store = TaskStore(tmp_path / "tasks.db")
    tape = Tape(tmp_path / "tasks.db")
    desk = FrontDesk(store, Runner(store, tmp_path / "w", done), "k", "m", tape=tape, context_entries=3)
    for i in range(6):
        tape.append("user", f"问{i}")

    class Client:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            raise OSError("offline")

        async def __aexit__(self, *a):
            pass
    monkeypatch.setattr(fd_mod.httpx, "AsyncClient", Client)
    desk._context()
    await desk._summarizing
    assert tape.last_anchor() is None
    msgs, _ = desk._context()
    assert "问5" in msgs[0]["content"] and "问2" not in msgs[0]["content"]
