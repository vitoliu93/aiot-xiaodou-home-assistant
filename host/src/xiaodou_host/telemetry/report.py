"""Turn raw events into turns, session summaries and daily stats. Pure functions over Event lists."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .store import Event


@dataclass
class Turn:
    ts: float  # user.text
    text: str
    latency_s: float | None = None  # user.text -> next assistant.audio_start
    route: str | None = None
    route_conf: float | None = None
    route_ms: float | None = None
    quick_ms: float | None = None
    tools: list[str] = field(default_factory=list)
    task_id: int | None = None
    reply: str | None = None


def percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    v = sorted(values)
    k = (len(v) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def turns(events: list[Event]) -> list[Turn]:
    out: list[Turn] = []
    for e in events:
        cur = out[-1] if out else None
        if e.kind == "user.text":
            out.append(Turn(e.ts, e.data.get("text", "")))
        elif cur is None:
            continue
        elif e.kind == "assistant.audio_start" and cur.latency_s is None:
            cur.latency_s = e.ts - cur.ts
        elif e.kind == "assistant.text" and cur.reply is None:
            cur.reply = e.data.get("text")
        elif e.kind == "tool.call":
            cur.tools.append(e.data.get("name", ""))
        elif e.kind == "route":
            cur.route, cur.route_conf, cur.route_ms = e.data.get("route"), e.data.get("confidence"), e.data.get("ms")
        elif e.kind == "quick":
            cur.quick_ms = e.data.get("ms")
        elif e.kind == "task.submitted":
            cur.task_id = e.data.get("task_id")
    return out


def tokens(events: list[Event]) -> dict[str, int]:
    """Total tokens by source: seeduplex, router, quick."""
    total: dict[str, int] = defaultdict(int)
    for e in events:
        if e.kind == "usage":
            total[e.data.get("source", "?")] += int(e.data.get("total_tokens") or 0)
    return dict(total)


def session_summary(session: dict[str, Any], events: list[Event]) -> dict[str, Any]:
    ts = turns(events)
    lat = [t.latency_s for t in ts if t.latency_s is not None]
    end = session.get("ended_at") or (events[-1].ts if events else session["started_at"])
    return {
        "id": session["id"],
        "started": datetime.fromtimestamp(session["started_at"]).strftime("%m-%d %H:%M:%S"),
        "duration_s": end - session["started_at"],
        "trigger": session.get("trigger"),
        "end_reason": session.get("end_reason") or "（进行中）",
        "turns": len(ts),
        "latency_p50": percentile(lat, 0.5),
        "interrupts": sum(e.kind == "interrupt" for e in events),
        "tasks": sum(e.kind == "task.submitted" for e in events),
    }


def daily_stats(events: list[Event]) -> list[dict[str, Any]]:
    by_day: dict[str, list[Event]] = defaultdict(list)
    for e in events:
        by_day[datetime.fromtimestamp(e.ts).strftime("%Y-%m-%d")].append(e)
    rows = []
    for day in sorted(by_day):
        evs = by_day[day]
        sessions = defaultdict(list)
        for e in evs:
            if e.session_id:
                sessions[e.session_id].append(e)
        all_turns = [t for s in sessions.values() for t in turns(s)]
        lat = [t.latency_s for t in all_turns if t.latency_s is not None]
        simple_lat = [t.latency_s for t in all_turns if t.latency_s is not None and t.route == "simple"]
        finished = [e for e in evs if e.kind == "task.finished"]
        tel = [e.data for e in evs if e.kind == "device.telemetry"]
        rows.append({
            "day": day,
            "sessions": sum(e.kind == "session.start" for e in evs),
            "turns": len(all_turns),
            "latency_p50": percentile(lat, 0.5),
            "latency_p90": percentile(lat, 0.9),
            "simple_latency_p50": percentile(simple_lat, 0.5),
            "interrupts": sum(e.kind == "interrupt" for e in evs),
            "routes": dict(sorted(_count(e.data.get("route") for e in evs if e.kind == "route").items())),
            "tasks_done": sum(e.data.get("status") == "done" for e in finished),
            "tasks_failed": sum(e.data.get("status") == "failed" for e in finished),
            "task_cost_usd": round(sum(float(e.data.get("cost_usd") or 0) for e in finished), 2),
            "tokens": tokens(evs),
            "announce_ok": sum(e.kind == "announce" and e.data.get("ok") for e in evs),
            "announce_failed": sum(e.kind == "announce" and not e.data.get("ok") for e in evs),
            "cloud_errors": sum(e.kind == "cloud.error" for e in evs),
            "device": _device_deltas(tel),
        })
    return rows


def _count(items) -> dict[str, int]:
    c: dict[str, int] = defaultdict(int)
    for i in items:
        c[str(i)] += 1
    return c


COUNTERS = ("wake_count", "button_count", "playback_underruns", "playback_overflows", "uplink_dropped_frames", "ws_reconnects")


def _device_deltas(samples: list[dict[str, Any]]) -> dict[str, Any]:
    """Counters are cumulative since boot; a drop in uptime_s means a reboot, so sum per boot."""
    if not samples:
        return {}
    out: dict[str, Any] = {k: 0 for k in COUNTERS}
    out["reboots"] = 0
    first = prev = samples[0]
    for s in samples[1:]:
        if s.get("uptime_s", 0) < prev.get("uptime_s", 0):
            out["reboots"] += 1
            for k in COUNTERS:
                out[k] += prev.get(k, 0) - first.get(k, 0)
            first = s
        prev = s
    for k in COUNTERS:
        out[k] += prev.get(k, 0) - first.get(k, 0)
    rssi = [s["rssi_dbm"] for s in samples if "rssi_dbm" in s]
    heap = [s["min_free_heap"] for s in samples if "min_free_heap" in s]
    if rssi:
        out["rssi_min"] = min(rssi)
    if heap:
        out["min_free_heap"] = min(heap)
    return out
