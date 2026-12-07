"""Path A: StartVoiceChat hybrid orchestration (OutputMode=1 + LLMConfig).

OpenAPI calls (StartVoiceChat / StopVoiceChat) run here.
Room audio goes through host/rtc_bridge over a Unix socket.
"""


class RtcSession:
    async def start(self) -> None:
        raise NotImplementedError("POC-3")
