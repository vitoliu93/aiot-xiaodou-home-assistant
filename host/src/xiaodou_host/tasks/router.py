"""Route a request with Ark System One (beta): simple (answer now) or complex (background task).
Spec: https://docs.volcengine.com/docs/82379/2705552"""

import httpx

URL = "https://ark.cn-beijing.volces.com/api/v1/systemone"
MODEL = "doubao-seed-2-1-lite-260915"
QUESTION = {
    "type": "choice",
    "instructions": "判断语音助手收到的这条用户请求，能否在几秒内直接回答。",
    "criteria": {
        "simple": "能直接口头回答：闲聊、讲故事、出主意、翻译、天气、算术、常识、单个事实查询；"
                  "让助手记住、忘掉或更正关于用户和家人的事（如「记住我不吃香菜」「不对，猫是三岁」），问助手记得用户什么；"
                  "纠正后台任务该去哪个目录做（如「这个应该去电脑维护那个目录做」「以后这类事去公司那个目录」），这也是记住一条偏好；"
                  "纠正某个名字或词的写法（如「不是张山，是张珊」「珊是珊瑚的珊」）",
        "complex": "需要在电脑或网上实际执行：多步操作、浏览多个网页、读写文档或文件、发消息、长时间执行；"
                   "设提醒、闹钟、日程、待办（如「记得提醒我周五交电费」「记住明天九点提醒我买牛奶」）",
    },
}


async def classify(request: str, api_key: str, threshold: float = 0.7,
                   client: httpx.AsyncClient | None = None) -> tuple[str, float, dict]:
    """Returns (route, confidence, usage). Low confidence goes to complex."""
    own = client is None
    client = client or httpx.AsyncClient(timeout=10)
    try:
        r = await client.post(URL, json={"model": MODEL, "state": request, "questions": {"route": QUESTION}},
                              headers={"Authorization": f"Bearer {api_key}", "ark-beta-systemone-api": "true"})
        r.raise_for_status()
        body = r.json()
        p_simple = body["answers"]["route"]["probabilities"].get("simple", 0.0)
        usage = body.get("usage") or {}
        route = ("simple", p_simple) if p_simple >= threshold else ("complex", 1 - p_simple)
        return (*route, usage)
    finally:
        if own:
            await client.aclose()
