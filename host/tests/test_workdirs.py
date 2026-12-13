import asyncio
import json
import sys
import textwrap

import pytest

from xiaodou_host import telemetry
from xiaodou_host.memory import Memory
from xiaodou_host.tasks.runner import Runner
from xiaodou_host.tasks.store import TaskStore
from xiaodou_host.tasks.workdirs import Picker, Workdir, load_workdirs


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
def store(tmp_path):
    return TaskStore(tmp_path / "t.db")


@pytest.fixture
def dirs(tmp_path):
    mac, work = tmp_path / "mac", tmp_path / "work-repo"
    mac.mkdir()
    work.mkdir()
    return [Workdir(mac, "这台 Mac 的事：排错、清理；导出聊天记录"), Workdir(work, "公司工作：写周报、查工单")]


def chat_replying(reply, seen=None):
    async def chat(messages):
        if seen is not None:
            seen.append(messages)
        return reply
    return chat


FAKE = '''
import json, os, sys
open(os.environ["OUT"], "w").write(json.dumps({"cwd": os.getcwd(), "prompt": sys.argv[-1]}))
print(json.dumps({"type": "result", "is_error": False, "result": "好了。"}))
'''


async def run_task(store, tmp_path, picker, request="导出聊天记录", monkeypatch=None):
    script = tmp_path / "fake_claude.py"
    script.write_text(textwrap.dedent(FAKE))
    out = tmp_path / "seen.json"
    monkeypatch.setenv("OUT", str(out))
    finished = asyncio.Queue()

    async def on_finished(task):
        await finished.put(task)
    runner = Runner(store, tmp_path / "w", on_finished, command=[sys.executable, str(script)], picker=picker)
    loop = asyncio.create_task(runner.loop())
    t = runner.submit(request)
    done = await asyncio.wait_for(finished.get(), 15)
    loop.cancel()
    return t, done, json.loads(out.read_text())


def test_load_workdirs_skips_bad_rows(tmp_path):
    rows = [{"path": "~/x", "about": "某事"}, {"path": "/y"}, "z", {"about": "没有路径"}]
    got = load_workdirs(rows)
    assert len(got) == 1 and got[0].path.is_absolute() and got[0].about == "某事"
    assert load_workdirs(None) == []


async def test_picked_dir_is_cwd_and_prompt(store, tmp_path, dirs, events, monkeypatch):
    picker = Picker(dirs, chat_replying(json.dumps({"path": str(dirs[0].path), "why": "导出聊天记录是 Mac 上的事"})))
    t, done, seen = await run_task(store, tmp_path, picker, monkeypatch=monkeypatch)
    assert done.status == "done"
    assert seen["cwd"] == str(dirs[0].path.resolve())
    outdir = tmp_path / "w" / str(t.id)
    assert str(dirs[0].path) in seen["prompt"] and str(outdir) in seen["prompt"]
    assert "不要在当前目录留临时文件" in seen["prompt"]
    assert "对外发送" in seen["prompt"] and "原话明确要求" in seen["prompt"]
    assert (outdir / "stream.jsonl").exists() and not (dirs[0].path / "stream.jsonl").exists()
    row = store.get(t.id)
    assert row.workdir == str(dirs[0].path) and "Mac" in row.workdir_why
    ev = events.kinds("task.workdir")[0]
    assert ev["task_id"] == t.id and ev["path"] == str(dirs[0].path) and ev["candidates"] == 2
    assert ev["fallback"] is None and ev["ms"] >= 0
    assert events.kinds("task.started")[0]["cwd"] == str(dirs[0].path)


async def test_none_fit_runs_in_default_dir(store, tmp_path, dirs, events, monkeypatch):
    picker = Picker(dirs, chat_replying('{"path": "", "why": "提醒和这些目录无关"}'))
    t, done, seen = await run_task(store, tmp_path, picker, "提醒我明天九点出门", monkeypatch)
    assert seen["cwd"] == str((tmp_path / "w" / str(t.id)).resolve())
    assert "本任务专用目录" in seen["prompt"]
    row = store.get(t.id)
    assert row.workdir is None and row.workdir_why.startswith("[none_fit]")
    assert events.kinds("task.workdir")[0]["fallback"] == "none_fit"


async def test_missing_dir_falls_back(store, tmp_path, events, monkeypatch):
    gone = [Workdir(tmp_path / "gone", "某类事")]
    t, done, seen = await run_task(store, tmp_path, Picker(gone, chat_replying(json.dumps({"path": str(tmp_path / "gone")}))), monkeypatch=monkeypatch)
    assert seen["cwd"] == str((tmp_path / "w" / str(t.id)).resolve())
    assert store.get(t.id).workdir is None and "[missing]" in store.get(t.id).workdir_why
    assert events.kinds("task.workdir_missing")[0]["path"] == str(tmp_path / "gone")
    assert events.kinds("task.workdir")[0]["fallback"] == "missing"


async def test_dir_removed_after_pick_falls_back(store, tmp_path, events, monkeypatch):
    script = tmp_path / "fake_claude.py"
    script.write_text(textwrap.dedent(FAKE))
    monkeypatch.setenv("OUT", str(tmp_path / "seen.json"))
    t = store.add("写周报")
    store.set_workdir(t.id, str(tmp_path / "removed"), "公司工作")  # picked, then the directory went away
    finished = asyncio.Queue()

    async def on_finished(task):
        await finished.put(task)
    runner = Runner(store, tmp_path / "w", on_finished, command=[sys.executable, str(script)])
    loop = asyncio.create_task(runner.loop())
    await asyncio.wait_for(finished.get(), 15)
    loop.cancel()
    seen = json.loads((tmp_path / "seen.json").read_text())
    assert seen["cwd"] == str((tmp_path / "w" / str(t.id)).resolve())
    assert store.get(t.id).workdir is None and "[missing]" in store.get(t.id).workdir_why
    assert events.kinds("task.workdir_missing")[0]["path"] == str(tmp_path / "removed")


@pytest.mark.parametrize("reply", ["我不知道", '{"path": "/not/in/the/table"}'])
async def test_model_error_falls_back(store, tmp_path, dirs, events, monkeypatch, reply):
    t, done, seen = await run_task(store, tmp_path, Picker(dirs, chat_replying(reply)), monkeypatch=monkeypatch)
    assert done.status == "done" and seen["cwd"] == str((tmp_path / "w" / str(t.id)).resolve())
    assert events.kinds("task.workdir")[0]["fallback"] == "error"


async def test_spoken_correction_reaches_the_pick(tmp_path, dirs):
    mem = Memory(tmp_path / "t.db")
    mem.add("导出聊天记录这类事去 mac 那个目录做", "explicit", [], ["2026-12-13"], "voice")
    seen = []
    p = await Picker(dirs, chat_replying(json.dumps({"path": str(dirs[0].path)}), seen), mem).pick("把和张三的聊天记录导出来")
    system = seen[0][0]["content"]
    assert "导出聊天记录这类事去 mac 那个目录做" in system
    assert str(dirs[0].path) in system and str(dirs[1].path) in system
    assert seen[0][1]["content"].endswith("把和张三的聊天记录导出来")
    assert p.path == dirs[0].path


async def test_no_picker_keeps_old_behaviour(store, tmp_path, monkeypatch):
    t, done, seen = await run_task(store, tmp_path, None, monkeypatch=monkeypatch)
    assert seen["cwd"] == str((tmp_path / "w" / str(t.id)).resolve())
    assert store.get(t.id).workdir is None and store.get(t.id).workdir_why is None
