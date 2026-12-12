"""xiaodou-logs: browse session events, turn latency, cost and device telemetry.

  xiaodou-logs                 recent sessions
  xiaodou-logs show <id>       one session as a timeline (id prefix is enough)
  xiaodou-logs stats [--days]  per-day latency, routes, tasks, cost, device counters
"""

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

from .report import daily_stats, session_summary, turns
from .store import TelemetryStore

DEFAULT_DATA_DIR = "~/.local/share/xiaodou"


def fmt_s(v: float | None) -> str:
    return "-" if v is None else f"{v:.1f}s"


def brief(kind: str, d: dict) -> str:
    if kind in ("user.text", "assistant.text"):
        return d.get("text", "")
    if kind == "tool.call":
        return f"{d.get('name')}({d.get('arguments', '')})"
    if kind == "tool.result":
        return f"{d.get('name')} {d.get('ms', 0):.0f}ms {str(d.get('result', ''))[:120]}"
    if kind == "route":
        return f"{d.get('route')} p={d.get('confidence', 0):.2f} {d.get('ms', 0):.0f}ms"
    if kind == "quick":
        return f"{d.get('type')} {d.get('ms', 0):.0f}ms"
    if kind == "announce":
        return f"{'完成' if d.get('ok') else '没播完'} {d.get('text', '')}"
    if kind == "task.finished":
        cost = d.get("cost_usd")
        return (f"#{d.get('task_id')} {d.get('status')} {d.get('duration_s', 0):.0f}s {d.get('num_turns') or '-'} 轮 "
                f"${cost if cost is not None else '-'} {d.get('link') or d.get('error') or ''}")
    if kind == "usage":
        return f"{d.get('source')} {d.get('total_tokens')} tokens"
    if kind == "device.telemetry":
        return " ".join(f"{k}={v}" for k, v in d.items() if k != "device_id")
    return json.dumps(d, ensure_ascii=False)[:160] if d else ""


def cmd_list(store: TelemetryStore, limit: int) -> None:
    rows = store.sessions(limit)
    if not rows:
        print("还没有会话记录。")
        return
    print(f"{'会话':<10}{'开始':<16}{'时长':>7}{'轮数':>5}{'时延中位':>9}{'打断':>5}{'任务':>5}  {'触发':<7}结束原因")
    for s in rows:
        m = session_summary(s, store.events(session_id=s["id"]))
        print(f"{s['id'][:8]:<10}{m['started']:<16}{m['duration_s']:>6.0f}s{m['turns']:>5}{fmt_s(m['latency_p50']):>9}"
              f"{m['interrupts']:>5}{m['tasks']:>5}  {s.get('trigger') or '-':<7}{m['end_reason']}")


def cmd_show(store: TelemetryStore, prefix: str) -> int:
    s = store.find_session(prefix)
    if s is None:
        print(f"找不到唯一匹配 {prefix} 的会话。", file=sys.stderr)
        return 1
    evs = store.events(session_id=s["id"])
    task_ids = {e.data.get("task_id") for e in evs if e.kind == "task.submitted"}
    if task_ids:
        later = store.events(since=s["started_at"])
        evs = sorted(evs + [e for e in later if e.session_id is None and e.kind.startswith("task.")
                            and e.data.get("task_id") in task_ids], key=lambda e: e.ts)
    t0 = s["started_at"]
    print(f"会话 {s['id']}  {datetime.fromtimestamp(t0):%Y-%m-%d %H:%M:%S}  设备 {s.get('device_id') or '-'}  触发 {s.get('trigger') or '-'}")
    for e in evs:
        if e.kind in ("device.telemetry",):
            continue
        print(f"  +{e.ts - t0:7.2f}s  {e.kind:<22} {brief(e.kind, e.data)}")
    ts = turns(evs)
    if ts:
        print("\n每轮（时延 = 用户说完到小豆开始出声）")
        for i, t in enumerate(ts, 1):
            extra = []
            if t.route:
                extra.append(f"判定 {t.route} {t.route_ms or 0:.0f}ms")
            if t.quick_ms:
                extra.append(f"快答 {t.quick_ms:.0f}ms")
            if t.task_id:
                extra.append(f"任务 #{t.task_id}")
            print(f"  {i:>2}. {fmt_s(t.latency_s):>6}  {t.text[:40]}  {'，'.join(extra)}")
    if s.get("audio_dir"):
        print(f"\n录音：{s['audio_dir']}/up.wav（设备上送，AEC 后）  {s['audio_dir']}/down.wav（下发播放）")
    return 0


def cmd_stats(store: TelemetryStore, days: int) -> None:
    since = time.time() - days * 86400
    rows = daily_stats(store.events(since=since))
    if not rows:
        print(f"最近 {days} 天没有数据。")
        return
    for r in rows:
        print(f"{r['day']}  会话 {r['sessions']}  轮数 {r['turns']}  "
              f"时延 p50 {fmt_s(r['latency_p50'])} p90 {fmt_s(r['latency_p90'])}（简单问题 p50 {fmt_s(r['simple_latency_p50'])}）  打断 {r['interrupts']}")
        print(f"            判定 {r['routes'] or '-'}  任务 完成 {r['tasks_done']} 失败 {r['tasks_failed']}  "
              f"任务费用 ${r['task_cost_usd']}  tokens {r['tokens'] or '-'}")
        print(f"            播报 完成 {r['announce_ok']} 没播完 {r['announce_failed']}  云端错误 {r['cloud_errors']}  设备 {r['device'] or '-'}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="xiaodou-logs")
    p.add_argument("--data-dir", default=DEFAULT_DATA_DIR)
    sub = p.add_subparsers(dest="cmd")
    ls = sub.add_parser("list")
    ls.add_argument("-n", type=int, default=20)
    sh = sub.add_parser("show")
    sh.add_argument("session")
    st = sub.add_parser("stats")
    st.add_argument("--days", type=int, default=7)
    a = p.parse_args(argv)
    db = Path(a.data_dir).expanduser() / "telemetry.db"
    if not db.exists():
        print(f"没有找到 {db}。后台还没记录过会话。", file=sys.stderr)
        return 1
    store = TelemetryStore(db)
    if a.cmd == "show":
        return cmd_show(store, a.session)
    if a.cmd == "stats":
        cmd_stats(store, a.days)
    else:
        cmd_list(store, getattr(a, "n", 20))
    return 0


if __name__ == "__main__":
    sys.exit(main())
