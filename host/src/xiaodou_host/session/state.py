from enum import Enum


class State(Enum):
    IDLE = "idle"
    ACTIVE = "active"
    CLOSING = "closing"


class Event(Enum):
    START = "start"
    END = "end"
    IDLE_TIMEOUT = "idle_timeout"
    ERROR = "error"
    CLOSED = "closed"


TRANSITIONS: dict[tuple[State, Event], State] = {
    (State.IDLE, Event.START): State.ACTIVE,
    (State.ACTIVE, Event.END): State.CLOSING,
    (State.ACTIVE, Event.IDLE_TIMEOUT): State.CLOSING,
    (State.ACTIVE, Event.ERROR): State.CLOSING,
    (State.CLOSING, Event.CLOSED): State.IDLE,
}


class SessionMachine:
    def __init__(self) -> None:
        self.state = State.IDLE

    def fire(self, event: Event) -> State:
        nxt = TRANSITIONS.get((self.state, event))
        if nxt is None:
            raise ValueError(f"invalid event {event.value} in state {self.state.value}")
        self.state = nxt
        return nxt
