from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Literal, Protocol


@dataclass(frozen=True)
class CloudEvent:
    kind: Literal["interrupted", "closed", "text"]
    text: str = ""  # kind "text": the words of the reply now playing


class CloudSession(Protocol):
    """One voice session with the cloud. Audio is PCM int16 mono 16 kHz both ways."""

    async def start(self) -> None: ...
    async def send_audio(self, pcm: bytes) -> None: ...
    def receive(self) -> AsyncIterator[bytes | CloudEvent]: ...
    async def interrupt(self) -> None: ...
    async def announce(self, text: str) -> bool: ...
    async def close(self) -> None: ...
