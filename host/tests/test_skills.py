import json

import pytest

from xiaodou_host.skills import REGISTRY, Skill, call
from xiaodou_host.skills.registry import register


@pytest.fixture
def echo_skill():
    async def run(text: str):
        return {"echo": text}
    register(Skill("echo", "echo", {"type": "object"}, run))
    yield
    REGISTRY.pop("echo")


async def test_call_ok(echo_skill):
    assert json.loads(await call("echo", '{"text": "你好"}')) == {"echo": "你好"}


async def test_call_unknown():
    assert "unknown tool" in await call("nope", "{}")


async def test_call_bad_args(echo_skill):
    assert "error" in json.loads(await call("echo", '{"wrong": 1}'))


def test_tools_declared():
    assert "get_current_weather" in REGISTRY
    tool = REGISTRY["get_current_weather"].as_tool()
    assert tool["name"] == "get_current_weather" and tool["parameters"]["required"] == ["location"]

