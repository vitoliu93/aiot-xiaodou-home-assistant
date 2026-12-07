"""SQLite event store: one row per event, plus a sessions table for quick listing."""

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA = """
create table if not exists sessions (
  id text primary key,
  device_id text,
  trigger text,
  started_at real not null,
  ended_at real,
  end_reason text,
  audio_dir text
);
create table if not exists events (
  id integer primary key autoincrement,
  ts real not null,
  session_id text,
  kind text not null,
  data text not null
);
create index if not exists events_session on events(session_id, ts);
create index if not exists events_ts on events(ts);
"""


@dataclass
class Event:
    ts: float
    session_id: str | None
    kind: str
    data: dict[str, Any]


class TelemetryStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def write(self, ts: float, session_id: str | None, kind: str, data: dict[str, Any]) -> None:
        self.db.execute("insert into events (ts, session_id, kind, data) values (?, ?, ?, ?)",
                        (ts, session_id, kind, json.dumps(data, ensure_ascii=False)))
        if kind == "session.start" and session_id:
            self.db.execute("insert or replace into sessions (id, device_id, trigger, started_at, audio_dir) values (?, ?, ?, ?, ?)",
                            (session_id, data.get("device_id"), data.get("trigger"), ts, data.get("audio_dir")))
        elif kind == "session.end" and session_id:
            self.db.execute("update sessions set ended_at=?, end_reason=? where id=?", (ts, data.get("reason"), session_id))

    def sessions(self, limit: int = 20, since: float | None = None) -> list[dict[str, Any]]:
        if since is None:
            rows = self.db.execute("select * from sessions order by started_at desc limit ?", (limit,))
        else:
            rows = self.db.execute("select * from sessions where started_at >= ? order by started_at", (since,))
        return [dict(r) for r in rows]

    def find_session(self, prefix: str) -> dict[str, Any] | None:
        rows = self.db.execute("select * from sessions where id like ? order by started_at desc", (prefix + "%",)).fetchall()
        return dict(rows[0]) if len(rows) == 1 else None

    def events(self, session_id: str | None = None, since: float | None = None, until: float | None = None) -> list[Event]:
        sql, args = "select ts, session_id, kind, data from events where 1=1", []
        if session_id is not None:
            sql += " and session_id=?"
            args.append(session_id)
        if since is not None:
            sql += " and ts>=?"
            args.append(since)
        if until is not None:
            sql += " and ts<?"
            args.append(until)
        rows = self.db.execute(sql + " order by ts, id", args)
        return [Event(r["ts"], r["session_id"], r["kind"], json.loads(r["data"])) for r in rows]
