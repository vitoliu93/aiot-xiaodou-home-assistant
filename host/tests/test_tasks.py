import asyncio
import json
import sys
import textwrap

import httpx
import pytest

from xiaodou_host.tasks import frontdesk as fd_mod
from xiaodou_host.tasks import quick, router
from xiaodou_host.tasks.frontdesk import FrontDesk, announcement
from xiaodou_host.tasks.runner import Runner, parse_result
from xiaodou_host.tasks.store import TaskStore


@pytest.fixture
def store(tmp_path):
    return TaskStore(tmp_path / "t.db")


def test_store_lifecycle(store, tmp_path):
    t = store.add("查新闻")
    assert t.status == "queued" and store.next_queued().id == t.id
    store.start(t.id)
    assert store.next_queued() is None
    store.finish(t.id, "好了", "https://docs.google.com/x")
    assert [x.id for x in store.unannounced()] == [t.id]
    store.mark_announced(t.id)
    assert store.unannounced() == []
    t2 = store.add("b")
    store.start(t2.id)
    again = TaskStore(tmp_path / "t.db")  # restart: running tasks cannot resume
    assert again.get(t2.id).status == "failed"


async def test_router_parses_system_one():
    seen = {}

    def handler(req):
        seen["headers"] = dict(req.headers)
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"answers": {"route": {"type": "choice", "choice": "simple",
                                         "probabilities": {"simple": 0.9, "complex": 0.1}, "confidence": 0.9}},
                                         "usage": {"input_tokens": 345, "output_tokens": 0}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        assert await router.classify("天气", "k", client=c) == ("simple", 0.9, {"input_tokens": 345, "output_tokens": 0})
    assert seen["headers"]["ark-beta-systemone-api"] == "true"
    assert seen["body"]["questions"]["route"]["type"] == "choice" and seen["body"]["state"] == "天气"


async def test_router_low_confidence_goes_complex():
    def handler(req):
        return httpx.Response(200, json={"answers": {"route": {"probabilities": {"simple": 0.6, "complex": 0.4}}}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        route, conf, _ = await router.classify("x", "k", client=c)
    assert route == "complex" and conf == pytest.approx(0.4)


async def test_quick_returns_tool_data_without_second_call(monkeypatch):
    bodies = []

    def handler(req):
        bodies.append(json.loads(req.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "get_current_weather", "arguments": '{"location": "北京"}'}}]}}]})

    async def fake_call(name, args, registry=None):
        return json.dumps({"weather": "晴"}, ensure_ascii=False)
    monkeypatch.setattr(quick, "call", fake_call)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        assert await quick.answer("北京天气", "k", "m", client=c) == {"data": ['{"weather": "晴"}'], "tools": ["get_current_weather"], "usage": {}}
    assert len(bodies) == 1
    assert bodies[0]["tools"][0]["function"]["name"] == "get_current_weather"
    assert "现在是" in bodies[0]["messages"][0]["content"]


