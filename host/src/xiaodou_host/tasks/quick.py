"""Handle a simple request now: one Ark chat call that may pick tools from skills.REGISTRY.

Tool results go back to Seeduplex as data, without a second Ark call: Seeduplex words them itself.
"""

from typing import Any

import httpx

from ..clock import today
from ..skills import REGISTRY, Skill, call

ARK_URL = "https://ark.cn-beijing.volces.com/api/v3/chat/completions"
SYSTEM = (
    "你是家用语音助手的后台。需要实时数据时调用工具。直接回答时，答案会被念给用户听：用口语，先给结论，不超过 80 字，不用列表和 Markdown。"
    "前面的历史记录是你和用户之前的对话、查询和任务，用来理解「刚才那个」「那上海呢」这类指代；"
    "天气、新闻、时间、价格这类会变的事，历史里的答案已经过时，要重新调用工具查，不要照搬。"
)


FRESH = "以上是历史记录。下面是现在的请求：涉及天气、新闻、时间、价格这类会变的数据，必须重新调用工具查，不能用历史里的数值。"


async def answer(request: str, api_key: str, model: str, reasoning_effort: str = "none",
                 client: httpx.AsyncClient | None = None, history: list[dict[str, str]] | None = None,
                 tools: dict[str, Skill] | None = None) -> dict[str, Any]:
    """Returns {"answer": text} or {"data": [tool results]}, plus "usage". history: earlier messages from the tape.
    tools: extra tools for this call on top of skills.REGISTRY (the memory tools)."""
    registry = {**REGISTRY, **(tools or {})}
    messages = [
        {"role": "system", "content": f"{SYSTEM}\n现在是 {today()}。"},
        *(history or []),
        *([{"role": "system", "content": FRESH}] if history else []),
        {"role": "user", "content": request},
    ]
    body: dict[str, Any] = {"model": model, "messages": messages, "max_tokens": 400, "reasoning_effort": reasoning_effort}
    if registry:
        body["tools"] = [s.as_openai_tool() for s in registry.values()]
    own = client is None
    client = client or httpx.AsyncClient(timeout=30)
    try:
        r = await client.post(ARK_URL, json=body, headers={"Authorization": f"Bearer {api_key}"})
        r.raise_for_status()
        body = r.json()
        usage = body.get("usage") or {}
        msg = body["choices"][0]["message"]
        calls = msg.get("tool_calls") or []
        if not calls:
            return {"answer": msg.get("content") or "", "usage": usage}
        results = [await call(tc["function"]["name"], tc["function"].get("arguments") or "{}", registry) for tc in calls]
        return {"data": results, "tools": [tc["function"]["name"] for tc in calls], "usage": usage}
    finally:
        if own:
            await client.aclose()
