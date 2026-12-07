"""Check cloud credentials with the cheapest calls. Prints pass/fail only, never secrets.

  uv run python tools/verify_cloud.py [--config ../config/xiaodou.yaml]
"""

import argparse
import asyncio
import json
from pathlib import Path

import httpx
import websockets

from xiaodou_host.config import load_config

ARK_URL = "https://ark.cn-beijing.volces.com/api/v3/chat/completions"
DUPLEX_URL = "wss://openspeech.bytedance.com/api/v3/duplex/realtime/dialogue"
VOICE = "zh_female_vv_uranus_bigtts"


async def check_ark(cred, settings) -> str:
    body = {
        "model": settings["ark"]["model"],
        "messages": [{"role": "user", "content": "只回复一个字：好"}],
        "max_tokens": 16,
        "reasoning_effort": settings["ark"].get("reasoning_effort", "none"),
    }
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(ARK_URL, json=body, headers={"Authorization": f"Bearer {cred['ark']['api_key']}"})
    if r.status_code != 200:
        return f"FAIL http {r.status_code}: {r.text[:300]}"
    j = r.json()
    return f"OK model={j.get('model')} reply={j['choices'][0]['message'].get('content')!r} usage={j.get('usage', {}).get('total_tokens')}"


async def check_duplex(cred) -> str:
    headers = {"X-Api-Key": cred["speech"]["api_key"]}
    create = {
        "type": "session.create",
        "session": {
            "model": "1.2.6.1",
            "audio": {
                "input": {"format": {"type": "pcm", "rate": 16000}},
                "output": {"format": {"type": "pcm_s16le", "rate": 24000}, "voice": VOICE},
            },
        },
    }
    try:
        async with websockets.connect(DUPLEX_URL, additional_headers=headers, open_timeout=10) as ws:
            await ws.send(json.dumps(create))
            msg = json.loads(await asyncio.wait_for(ws.recv(), 10))
            result = f"{msg.get('type')}" + (f" {json.dumps(msg, ensure_ascii=False)[:300]}" if msg.get("type") != "session.created" else "")
            await ws.send(json.dumps({"type": "session.close"}))
            try:
                closed = json.loads(await asyncio.wait_for(ws.recv(), 5)).get("type")
            except Exception as e:
                closed = type(e).__name__
            ok = msg.get("type") == "session.created"
            return f"{'OK' if ok else 'FAIL'} {result}; close -> {closed}"
    except websockets.InvalidStatus as e:
        return f"FAIL handshake http {e.response.status_code}: {e.response.body[:300]!r}"



async def main(path: Path) -> None:
    config = load_config(path)
    cred = config.credentials
    print("ark     :", await check_ark(cred, config.settings))
    print("duplex  :", await check_duplex(cred))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--config", type=Path, default=Path("../config/xiaodou.yaml"))
    asyncio.run(main(p.parse_args().config))
