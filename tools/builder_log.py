"""Stream a device's log through the ESPHome Device Builder add-on (no device key needed).

    HA_TOKEN=... python tools/builder_log.py http://homeassistant:8123 device.yaml <seconds> <out.log>
"""

import asyncio
import json
import os
import re
import sys
import time

import aiohttp

base, config, seconds, out = sys.argv[1].rstrip("/"), sys.argv[2], float(sys.argv[3]), sys.argv[4]
token = os.environ["HA_TOKEN"]
ADDON = "5c53de3b_esphome"
ansi = re.compile(r"\x1b\[[0-9;]*m|\\033\[[0-9;]*m")


async def main() -> None:
    ws_base = base.replace("https://", "wss://").replace("http://", "ws://")
    async with aiohttp.ClientSession() as http:
        async with http.ws_connect(f"{ws_base}/api/websocket") as api:
            await api.receive_json()
            await api.send_json({"type": "auth", "access_token": token})
            assert (await api.receive_json())["type"] == "auth_ok"
            await api.send_json({"id": 1, "type": "supervisor/api", "endpoint": f"/addons/{ADDON}/info", "method": "get"})
            ingress = (await api.receive_json())["result"]["ingress_url"].rstrip("/")
            await api.send_json({"id": 2, "type": "supervisor/api", "endpoint": "/ingress/session", "method": "post"})
            session = (await api.receive_json())["result"]["session"]
        headers = {"Cookie": f"ingress_session={session}"}
        deadline = time.monotonic() + seconds
        with open(out, "w") as log:
            async with http.ws_connect(f"{ws_base}{ingress}/ws", headers=headers, max_msg_size=0) as ws:
                await ws.send_str(json.dumps({"command": "devices/logs", "message_id": "1", "args": {"configuration": config}}))
                log.write(f"--- streaming {config}\n")
                log.flush()
                while time.monotonic() < deadline:
                    try:
                        msg = await asyncio.wait_for(ws.receive(), timeout=max(0.1, deadline - time.monotonic()))
                    except asyncio.TimeoutError:
                        break
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        break
                    data = json.loads(msg.data).get("data")
                    text = data if isinstance(data, str) else ""
                    if text:
                        log.write(time.strftime("%H:%M:%S ") + ansi.sub("", text).rstrip("\n") + "\n")
                        log.flush()


asyncio.run(main())
