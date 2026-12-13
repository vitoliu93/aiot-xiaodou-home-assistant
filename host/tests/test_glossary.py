import json
import sqlite3

import pytest

from xiaodou_host import telemetry
from xiaodou_host.glossary import Glossary, replace_outside
from xiaodou_host.memory import Memory
from xiaodou_host.tape import Tape, front_context
from xiaodou_host.tasks import frontdesk as fd_mod
from xiaodou_host.tasks.frontdesk import FrontDesk
from xiaodou_host.tasks.runner import Runner
from xiaodou_host.tasks.store import TaskStore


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
    t.glossary = Glossary(db)
    return t


@pytest.fixture
def desk(tmp_path, tape):
    store = TaskStore(tmp_path / "tasks.db")
    return FrontDesk(store, Runner(store, tmp_path / "w", lambda t: None), "k", "m", tape=tape,
                     memory=tape.memory, glossary=tape.glossary)


def route_all(monkeypatch, routes, quick_calls):
    async def classify(req, key, threshold):
        return routes[req], 0.99, {}

    async def answer(req, key, model, effort, history=None, tools=None):
        name, kw = quick_calls[req]
        return {"data": [json.dumps(await tools[name].run(**kw), ensure_ascii=False)], "tools": [name]}
    monkeypatch.setattr(fd_mod.router, "classify", classify)
    monkeypatch.setattr(fd_mod.quick, "answer", answer)


def test_replace_outside():
    assert replace_outside("找张山和张山峰", "张山", "张珊") == ("找张珊和张珊峰", 2)
    assert replace_outside("张山峰来了", "张山", "张山峰") == ("张山峰来了", 0)  # already right: untouched
    assert replace_outside("张山来了，张山峰也来了", "张山", "张山峰") == ("张山峰来了，张山峰也来了", 1)


async def test_voice_correction_writes_a_term_and_fixes_requests(tmp_path, desk, tape, monkeypatch, events):
    routes = {"不是张山，是张珊": "simple", "帮我查我和张山最近一周的聊天记录": "complex"}
    route_all(monkeypatch, routes, {"不是张山，是张珊": ("spelling", {"right": "张珊", "wrong": ["张山"], "note": "同事的名字"})})
    assert "spelling" in desk.memory_tools()
    r = await desk.handle_request("不是张山，是张珊")
    out = json.loads(r["data"][0])
    assert out["ok"] and out["right"] == "张珊" and out["wrong"] == ["张山"]
    [t] = tape.glossary.terms("active")
    assert (t.text, t.wrong, t.note, t.by) == ("张珊", ["张山"], "同事的名字", "voice")
    assert tape.memory.facts() == []  # a spelling is not a fact

    tape.append("user", "帮我查我和张山最近一周的聊天记录", None)
    r = await desk.handle_request("帮我查我和张山最近一周的聊天记录")
    task = desk.store.get(r["task_id"])
    assert task.request == "帮我查我和张珊最近一周的聊天记录"  # what the executor gets
    assert "张山" not in desk.runner.contexts.get(task.id, "")  # the recent words it gets are fixed too
    req = [e for e in tape._entries("where kind = 'request'")][-1]
    assert req.text == "帮我查我和张山最近一周的聊天记录"  # the tape keeps what the cloud heard
    assert req.data["fixed"] == "帮我查我和张珊最近一周的聊天记录"
    assert req.data["replaced"] == [{"wrong": "张山", "right": "张珊", "term": t.term, "count": 1}]
    assert events.kinds("glossary.applied")[0]["fixed"] == task.request
    assert [e.text for e in tape._entries("where kind = 'task.submitted'")] == [task.request]


async def test_second_correction_updates_the_same_term(desk, tape, events):
    await desk.spelling("张珊", ["张山"])
    await desk.spelling("张姗", ["张珊"])  # 「珊是女字旁的姗」: the right one changes, both old ones become wrong
    [t] = tape.glossary.terms()
    assert t.text == "张姗" and set(t.wrong) == {"张山", "张珊"}
    assert len(tape.glossary.history(t.term)) == 2
    assert tape.glossary.apply("张山和张珊").text == "张姗和张姗"


