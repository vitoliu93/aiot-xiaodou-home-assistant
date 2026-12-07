"""Route a request with Ark System One (beta): simple (answer now) or complex (background task).
Spec: https://docs.volcengine.com/docs/82379/2705552"""

import httpx

URL = "https://ark.cn-beijing.volces.com/api/v1/systemone"
MODEL = "doubao-seed-2-1-lite-260915"
QUESTION = {
    "type": "choice",
    "instructions": "判断语音助手收到的这条用户请求，能否在几秒内直接回答。",
    "criteria": {
        "simple": "几秒内能答完：闲聊、天气、算术、常识、单个事实查询",
        "complex": "需要多步操作、浏览多个网页、写文档或文件、长时间执行",
    },
}


async def classify(request: str, api_key: str, threshold: float = 0.7,
                   client: httpx.AsyncClient | None = None) -> tuple[str, float]:
    """Returns (route, confidence). Low confidence goes to complex."""
    own = client is None
    client = client or httpx.AsyncClient(timeout=10)
    try:
        r = await client.post(URL, json={"model": MODEL, "state": request, "questions": {"route": QUESTION}},
                              headers={"Authorization": f"Bearer {api_key}", "ark-beta-systemone-api": "true"})
        r.raise_for_status()
        ans = r.json()["answers"]["route"]
        p_simple = ans["probabilities"].get("simple", 0.0)
        return ("simple", p_simple) if p_simple >= threshold else ("complex", 1 - p_simple)
    finally:
        if own:
            await client.aclose()
