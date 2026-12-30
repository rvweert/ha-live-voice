"""Run the bridge without Home Assistant, with one demo tool.

    OPENAI_API_KEY=... GEMINI_API_KEY=... python tools/standalone.py [--port 8765]

Then point tools/test_client.py at ws://localhost:8765/ws, or at
ws://localhost:8765/ws?provider=gemini.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import sys
from typing import Any

from aiohttp import ClientSession, WSMsgType, web

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from custom_components.live_voice.bridge import Bridge, BridgeConfig  # noqa: E402


class DemoTools:
    """A clock and a fake lamp, enough to exercise the function-call loop."""

    def __init__(self) -> None:
        self.lamp = False

    async def async_setup(self) -> tuple[list[dict[str, Any]], str]:
        tools = [
            {
                "type": "function",
                "name": "get_date_time",
                "description": "Get the current local date and time.",
                "parameters": {"type": "object", "properties": {}},
            },
            {
                "type": "function",
                "name": "set_lamp",
                "description": "Turn the living room lamp on or off.",
                "parameters": {
                    "type": "object",
                    "properties": {"on": {"type": "boolean"}},
                    "required": ["on"],
                },
            },
        ]
        return tools, "You can read the clock and control the living room lamp."

    async def async_call(self, name: str, args: dict[str, Any]) -> Any:
        if name == "get_date_time":
            return {"now": datetime.now().strftime("%A %Y-%m-%d %H:%M")}
        if name == "set_lamp":
            self.lamp = bool(args.get("on"))
            return {"success": True, "lamp_on": self.lamp}
        raise ValueError(f"Unknown tool {name}")


class WsDevice:
    def __init__(self, ws: web.WebSocketResponse) -> None:
        self._ws = ws

    async def send_audio(self, pcm: bytes) -> None:
        await self._ws.send_bytes(pcm)

    async def send_json(self, message: dict[str, Any]) -> None:
        await self._ws.send_str(json.dumps(message))


async def incoming(ws: web.WebSocketResponse):
    async for msg in ws:
        if msg.type == WSMsgType.BINARY:
            yield msg.data
        elif msg.type == WSMsgType.TEXT:
            yield json.loads(msg.data)


async def handle(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse(heartbeat=20, max_msg_size=0)
    await ws.prepare(request)
    provider = request.query.get("provider") or os.environ.get("PROVIDER", "openai")
    key_name = "GEMINI_API_KEY" if provider == "gemini" else "OPENAI_API_KEY"
    config = BridgeConfig(
        api_key=os.environ[key_name],
        provider=provider,
        voice=request.query.get("voice") or os.environ.get("VOICE") or None,
        url=os.environ.get("LIVE_URL"),
        idle_timeout=float(os.environ.get("IDLE_TIMEOUT", "15")),
        web_search=request.query.get("web_search", os.environ.get("WEB_SEARCH", "0")) in ("1", "true"),
    )
    async with ClientSession() as http:
        await Bridge(http, config, WsDevice(ws), DemoTools()).run(incoming(ws))
    await ws.close()
    return ws


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("aiohttp").setLevel(logging.WARNING)
    app = web.Application()
    app.router.add_get("/ws", handle)
    web.run_app(app, port=args.port)


if __name__ == "__main__":
    main()
