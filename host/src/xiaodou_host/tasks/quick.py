"""Handle a simple request now: one Ark chat call that may pick tools from skills.REGISTRY.

Tool results go back to Seeduplex as data, without a second Ark call: Seeduplex words them itself.
"""

from typing import Any

import httpx

from ..clock import today
from ..skills import REGISTRY, call

ARK_URL = "https://ark.cn-beijing.volces.com/api/v3/chat/completions"
SYSTEM = "你是家用语音助手的后台。需要实时数据时调用工具。直接回答时，答案会被念给用户听：用口语，先给结论，不超过 80 字，不用列表和 Markdown。"


async def answer(request: str, api_key: str, model: str, reasoning_effort: str = "none",
                 client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    """Returns {"answer": text} or {"data": [tool results]}, plus "usage"."""
    messages = [
        {"role": "system", "content": f"{SYSTEM}\n现在是 {today()}。"},
        {"role": "user", "content": request},
    ]
    body: dict[str, Any] = {"model": model, "messages": messages, "max_tokens": 400, "reasoning_effort": reasoning_effort}
    if REGISTRY:
        body["tools"] = [s.as_openai_tool() for s in REGISTRY.values()]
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
        results = [await call(tc["function"]["name"], tc["function"].get("arguments") or "{}") for tc in calls]
        return {"data": results, "tools": [tc["function"]["name"] for tc in calls], "usage": usage}
    finally:
        if own:
            await client.aclose()
