"""Structured session events.

emit() writes one event to the active sink (the SQLite store in the host; nothing in tests unless set).
Events carry the session id from current_session, which DeviceSession sets while it creates its tasks.
"""

import contextvars
import json
import logging
import time
from typing import Any, Protocol

log = logging.getLogger("xiaodou.events")

current_session: contextvars.ContextVar[str | None] = contextvars.ContextVar("xiaodou_session", default=None)

QUIET = {"device.telemetry", "usage"}  # logged at DEBUG only


class Sink(Protocol):
    def write(self, ts: float, session_id: str | None, kind: str, data: dict[str, Any]) -> None: ...


_sink: Sink | None = None


def set_sink(sink: Sink | None) -> None:
    global _sink
    _sink = sink


def emit(kind: str, session_id: str | None = None, **data: Any) -> None:
    sid = session_id or current_session.get()
    (log.debug if kind in QUIET else log.info)("%s %s", kind, json.dumps(data, ensure_ascii=False)[:500])
    if _sink is None:
        return
    try:
        _sink.write(time.time(), sid, kind, data)
    except Exception:
        log.exception("telemetry write failed: %s", kind)