async def test_too_short_or_common_wrong_spellings(desk, tape, events):
    r = await desk.spelling("珊", ["山"])
    assert not r["ok"] and tape.glossary.terms() == []  # one character would hit everything
    for _ in range(3):
        tape.append("user", "今天天气不错，我们去公园", None)
    r = await desk.spelling("公原", ["公园"])
    assert r["ok"] and "常用词" in r["warning"]
    assert events.kinds("glossary.voice")[-1]["warnings"]


def test_only_when_limits_the_context(tape):
    tape.glossary.add("李蕾", ["李雷"], "cli", "同事的名字", only_when=["聊天", "微信"])
    assert tape.glossary.apply("李雷的书").text == "李雷的书"
    assert tape.glossary.apply("我和李雷的聊天记录").text == "我和李蕾的聊天记录"


def test_retired_term_stops_replacing(tape, events):
    n = tape.glossary.add("张珊", ["张山"], "cli")
    assert tape.glossary.apply("张山").text == "张珊"
    tape.glossary.retire(n, "cli")
    assert tape.glossary.apply("张山").text == "张山" and tape.terms() == []
    tape.glossary.restore(n, "cli")
    assert tape.glossary.apply("张山").text == "张珊"
    assert [t.op for t in tape.glossary.history(n)] == ["add", "retire", "restore"]
    with pytest.raises(sqlite3.DatabaseError):
        tape.glossary.db.execute("delete from glossary")
    with pytest.raises(sqlite3.DatabaseError):
        tape.glossary.db.execute("update glossary set text = 'x'")


def test_front_instructions_have_a_capped_glossary_part(tape, events):
    tape.glossary.add("张珊", ["张山"], "cli", "同事的名字")
    tape.glossary.add("甲" * 40, ["乙" * 40], "cli")
    tape.memory.add("这家人养了一只猫", "explicit", [], [], "cli")
    tape.glossary_chars = 30
    stats, term_stats = {}, {}
    text = front_context(tape, 0, stats, term_stats)
    assert "张珊（同事的名字），不要写成张山" in text and "甲" not in text
    assert term_stats == {"terms": 1, "chars": len("张珊（同事的名字），不要写成张山"), "left_out": 1, "limit": 30}
    assert stats["facts"] == 1 and stats["chars"] == len("这家人养了一只猫")  # terms do not use the facts' budget
    assert "正确写法" in text and "这家人养了一只猫" in text


async def test_terms_and_facts_stay_apart(desk, tape, monkeypatch, events):
    n = tape.memory.add("这家人养了一只两岁的猫", "explicit", [], [], "cli")
    route_all(monkeypatch, {"不对，猫是三岁": "simple"}, {"不对，猫是三岁": ("correct", {"id": n, "text": "这家人养了一只三岁的猫"})})
    await desk.handle_request("不对，猫是三岁")
    assert tape.glossary.terms() == [] and tape.memory.get(n).text == "这家人养了一只三岁的猫"
    await desk.spelling("张珊", ["张山"])
    assert len(tape.memory.facts()) == 1 and tape.user_facts() == ["这家人养了一只三岁的猫"]
    assert "张珊" not in json.dumps(await desk.recall(), ensure_ascii=False)


def test_cli_terms(db, monkeypatch, capsys, events):
    from xiaodou_host import memory_cli
    monkeypatch.setattr(memory_cli, "data_dir", lambda config: db.parent)

    def run(*argv):
        monkeypatch.setattr("sys.argv", ["xiaodou-memory", "--config", "/nonexistent", "terms", *argv])
        with pytest.raises(SystemExit) as e:
            memory_cli.main()
        return e.value.code

    assert run("add", "张珊", "--wrong", "张山", "--note", "同事的名字") == 0
    g = Glossary(db)
    [t] = g.terms()
    assert (t.text, t.wrong, t.note, t.by) == ("张珊", ["张山"], "同事的名字", "cli")
    assert run("revise", str(t.term), "--wrong", "张山", "--wrong", "章山") == 0
    assert Glossary(db).get(t.term).wrong == ["张山", "章山"]
    assert run("add", "珊", "--wrong", "山") == 1  # too short
    assert run("retire", str(t.term)) == 0 and Glossary(db).terms("active") == []
    assert run("list", "--all") == 0
    assert "停用 张珊" in capsys.readouterr().out
