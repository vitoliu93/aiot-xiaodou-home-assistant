import json
import sqlite3

import pytest

from xiaodou_host import telemetry
from xiaodou_host import tape as tape_mod
from xiaodou_host.memory import Dreamer, Memory, mask, sensitive
from xiaodou_host.tape import Tape, front_context
from xiaodou_host.tasks import frontdesk as fd_mod
from xiaodou_host.tasks.frontdesk import FrontDesk
from xiaodou_host.tasks.runner import Runner
from xiaodou_host.tasks.store import TaskStore

DAY1 = 1765500000.0  # 2025-12-12 08:40 Beijing
DAY2 = DAY1 + 86400


class Events:
    def __init__(self):
        self.rows = []

    def write(self, ts, sid, kind, data):
        self.rows.append((kind, data))

    def kinds(self, kind):
        return [d for k, d in self.rows if k == kind]


@pytest.fixture
def events():
    e = Events()
    telemetry.set_sink(e)
    yield e
    telemetry.set_sink(None)


@pytest.fixture
def db(tmp_path):
    return tmp_path / "tasks.db"


@pytest.fixture
def tape(db):
    t = Tape(db)
    t.memory = Memory(db)
    return t


def at(monkeypatch, ts):
    monkeypatch.setattr(tape_mod.time, "time", lambda: ts)


def say(tape, text, sid="s1", kind="user"):
    return tape.append(kind, text, sid)


