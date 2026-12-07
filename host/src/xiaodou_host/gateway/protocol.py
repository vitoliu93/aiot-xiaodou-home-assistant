"""Control messages. Spec: docs/protocol.md"""

import json
from typing import Any

SAMPLE_RATE = 16000
FRAME_MS = 20
FRAME_BYTES = SAMPLE_RATE * FRAME_MS // 1000 * 2

DEVICE_TYPES = {"hello", "session.start", "session.end", "interrupt", "playback.flushed", "ping", "pong", "error", "telemetry"}


def encode(type_: str, **fields: Any) -> str:
    return json.dumps({"type": type_, **fields}, ensure_ascii=False)


def decode(text: str) -> dict[str, Any]:
    msg = json.loads(text)
    if msg.get("type") not in DEVICE_TYPES:
        raise ValueError(f"unknown message type: {msg.get('type')!r}")
    return msg
