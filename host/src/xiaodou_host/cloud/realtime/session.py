"""Path B: Seeduplex Realtime WebSocket. Tools via session.tools."""

ENDPOINT = "wss://openspeech.bytedance.com/api/v3/duplex/realtime/dialogue"


class RealtimeSession:
    async def start(self) -> None:
        raise NotImplementedError("fallback path")
