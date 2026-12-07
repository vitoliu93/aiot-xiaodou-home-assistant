import pytest

from xiaodou_host.session.state import Event, SessionMachine, State


def test_full_cycle():
    m = SessionMachine()
    assert m.fire(Event.START) is State.ACTIVE
    assert m.fire(Event.IDLE_TIMEOUT) is State.CLOSING
    assert m.fire(Event.CLOSED) is State.IDLE


def test_invalid_event():
    with pytest.raises(ValueError):
        SessionMachine().fire(Event.END)