class Chat:
    """Fake dream model: returns the next reply and keeps what it was shown."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.seen = []

    async def __call__(self, messages):
        self.seen.append(messages[-1]["content"])
        self.system = messages[0]["content"]
        r = self.replies.pop(0)
        return r(messages) if callable(r) else json.dumps({"ops": r}, ensure_ascii=False)


def tape_rows(db):
    return sqlite3.connect(db).execute("select id, ts, session_id, kind, text, data from tape order by id").fetchall()


async def test_habit_needs_two_dates(tape, monkeypatch, events):
    at(monkeypatch, DAY1)
    a = say(tape, "广州天气怎么样")
    b = say(tape, "广州明天下雨吗")
    chat = Chat([{"op": "add", "type": "habit", "text": "常问广州的天气", "sources": [a, b]}])
    await Dreamer(tape.memory, tape, chat).run()
    [f] = tape.memory.facts()
    assert f.status == "candidate" and f.dates == ["2025-12-12"]
    assert tape.user_facts() == []

    # Same day again: still one date, still a candidate.
    c = say(tape, "广州冷不冷")
    await Dreamer(tape.memory, tape, Chat([{"op": "support", "id": f.fact, "sources": [c]}])).run()
    assert tape.memory.get(f.fact).status == "candidate"

    at(monkeypatch, DAY2)
    d = say(tape, "广州今天天气")
    chat = Chat([{"op": "support", "id": f.fact, "sources": [d]}])
    await Dreamer(tape.memory, tape, chat).run()
    assert "[1] (候选，habit，依据日期 2025-12-12)" in chat.seen[0]  # the model sees the candidate
    g = tape.memory.get(f.fact)
    assert g.status == "active" and g.dates == ["2025-12-12", "2025-12-13"] and g.op == "promote"
    assert tape.user_facts() == ["常问广州的天气"]


async def test_stated_fact_active_at_once_and_dates_come_from_tape(tape, monkeypatch, events):
    at(monkeypatch, DAY1)
    a = say(tape, "我家的猫两岁了")
    say(tape, "两岁的猫真可爱", kind="assistant")
    chat = Chat([{"op": "add", "type": "stated", "text": "家里养了一只两岁的猫", "sources": [a], "dates": ["2030-01-01"]}])
    await Dreamer(tape.memory, tape, chat).run()
    [f] = tape.memory.facts("active")
    assert f.dates == ["2025-12-12"] and f.sources == [a] and f.kind == "stated"
    assert events.kinds("memory.dream.end")[0]["add"] == 1


async def test_evidence_must_be_the_users_words_in_this_batch(tape, events):
    a = say(tape, "今天好累")
    b = say(tape, "你辛苦了", kind="assistant")
    chat = Chat([{"op": "add", "type": "stated", "text": "用户性格内向", "sources": []},
                 {"op": "add", "type": "stated", "text": "用户很累", "sources": [b]},
                 {"op": "add", "type": "stated", "text": "用户住北京", "sources": [999]}])
    p = await Dreamer(tape.memory, tape, chat).run()
    assert p.ops == [] and len(p.dropped) == 3 and tape.memory.facts() == []


ROUTES = {  # what System One answers in the fake; the live test below asks the real one
    "记住，我不吃香菜": "simple",
    "记住明天早上九点提醒我买牛奶": "complex",
    "记得提醒我周五交电费": "complex",
    "你记得我什么": "simple",
    "忘掉我不吃香菜这件事": "simple",
}


async def test_memory_and_reminders_follow_the_router(tmp_path, tape, monkeypatch, events):
    store = TaskStore(tmp_path / "tasks.db")
    desk = FrontDesk(store, Runner(store, tmp_path / "w", lambda t: None), "k", "m", tape=tape, memory=tape.memory)
    asked = []

    async def classify(req, key, threshold):
        asked.append(req)
        return ROUTES[req], 0.99, {}

    async def answer(req, key, model, effort, history=None, tools=None):
        assert set(tools) == {"remember", "forget", "recall", "correct"}
        if req.startswith("记住"):
            name, kw = "remember", {"text": "这家人不吃香菜"}
        elif req.startswith("忘掉"):
            n = next(f.fact for f in tape.memory.facts("active") if "香菜" in f.text)
            assert f"[{n}] 这家人不吃香菜" in history[0]["content"]  # the quick model sees numbered facts
            name, kw = "forget", {"ids": [n]}
        else:
            name, kw = "recall", {}
        return {"data": [json.dumps(await tools[name].run(**kw), ensure_ascii=False)], "tools": [name]}
    monkeypatch.setattr(fd_mod.router, "classify", classify)
    monkeypatch.setattr(fd_mod.quick, "answer", answer)
    token = telemetry.current_session.set("s9")
    try:
        say(tape, "记住，我不吃香菜", "s9")
        r = await desk.handle_request("记住，我不吃香菜")
        assert json.loads(r["data"][0])["ok"]
        [f] = tape.memory.facts("active")
        assert f.kind == "explicit" and f.by == "voice" and len(f.sources) == 1
        assert tape.user_facts() == ["这家人不吃香菜"]  # in effect at once
        assert "这家人不吃香菜" in front_context(tape, 0)  # facts do not depend on the turn count

        for q in ("记住明天早上九点提醒我买牛奶", "记得提醒我周五交电费"):
            r = await desk.handle_request(q)
            assert r["type"] == "task" and store.get(r["task_id"]).request == q
        assert len(tape.memory.facts()) == 1  # reminders write no fact

        r = await desk.handle_request("你记得我什么")
        assert json.loads(r["data"][0])["facts"] == ["这家人不吃香菜"]
        r = await desk.handle_request("忘掉我不吃香菜这件事")
        assert json.loads(r["data"][0])["ok"] and tape.memory.facts("active") == []
    finally:
        telemetry.current_session.reset(token)
    assert asked == list(ROUTES)  # every request went through System One


@pytest.mark.live
async def test_memory_routes_live(tmp_path):
    """Real System One and Ark on an empty temp db: uv run pytest -m live tests/test_memory.py"""
    from pathlib import Path
    from xiaodou_host.app import build_desk
    from xiaodou_host.config import load_config
    cfg_path = Path(__file__).parents[2] / "config" / "xiaodou.yaml"
    if not cfg_path.exists():
        pytest.skip("no config/xiaodou.yaml")
    cfg = load_config(cfg_path)
    cfg.settings["data_dir"] = str(tmp_path)
    desk = build_desk(cfg)
    got = {}
    for q in ROUTES:
        got[q] = (await desk.handle_request(q))["type"]
    assert got["记住，我不吃香菜"] == "data" and got["你记得我什么"] == "data" and got["忘掉我不吃香菜这件事"] == "data"
    assert got["记住明天早上九点提醒我买牛奶"] == "task" and got["记得提醒我周五交电费"] == "task"
    [f] = desk.memory.facts()
    assert "香菜" in f.text and f.status == "retired"
    assert [t.request for t in desk.store.recent(5)] == ["记得提醒我周五交电费", "记住明天早上九点提醒我买牛奶"]


async def test_forget_retires_and_recall_lists(tmp_path, tape, events):
    store = TaskStore(tmp_path / "tasks.db")
    desk = FrontDesk(store, Runner(store, tmp_path / "w", lambda t: None), "k", "m", tape=tape, memory=tape.memory)
    n = tape.memory.add("这家人不吃香菜", "explicit", [], ["2025-12-12"], "cli")
    assert (await desk.recall())["facts"] == ["这家人不吃香菜"]
    messages, text = desk._context()
    assert f"[{n}] 这家人不吃香菜" in messages[0]["content"] and "这家人不吃香菜" in text  # the back end gets them too
    r = await desk.forget([n])
    assert r["ok"] and tape.memory.get(n).status == "retired"
    assert (await desk.recall())["facts"] == []
    assert [v.status for v in tape.memory.history(n)] == ["active", "retired"]  # nothing deleted
    tape.memory.restore(n, "cli")
    assert tape.memory.get(n).status == "active"
    with pytest.raises(sqlite3.DatabaseError):
        tape.memory.db.execute("delete from facts")
    with pytest.raises(sqlite3.DatabaseError):
        tape.memory.db.execute("update facts set text = 'x'")


def test_front_cap_keeps_whole_facts_explicit_first(tape):
    m = tape.memory
    m.add("甲" * 300, "stated", [], [], "t")
    m.add("乙" * 250, "stated", [], [], "t")
    m.add("丙" * 100, "explicit", [], [], "t")
    tape.front_chars = 600
    stats = {}
    facts = tape.user_facts(stats)
    assert facts == ["丙" * 100, "甲" * 300]  # 乙 would pass 600: left out whole, not cut
    assert stats == {"facts": 2, "chars": 400, "left_out": 1, "limit": 600}


async def test_over_budget_asks_the_dream_to_merge(tape, events):
    tape.memory.add("甲" * 500, "stated", [], [], "t")
    tape.memory.add("乙" * 200, "stated", [], [], "t")
    say(tape, "你好")
    chat = Chat([])
    await Dreamer(tape.memory, tape, chat, front_chars=600).run()
    assert "已经超出上限 100 字" in chat.system


async def test_merge_brings_facts_under_the_cap(tape, events):
    ids = [tape.memory.add(t, "stated", [], [], "t") for t in
           ["甲" * 200, "乙" * 200, "丙" * 150, "丁" * 100, "戊" * 50, "己" * 40, "庚" * 30, "辛" * 20]]
    assert tape.memory.active_chars() == 790
    say(tape, "你好")
    chat = Chat([{"op": "merge", "ids": [ids[0], ids[1]], "text": "甲乙" * 10}])
    p = await Dreamer(tape.memory, tape, chat, front_chars=600).run()
    assert not p.rejected and tape.memory.active_chars() == 410
    assert tape.memory.get(ids[1]).status == "retired" and tape.memory.get(ids[0]).note == f"合并了 {ids[1]}"
    # Merging away 3 of 7 is more than a quarter: void.
    say(tape, "再见")
    p = await Dreamer(tape.memory, tape, Chat([{"op": "merge", "ids": ids[2:6], "text": "合"}]), front_chars=600).run()
    assert p.rejected and len(tape.memory.facts("active")) == 7


async def test_voice_correction_rewrites_the_same_fact(tmp_path, tape, events):
    store = TaskStore(tmp_path / "tasks.db")
    desk = FrontDesk(store, Runner(store, tmp_path / "w", lambda t: None), "k", "m", tape=tape, memory=tape.memory)
    assert "correct" in desk.memory_tools()
    n = tape.memory.add("这家人养了一只两岁的猫", "explicit", [], ["2025-12-12"], "cli")
    tape.memory.add("这家人不吃香菜", "explicit", [], ["2025-12-12"], "cli")
    r = await desk.correct(n, "这家人养了一只三岁的猫")
    assert r["ok"] and r["before"] == "这家人养了一只两岁的猫"
    assert tape.memory.get(n).text == "这家人养了一只三岁的猫" and len(tape.memory.history(n)) == 2
    assert len(tape.memory.facts("active")) == 2 and len(tape.memory.facts()) == 2  # no new fact
    assert tape.memory.history(n)[0].text == "这家人养了一只两岁的猫"  # the old version stays
    assert events.kinds("memory.fact")[-1]["op"] == "revise"

    for bad in (999, n + 100):
        r = await desk.correct(bad, "这家人住在北京")
        assert not r["ok"]
    assert len(tape.memory.facts()) == 2  # not found: nothing added
    r = await desk.correct(n, "猫主人的身份证号是 110101202201011234")
    assert not r["ok"] and tape.memory.get(n).text == "这家人养了一只三岁的猫"
    tape.memory.retire(n, "t")
    assert not (await desk.correct(n, "这家人养了一只四岁的猫"))["ok"]  # a retired fact is not corrected


def test_cli_revise_and_merge(db, monkeypatch, events, capsys):
    from xiaodou_host import memory_cli
    m = Memory(db)
    a = m.add("这家人不吃香菜", "explicit", [], [], "t")
    b = m.add("这家人不吃葱", "stated", [], [], "t")
    c = m.add("这家人不吃蒜", "stated", [], [], "t")
    monkeypatch.setattr(memory_cli, "data_dir", lambda config: db.parent)

    def run(*argv):
        monkeypatch.setattr("sys.argv", ["xiaodou-memory", "--config", "/nonexistent", *argv])
        memory_cli.main()

    run("revise", str(a), "这家人不吃香菜和芹菜")
    m2 = Memory(db)
    assert m2.get(a).text == "这家人不吃香菜和芹菜" and len(m2.history(a)) == 2
    run("merge", str(a), str(b), str(c), "这家人不吃香菜、芹菜、葱和蒜")
    m3 = Memory(db)
    assert m3.get(a).text == "这家人不吃香菜、芹菜、葱和蒜" and m3.get(a).note == f"合并了 {b},{c}"
    assert m3.get(b).status == "retired" and m3.get(b).note == f"合并进 {a}"
    assert [f.fact for f in m3.facts("active")] == [a]
    with pytest.raises(SystemExit):
        run("revise", str(a), "家里 WiFi 密码是 abcd")
    with pytest.raises(SystemExit):
        run("merge", str(a), str(b), "合并")  # b is retired
    assert Memory(db).get(a).text == "这家人不吃香菜、芹菜、葱和蒜"
    tel = sqlite3.connect(db.parent / "telemetry.db")  # the CLI writes its events to the real sink
    facts = [json.loads(d) for (d,) in tel.execute("select data from events where kind = 'memory.fact' order by id")]
    assert [d["op"] for d in facts][-3:] == ["revise", "retire", "retire"]
    assert tel.execute("select count(*) from events where kind = 'memory.filtered'").fetchone()[0] == 1


async def test_cursor_resumes_after_restart(db, monkeypatch, events):
    t1 = Tape(db)
    t1.memory = Memory(db)
    a = say(t1, "我们家住在成都")
    await Dreamer(t1.memory, t1, Chat([{"op": "add", "type": "stated", "text": "这家人住在成都", "sources": [a]}])).run()
    assert t1.memory.cursor() == a
    b = say(t1, "我们家养了一只猫")

    t2 = Tape(db)  # a restarted host
    t2.memory = Memory(db)
    d = Dreamer(t2.memory, t2, Chat([{"op": "add", "type": "stated", "text": "这家人养了一只猫", "sources": [b]}]))
    assert d.pending()
    await d.run()
    assert "我们家住在成都" not in d.chat.seen[0] and "我们家养了一只猫" in d.chat.seen[0]
    assert t2.memory.cursor() == b and not d.pending()
    assert len(t2.memory.facts("active")) == 2


async def test_retiring_over_a_quarter_voids_the_run(tape, events):
    ids = [tape.memory.add(f"事实{i}", "stated", [], [], "t") for i in range(4)]
    cursor = tape.memory.cursor()
    a = say(tape, "以前说的都不对")
    chat = Chat([{"op": "retire", "id": ids[0], "sources": [a]}, {"op": "retire", "id": ids[1], "sources": [a]},
                 {"op": "add", "type": "stated", "text": "新事实", "sources": [a]}])
    d = Dreamer(tape.memory, tape, chat)
    p = await d.run()
    assert p.rejected and "2 of 4" in p.rejected
    assert len(tape.memory.facts("active")) == 4 and tape.memory.cursor() == cursor
    assert events.kinds("memory.dream.rejected")
    assert not d.pending()  # not retried until something new is said

    one = Chat([{"op": "retire", "id": ids[0], "sources": [a]}])  # 1 of 4 is allowed
    say(tape, "事实0 不对")
    await Dreamer(tape.memory, tape, one).run()
    assert tape.memory.get(ids[0]).status == "retired"


def test_route_rows_stay_out_of_back_messages(tape):
    from xiaodou_host.tape import back_messages
    tape.append("request", "广州天气")
    tape.append("route", "simple", confidence=0.99)
    tape.append("answer", "广州晴")
    _, entries, _ = tape.window(40, 4000)
    assert "判定" not in json.dumps(back_messages(None, entries), ensure_ascii=False)


def test_sensitive_filter():
    for bad in ["家里 Wi-Fi 密码是 abcd1234", "验证码 482913", "银行卡 6222 0212 3456 7890", "身份证号写在抽屉里",
                "电话 13800138000"]:
        assert sensitive(bad), bad
    for ok in ["家里养了一只两岁的猫", "这家人住在广州 3 号楼", "不吃香菜", "孩子爱听 Pinkfong 的儿歌",
               "2026-12-12 去了公园", "2026年12月12日搬家"]:
        assert sensitive(ok) is None, ok
    assert mask("我的密码是 1234") == "（含敏感内容，已略去）"


async def test_sensitive_never_written(tmp_path, tape, events):
    a = say(tape, "我家 WiFi 密码是 12345678")
    chat = Chat([{"op": "add", "type": "stated", "text": "家里 WiFi 密码是 12345678", "sources": [a]}])
    p = await Dreamer(tape.memory, tape, chat).run()
    assert "12345678" not in chat.seen[0]  # masked before the model sees it
    assert p.dropped[0]["why"].startswith("sensitive") and tape.memory.facts() == []
    store = TaskStore(tmp_path / "tasks.db")
    desk = FrontDesk(store, Runner(store, tmp_path / "w", lambda t: None), "k", "m", tape=tape, memory=tape.memory)
    r = await desk.remember("验证码是 482913")
    assert not r["ok"] and tape.memory.facts() == []
    with pytest.raises(ValueError):
        tape.memory.add("银行卡 6222021234567890", "explicit", [], [], "cli")
    assert len(events.kinds("memory.filtered")) == 3


async def test_test_sessions_stay_out(tape, events):
    say(tape, "我叫张三", "test1")
    a = say(tape, "我们家有两个孩子", "real")
    tape.memory.mark_test(["test1"], "外放合成语音")
    chat = Chat([{"op": "add", "type": "stated", "text": "这家人叫张三", "sources": [1]},
                 {"op": "add", "type": "stated", "text": "家里有两个孩子", "sources": [a]}])
    p = await Dreamer(tape.memory, tape, chat).run()
    assert "张三" not in chat.seen[0] and p.test_skipped == 1
    assert [f.text for f in tape.memory.facts()] == ["家里有两个孩子"]
    assert events.kinds("memory.test_session")[0]["marked"] == "test1"


async def test_only_test_sessions_moves_cursor_without_model(tape, events):
    a = say(tape, "测试一句", "t")
    tape.memory.mark_test(["t"])
    chat = Chat()
    await Dreamer(tape.memory, tape, chat).run()
    assert chat.seen == [] and tape.memory.cursor() == a


async def test_dream_leaves_tape_alone(db, tape, events):
    tape.append("anchor", "旧摘要：用户叫张三", None, upto=0)
    a = say(tape, "我家住在广州")
    before = tape_rows(db)
    chat = Chat([{"op": "add", "type": "stated", "text": "这家人住在广州", "sources": [a]}])
    await Dreamer(tape.memory, tape, chat).run()
    assert tape_rows(db) == before
    assert "旧摘要" not in chat.seen[0]  # anchors are summaries, not the user's words
    names = {r[0] for r in sqlite3.connect(db).execute("select name from sqlite_master where type = 'trigger'")}
    assert {"tape_no_update", "tape_no_delete"} <= names


async def test_dry_run_reads_only(db, tape, events):
    a = say(tape, "我家住在广州")
    ro_mem, ro_tape = Memory(db, readonly=True), Tape(db, readonly=True)
    p = await Dreamer(ro_mem, ro_tape, Chat([{"op": "add", "type": "stated", "text": "这家人住在广州",
                                              "sources": [a]}])).plan()
    assert len(p.ops) == 1 and tape.memory.facts() == [] and tape.memory.cursor() == 0
    with pytest.raises(sqlite3.OperationalError):
        ro_mem.db.execute("insert into memory_state values ('x', 'y')")


async def test_keep_dreams_at_start_and_after_idle(tape, monkeypatch, events):
    import asyncio
    say(tape, "我家住在广州")
    runs = []

    class D(Dreamer):
        async def run(self, reason="manual"):
            runs.append(reason)
            self.memory.set_state("attempted", str(10**9))
            self.memory.commit()

    d = D(tape.memory, tape, Chat())
    tape_mod_time = tape_mod.time.time
    monkeypatch.setattr(tape_mod.time, "time", lambda: tape_mod_time() - 10)  # the last words were 10 s ago
    say(tape, "旧话")
    monkeypatch.undo()
    busy = [True]
    task = asyncio.create_task(d.keep(lambda: busy[0], idle_s=0.05, poll_s=0.01))
    await asyncio.sleep(0.05)
    assert runs == ["startup"]
    tape.memory.set_state("attempted", "0")
    tape.memory.commit()
    await asyncio.sleep(0.1)
    assert runs == ["startup"]  # a session is running
    busy[0] = False
    await asyncio.sleep(0.15)
    task.cancel()
    assert runs == ["startup", "idle"]
