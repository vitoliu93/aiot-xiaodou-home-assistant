import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    parameters: dict[str, Any]
    run: Callable[..., Awaitable[dict[str, Any]]]

    def as_tool(self) -> dict[str, Any]:
        """Seeduplex session.tools entry. Must be flat; a nested "function" object is silently ignored."""
        return {"type": "function", "name": self.name, "description": self.description, "parameters": self.parameters}

    def as_openai_tool(self) -> dict[str, Any]:
        """Ark Chat API tools entry."""
        return {"type": "function", "function": {"name": self.name, "description": self.description, "parameters": self.parameters}}


REGISTRY: dict[str, Skill] = {}


def register(skill: Skill) -> Skill:
    REGISTRY[skill.name] = skill
    return skill


async def call(name: str, arguments: str, registry: dict[str, Skill] | None = None) -> str:
    """Run a tool call. arguments is the JSON string from the model. Returns a JSON string."""
    skill = (registry if registry is not None else REGISTRY).get(name)
    if skill is None:
        return json.dumps({"error": f"unknown tool: {name}"}, ensure_ascii=False)
    try:
        kwargs = json.loads(arguments or "{}")
        result = await skill.run(**kwargs)
    except Exception as e:  # tool errors go back to the model, not up the stack
        result = {"error": f"{type(e).__name__}: {e}"}
    return json.dumps(result, ensure_ascii=False)


from . import weather  # noqa: E402,F401
