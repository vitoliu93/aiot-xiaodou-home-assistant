import asyncio
import json
import wave
from datetime import date

import pytest
import websockets

from xiaodou_host import telemetry
from xiaodou_host.cloud.fake import FakeCloudSession
from xiaodou_host.gateway.protocol import FRAME_BYTES
from xiaodou_host.gateway.server import make_handler
from xiaodou_host.telemetry import cli
from xiaodou_host.telemetry.recorder import purge
from xiaodou_host.telemetry.report import daily_stats, percentile, turns
from xiaodou_host.telemetry.store import Event, TelemetryStore


@pytest.fixture
def store(tmp_path):
    s = TelemetryStore(tmp_path / "telemetry.db")
    telemetry.set_sink(s)
    yield s
    telemetry.set_sink(None)


def test_emit_uses_context_session(store):
    telemetry.emit("a", x=1)
    token = telemetry.current_session.set("s1")
    telemetry.emit("b")
    telemetry.emit("c", session_id="s2")
    telemetry.current_session.reset(token)
    assert [(e.session_id, e.kind, e.data) for e in store.events()] == [(None, "a", {"x": 1}), ("s1", "b", {}), ("s2", "c", {})]


async def test_gateway_records_session(store, tmp_path):
    clouds = []

    def factory():
        clouds.append(FakeCloudSession())
        telemetry.emit("from_cloud_factory")  # runs inside the session scope
        return clouds[-1]

    server = await websockets.serve(make_handler(factory, 30, audio_root=tmp_path / "sessions"), "127.0.0.1", 0)
    url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/device"
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"type": "hello", "device_id": "box3", "fw_version": "0.1", "reset_reason": "poweron"}))
        await ws.send(json.dumps({"type": "telemetry", "uptime_s": 5, "rssi_dbm": -50}))
        await ws.send(json.dumps({"type": "session.start", "trigger": "wake"}))
        started = json.loads(await asyncio.wait_for(ws.recv(), 2))
        frame = b"\x10\x27" * (FRAME_BYTES // 2)
        for _ in range(5):
            await ws.send(frame)
        for _ in range(5):
            await asyncio.wait_for(ws.recv(), 2)  # fake cloud echoes it back as downlink
        await ws.send(json.dumps({"type": "interrupt"}))
        await ws.send(json.dumps({"type": "telemetry", "uptime_s": 15, "playback_underruns": 1}))
        await ws.send(json.dumps({"type": "session.end", "reason": "user"}))
        await asyncio.sleep(0.1)
    server.close()
    await server.wait_closed()

    sid = started["session_id"]
    s = store.find_session(sid[:8])
    assert s["device_id"] == "box3" and s["trigger"] == "wake" and s["end_reason"] == "user"
    kinds = [(e.session_id, e.kind) for e in store.events()]
    assert (None, "device.hello") in kinds and (None, "device.telemetry") in kinds
    assert [k for sid_, k in kinds if sid_ == sid] == [
        "session.start", "from_cloud_factory", "interrupt", "device.telemetry", "session.end"]
    for name in ("up.wav", "down.wav"):
        with wave.open(f"{s['audio_dir']}/{name}") as w:
            assert w.getframerate() == 16000 and w.getnframes() >= 5 * FRAME_BYTES // 2


def ev(ts, kind, sid="s", **data):
    return Event(ts, sid, kind, data)


def test_turns_and_latency():
    evs = [
        ev(0, "session.start"),
        ev(1, "user.speech_start"), ev(2, "user.text", text="北京天气"),
        ev(2.5, "tool.call", name="handle_request"), ev(3.0, "route", route="simple", confidence=1.0, ms=400),
        ev(5.0, "quick", type="data", ms=2000), ev(6.5, "assistant.audio_start"), ev(7, "assistant.text", text="晴"),
        ev(9, "user.text", text="你好"), ev(9.4, "assistant.audio_start"),
    ]
    t = turns(evs)
    assert [(x.text, x.latency_s, x.route, x.quick_ms) for x in t] == [
        ("北京天气", 4.5, "simple", 2000), ("你好", pytest.approx(0.4), None, None)]
    assert t[0].tools == ["handle_request"] and t[0].reply == "晴"


def test_percentile():
    assert percentile([], 0.5) is None
    assert percentile([1, 2, 3, 4], 0.5) == 2.5
    assert percentile([5], 0.9) == 5


def test_daily_stats_device_counters_across_reboot():
    base = 1_800_000_000
    tel = [dict(uptime_s=10, wake_count=1, playback_underruns=0, rssi_dbm=-60, min_free_heap=90000),
           dict(uptime_s=20, wake_count=3, playback_underruns=2, rssi_dbm=-70, min_free_heap=80000),
           dict(uptime_s=5, wake_count=0, playback_underruns=0),  # reboot
           dict(uptime_s=15, wake_count=2, playback_underruns=1)]
    evs = [ev(base + i, "device.telemetry", None, **d) for i, d in enumerate(tel)]
    evs += [ev(base + 10, "task.finished", None, status="done", cost_usd=0.5),
            ev(base + 11, "task.finished", None, status="failed", cost_usd=0.25),
            ev(base + 12, "usage", "s", source="seeduplex", total_tokens=100),
            ev(base + 13, "usage", "s", source="seeduplex", total_tokens=50)]
    row = daily_stats(evs)[0]
    d = row["device"]
    assert d["reboots"] == 1 and d["wake_count"] == 4 and d["playback_underruns"] == 3
    assert d["rssi_min"] == -70 and d["min_free_heap"] == 80000
    assert row["tasks_done"] == 1 and row["tasks_failed"] == 1 and row["task_cost_usd"] == 0.75
    assert row["tokens"] == {"seeduplex": 150}


def test_purge(tmp_path):
    for name in ("2026-10-01", "2026-12-01", "notes"):
        (tmp_path / name).mkdir()
    removed = purge(tmp_path, 30, today=date(2026, 12, 7))
    assert [p.name for p in removed] == ["2026-10-01"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["2026-12-01", "notes"]


def test_cli(store, tmp_path, capsys):
    telemetry.emit("session.start", session_id="abcdef123456", trigger="button", device_id="box3")
    telemetry.emit("user.text", session_id="abcdef123456", text="你好")
    telemetry.emit("assistant.audio_start", session_id="abcdef123456")
    telemetry.emit("session.end", session_id="abcdef123456", reason="idle")
    assert cli.main(["--data-dir", str(tmp_path)]) == 0
    assert "abcdef12" in capsys.readouterr().out
    assert cli.main(["--data-dir", str(tmp_path), "show", "abc"]) == 0
    out = capsys.readouterr().out
    assert "user.text" in out and "你好" in out and "每轮" in out
    assert cli.main(["--data-dir", str(tmp_path), "stats", "--days", "1"]) == 0
    assert "会话 1" in capsys.readouterr().out
    assert cli.main(["--data-dir", str(tmp_path), "show", "zzz"]) == 1
