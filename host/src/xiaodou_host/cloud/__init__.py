from ..config import Config
from ..skills import Skill
from .base import Activity, CloudEvent, CloudSession


def create_session(config: Config, tools: dict[str, Skill] | None = None, tape=None) -> CloudSession:
    if config.cloud.path == "fake":
        from .fake import FakeCloudSession

        return FakeCloudSession()
    from .realtime.session import RealtimeSession

    s = config.settings.get("seeduplex", {})
    return RealtimeSession(
        api_key=config.credentials["speech"]["api_key"],
        voice=s.get("voice", ""),
        instructions=s.get("instructions", ""),
        tools=tools,
        think_prompt_s=s.get("think_prompt_s", 1.5),
        tape=tape,
        history_turns=int(config.settings.get("tape", {}).get("front_turns", 5)),
    )


__all__ = ["Activity", "CloudEvent", "CloudSession", "create_session"]
