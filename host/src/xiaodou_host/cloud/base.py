from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Literal, Protocol


@dataclass
class Activity:
    """What keeps a quiet session open. Times are time.monotonic()."""

    user_talking: bool = False  # a start with no end yet; may stay true after a false start, so only for telemetry
    user_last: float = 0.0  # last recognition event: start, partial text, end, failure
    tools_running: int = 0
    tools_last: float = 0.0  # when the last tool call returned


@dataclass(frozen=True)
class CloudEvent:
    kind: Literal["interrupted", "closed", "text"]
    text: str = ""  # kind "text": words for the device screen
    role: str = "assistant"  # kind "text": assistant (reply now playing), user (what the user said), thinking


class CloudSession(Protocol):
    """One voice session with the cloud. Audio is PCM int16 mono 16 kHz both ways."""

    async def start(self) -> None: ...
    async def send_audio(self, pcm: bytes) -> None: ...
    def receive(self) -> AsyncIterator[bytes | CloudEvent]: ...
    async def interrupt(self) -> None: ...
    async def announce(self, text: str) -> bool: ...
    def activity(self) -> Activity: ...
    async def close(self) -> None: ...
