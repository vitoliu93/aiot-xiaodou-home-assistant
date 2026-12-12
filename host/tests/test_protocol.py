import json

import pytest

from xiaodou_host.gateway import protocol
from xiaodou_host.skills import REGISTRY


def test_frame_bytes():
    assert protocol.FRAME_BYTES == 640


def test_roundtrip():
    assert protocol.decode(protocol.encode("ping", ts=1)) == {"type": "ping", "ts": 1}


def test_unknown_type():
    with pytest.raises(ValueError):
        protocol.decode('{"type":"volume","level":3}')


def test_weather_registered():
    assert "get_current_weather" in REGISTRY


def test_session_request_and_push_trigger():
    assert json.loads(protocol.encode("session.request", reason="push")) == {"type": "session.request", "reason": "push"}
    assert protocol.decode('{"type": "session.start", "trigger": "push"}')["trigger"] == "push"
