"""SQLite task store. One row per long task."""

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
create table if not exists tasks (
  id integer primary key autoincrement,
  request text not null,
  status text not null default 'queued',  -- queued | running | done | failed
  created_at real not null,
  started_at real,
  finished_at real,
  summary text,
  link text,
  error text,
  announced integer not null default 0,
  acknowledged_at real,
  session_id text,
  workdir text,          -- where the executor runs; null: the default task directory
  workdir_why text       -- the picker's reason, or why it fell back
)
"""


@dataclass
class Task:
    id: int
    request: str
    status: str
    created_at: float
    started_at: float | None
    finished_at: float | None
    summary: str | None
    link: str | None
    error: str | None
    announced: int
    acknowledged_at: float | None = None
    session_id: str | None = None
    workdir: str | None = None
    workdir_why: str | None = None


class TaskStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute(SCHEMA)
        cols = {r[1] for r in self.db.execute("pragma table_info(tasks)")}
        for col, kind in (("acknowledged_at", "real"), ("session_id", "text"), ("workdir", "text"),
                          ("workdir_why", "text")):
            if col not in cols:  # migrate old databases in place; rows are never dropped
                self.db.execute(f"alter table tasks add column {col} {kind}")
        # tasks left running by a crash cannot be resumed
        self.db.execute("update tasks set status='failed', error='后台重启，任务中断' where status='running'")

    def _one(self, sql: str, *args) -> Task | None:
        row = self.db.execute(sql, args).fetchone()
        return Task(**row) if row else None

    def add(self, request: str, session_id: str | None = None) -> Task:
        cur = self.db.execute("insert into tasks (request, created_at, session_id) values (?, ?, ?)",
                              (request, time.time(), session_id))
        return self.get(cur.lastrowid)

    def set_workdir(self, task_id: int, workdir: str | None, why: str) -> None:
        self.db.execute("update tasks set workdir=?, workdir_why=? where id=?", (workdir, why, task_id))

    def get(self, task_id: int) -> Task | None:
        return self._one("select * from tasks where id=?", task_id)

    def next_queued(self) -> Task | None:
        return self._one("select * from tasks where status='queued' order by id limit 1")

    def start(self, task_id: int) -> None:
        self.db.execute("update tasks set status='running', started_at=? where id=?", (time.time(), task_id))

    def finish(self, task_id: int, summary: str, link: str | None) -> None:
        self.db.execute("update tasks set status='done', finished_at=?, summary=?, link=? where id=?",
                        (time.time(), summary, link, task_id))

    def fail(self, task_id: int, error: str) -> None:
        self.db.execute("update tasks set status='failed', finished_at=?, error=? where id=?", (time.time(), error, task_id))

    def recent(self, limit: int = 5) -> list[Task]:
        return [Task(**r) for r in self.db.execute("select * from tasks order by id desc limit ?", (limit,))]

    def search(self, keyword: str, limit: int = 5) -> list[Task]:
        like = f"%{keyword}%"
        rows = self.db.execute("select * from tasks where request like ? or summary like ? order by id desc limit ?",
                               (like, like, limit))
        found = [Task(**r) for r in rows]
        if found:
            return found
        # spoken keywords are loose ("日报写没写"): rank by shared two-character pieces
        pieces = {keyword[i:i + 2] for i in range(len(keyword) - 1)} - {"  "}
        scored = []
        for r in self.db.execute("select * from tasks order by id desc limit 200"):
            text = f"{r['request']} {r['summary'] or ''}"
            score = sum(p in text for p in pieces)
            if score:
                scored.append((score, Task(**r)))
        scored.sort(key=lambda s: (-s[0], -s[1].id))
        return [t for _, t in scored[:limit]]

    def unannounced(self) -> list[Task]:
        rows = self.db.execute("select * from tasks where status in ('done','failed') and announced=0 order by id")
        return [Task(**r) for r in rows]

    def mark_announced(self, task_id: int) -> None:
        self.db.execute("update tasks set announced=1 where id=?", (task_id,))

    def acknowledge(self, task_id: int) -> None:
        """The user said they know about it: never announce it again. Status stays as is."""
        self.db.execute("update tasks set announced=1, acknowledged_at=? where id=?", (time.time(), task_id))