async def test_quick_direct_answer():
    def handler(req):
        return httpx.Response(200, json={"choices": [{"message": {"content": "404。"}}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        assert await quick.answer("200 加 204", "k", "m", client=c) == {"answer": "404。", "usage": {}}


def test_parse_result():
    assert parse_result("存好了。\nLINK: https://d/x\n") == ("存好了。", "https://d/x")
    assert parse_result("没有链接") == ("没有链接", None)


def fake_claude(tmp_path, body: str) -> list[str]:
    script = tmp_path / "fake_claude.py"
    script.write_text(textwrap.dedent(body))
    return [sys.executable, str(script)]


async def run_one(store, tmp_path, command, timeout_s=10):
    finished = asyncio.Queue()

    async def on_finished(task):
        await finished.put(task)
    runner = Runner(store, tmp_path / "work", on_finished, command=command, timeout_s=timeout_s)
    loop = asyncio.create_task(runner.loop())
    t = runner.submit("查 HN")
    done = await asyncio.wait_for(finished.get(), 15)
    loop.cancel()
    return t, done


async def test_runner_success(store, tmp_path):
    cmd = fake_claude(tmp_path, '''
        import json, os, sys
        assert "查 HN" in sys.argv[-1]
        print(json.dumps({"type": "system", "cwd": os.getcwd()}))
        print(json.dumps({"type": "result", "is_error": False, "result": "整理好了 5 条。\\nLINK: https://docs.google.com/d/1"}))
    ''')
    t, done = await run_one(store, tmp_path, cmd)
    assert done.id == t.id and done.status == "done"
    assert done.summary == "整理好了 5 条。" and done.link == "https://docs.google.com/d/1"
    assert (tmp_path / "work" / str(t.id) / "stream.jsonl").exists()


async def test_runner_failure_and_timeout(store, tmp_path):
    _, done = await run_one(store, tmp_path, fake_claude(tmp_path, "import sys; sys.exit(3)"))
    assert done.status == "failed" and "退出码 3" in done.error
    _, done = await run_one(store, tmp_path, fake_claude(tmp_path, "import time; time.sleep(30)"), timeout_s=0.5)
    assert done.status == "failed" and "没做完" in done.error


async def test_runner_runs_tasks_in_parallel(store, tmp_path):
    cmd = fake_claude(tmp_path, '''
        import json, time
        start = time.time()
        time.sleep(1)
        print(json.dumps({"type": "result", "is_error": False, "result": f"{start} {time.time()}"}))
    ''')
    finished = asyncio.Queue()

    async def on_finished(task):
        await finished.put(task)
    runner = Runner(store, tmp_path / "work", on_finished, command=cmd, timeout_s=10)
    loop = asyncio.create_task(runner.loop())
    runner.submit("查小红书")
    runner.submit("查 Reddit")
    done = [await asyncio.wait_for(finished.get(), 15) for _ in range(2)]
    loop.cancel()
    (s1, e1), (s2, e2) = [map(float, t.summary.split()) for t in done]
    assert s1 < e2 and s2 < e1  # the two runs overlapped


class FakeDeviceSession:
    def __init__(self, ok=True):
        self.ok = ok
        self.said = []

    async def announce(self, text):
        self.said.append(text)
        return self.ok


async def test_frontdesk_routes(store, tmp_path, monkeypatch):
    runner = Runner(store, tmp_path / "w", lambda t: None)
    desk = FrontDesk(store, runner, "k", "m")

    async def classify(req, key, threshold):
        return ("simple", 0.99, {}) if "天气" in req else ("complex", 0.99, {})

    async def answer(req, key, model, effort, history=None):
        return {"data": ["晴"]} if "北京" in req else {"answer": "好"}
    monkeypatch.setattr(fd_mod.router, "classify", classify)
    monkeypatch.setattr(fd_mod.quick, "answer", answer)
    assert await desk.handle_request("北京天气") == {"type": "data", "data": ["晴"]}
    assert await desk.handle_request("上海天气") == {"type": "answer", "answer": "好"}
    r = await desk.handle_request("查 HN 存文档")
    assert r["type"] == "task" and store.get(r["task_id"]).status == "queued"
    tasks = (await desk.list_tasks())["tasks"]
    assert tasks[0]["status"] == "排队中"
    assert set(desk.tools()) == {"handle_request", "list_tasks", "acknowledge_task"}


async def test_frontdesk_router_error_goes_complex(store, tmp_path, monkeypatch):
    desk = FrontDesk(store, Runner(store, tmp_path / "w", lambda t: None), "k", "m")

    async def boom(*a):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(fd_mod.router, "classify", boom)
    assert (await desk.handle_request("x"))["type"] == "task"


async def test_frontdesk_retries_announce(store, tmp_path, monkeypatch):
    monkeypatch.setattr(fd_mod, "ANNOUNCE_RETRY_S", 0)
    desk = FrontDesk(store, Runner(store, tmp_path / "w", lambda t: None), "k", "m")
    t = store.add("x")
    store.finish(t.id, "好了", None)

    class Flaky(FakeDeviceSession):
        async def announce(self, text):
            self.said.append(text)
            return len(self.said) >= 2
    s = Flaky()
    desk.sessions.add(s)
    await desk.on_task_finished(store.get(t.id))
    assert len(s.said) == 2 and store.unannounced() == []


async def test_frontdesk_announces(store, tmp_path, monkeypatch):
    monkeypatch.setattr(fd_mod, "ANNOUNCE_RETRY_S", 0)
    desk = FrontDesk(store, Runner(store, tmp_path / "w", lambda t: None), "k", "m")
    t = store.add("查 HN 今天关于 AI 的新闻")
    store.finish(t.id, "整理好了。", None)
    await desk.on_task_finished(store.get(t.id))  # nobody listening: stays pending
    assert [x.id for x in store.unannounced()] == [t.id]
    busy = FakeDeviceSession(ok=False)
    desk.sessions.add(busy)
    await desk.on_task_finished(store.get(t.id))
    assert store.unannounced()
    s = FakeDeviceSession()
    await desk.announce_pending(s)
    assert "整理好了" in s.said[0] and store.unannounced() == []
    f = store.add("x")
    store.fail(f.id, "超时")
    assert "没做成：超时" in announcement(store.get(f.id))


async def test_list_tasks_keyword_and_announced(store, tmp_path):
    desk = FrontDesk(store, Runner(store, tmp_path / "w", lambda t: None), "k", "m")
    a = store.add("查询我的日报是否已写")
    store.finish(a.id, "今天的日报已经写了。", None)
    store.mark_announced(a.id)
    b = store.add("整理 HN 新闻")
    store.finish(b.id, "整理好了 5 条。", None)
    found = (await desk.list_tasks("日报"))["tasks"]
    assert [t["id"] for t in found] == [a.id]
    assert found[0]["summary"] == "今天的日报已经写了。" and found[0]["finished"].startswith("今天")
    assert [t["id"] for t in (await desk.list_tasks("5 条"))["tasks"]] == [b.id]  # summary matches too
    assert (await desk.list_tasks("天气"))["tasks"] == []
    for i in range(12):
        store.add(f"任务 {i}")
    assert len((await desk.list_tasks())["tasks"]) == fd_mod.LIST_LIMIT


class Interrupted(FakeDeviceSession):
    """Announcement cut off by the user; optionally the model then calls acknowledge_task."""
    def __init__(self, desk=None):
        super().__init__(ok=False)
        self.desk = desk

    async def announce(self, text):
        self.said.append(text)
        if self.desk:
            await self.desk.acknowledge_task()
        return False


async def test_interrupt_with_ack_is_not_replayed(store, tmp_path, monkeypatch):
    monkeypatch.setattr(fd_mod, "ANNOUNCE_RETRY_S", 0)
    desk = FrontDesk(store, Runner(store, tmp_path / "w", lambda t: None), "k", "m")
    t = store.add("查日报")
    store.finish(t.id, "写了。", None)
    s = Interrupted(desk)
    desk.sessions.add(s)
    await desk.on_task_finished(store.get(t.id))
    assert len(s.said) == 1 and store.unannounced() == []
    assert store.get(t.id).status == "done" and store.get(t.id).acknowledged_at
    nxt = FakeDeviceSession()
    await desk.announce_pending(nxt)
    assert nxt.said == []
    assert (await desk.list_tasks("日报"))["tasks"][0]["summary"] == "写了。"


async def test_interrupt_without_ack_is_replayed(store, tmp_path, monkeypatch):
    monkeypatch.setattr(fd_mod, "ANNOUNCE_RETRY_S", 0)
    desk = FrontDesk(store, Runner(store, tmp_path / "w", lambda t: None), "k", "m")
    t = store.add("查日报")
    store.finish(t.id, "写了。", None)
    desk.sessions.add(Interrupted())
    await desk.on_task_finished(store.get(t.id))
    assert [x.id for x in store.unannounced()] == [t.id]
    nxt = FakeDeviceSession()
    await desk.announce_pending(nxt)
    assert "写了" in nxt.said[0] and store.unannounced() == []


async def test_ack_without_recent_announcement(store, tmp_path):
    desk = FrontDesk(store, Runner(store, tmp_path / "w", lambda t: None), "k", "m")
    assert (await desk.acknowledge_task())["ok"] is False


class FakeDevice:
    def __init__(self, idle=True):
        self.idle = idle
        self.requests = []
        self.device = {"device_id": "d1"}

    async def request_session(self, reason):
        self.requests.append(reason)
        return self.idle


async def test_push_when_device_idle(store, tmp_path):
    desk = FrontDesk(store, Runner(store, tmp_path / "w", lambda t: None), "k", "m")
    t = store.add("x")
    store.finish(t.id, "好了", None)
    dev = FakeDevice()
    desk.devices.add(dev)
    await desk.on_task_finished(store.get(t.id))
    assert dev.requests == ["push"] and store.unannounced()  # the pushed session announces it


async def test_push_in_session_announces_directly(store, tmp_path):
    desk = FrontDesk(store, Runner(store, tmp_path / "w", lambda t: None), "k", "m")
    t = store.add("x")
    store.finish(t.id, "好了", None)
    dev, s = FakeDevice(idle=False), FakeDeviceSession()
    desk.devices.add(dev)
    desk.sessions.add(s)
    await desk.on_task_finished(store.get(t.id))
    assert dev.requests == [] and s.said and store.unannounced() == []


async def test_push_offline_or_disabled_waits(store, tmp_path):
    t = store.add("x")
    store.finish(t.id, "好了", None)
    desk = FrontDesk(store, Runner(store, tmp_path / "w", lambda t: None), "k", "m")
    await desk.on_task_finished(store.get(t.id))  # no device connected
    off = FrontDesk(store, Runner(store, tmp_path / "w", lambda t: None), "k", "m", push=False)
    dev = FakeDevice()
    off.devices.add(dev)
    await off.on_task_finished(store.get(t.id))
    assert dev.requests == [] and [x.id for x in store.unannounced()] == [t.id]


def test_old_database_is_migrated(tmp_path):
    import sqlite3
    path = tmp_path / "tasks.db"
    old = sqlite3.connect(path)
    old.execute("""create table tasks (id integer primary key autoincrement, request text not null,
        status text not null default 'queued', created_at real not null, started_at real, finished_at real,
        summary text, link text, error text, announced integer not null default 0)""")
    old.execute("insert into tasks (request, status, created_at, summary, announced) values ('查日报', 'done', 1, '写了', 1)")
    old.commit()
    old.close()
    s = TaskStore(path)
    t = s.get(1)
    assert t.request == "查日报" and t.summary == "写了" and t.session_id is None and t.acknowledged_at is None
    assert s.add("新任务", "abc").session_id == "abc"


def test_search_loose_keyword(store):
    t = store.add("查询我的日报是否已写")
    store.add("整理 HN 新闻")
    assert [x.id for x in store.search("日报写没写")] == [t.id]
