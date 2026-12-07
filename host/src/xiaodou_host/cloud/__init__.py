import logging

from ..config import Config
from ..skills import Skill
from .base import CloudEvent, CloudSession


def create_session(config: Config, tools: dict[str, Skill] | None = None) -> CloudSession:
    if config.cloud.path == "fake":
        from .fake import FakeCloudSession

        return FakeCloudSession()
    from .realtime.session import RealtimeSession

    s = config.settings.get("seeduplex", {})
    return RealtimeSession(
        api_key=config.credentials["speech"]["api_key"],
        voice=s.get("voice", ""),
        instructions=s.get("instructions", ""),
        on_text=lambda kind, text: logging.getLogger("xiaodou.dialog").info("%s: %s", kind, text),
        tools=tools,
    )


__all__ = ["CloudEvent", "CloudSession", "create_session"]
