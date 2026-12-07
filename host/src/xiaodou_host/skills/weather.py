from typing import Any

from .registry import Skill, register


async def get_current_weather(city: str) -> dict[str, Any]:
    raise NotImplementedError("POC-2: choose a weather data source, see docs/open-questions.md")


register(
    Skill(
        name="get_current_weather",
        description="获取指定城市的当前天气",
        parameters={
            "type": "object",
            "properties": {"city": {"type": "string", "description": "城市名，例如 北京"}},
            "required": ["city"],
        },
        run=get_current_weather,
    )
)
