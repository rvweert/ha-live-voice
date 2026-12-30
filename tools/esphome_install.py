"""Compile and OTA-install a device through the ESPHome Device Builder add-on.

Goes in through Home Assistant ingress with the token in HA_TOKEN, so it
works from anywhere that can reach Home Assistant. Talks the Device
Builder's own WebSocket protocol (ESPHome 2026.9).

    HA_TOKEN=... python tools/esphome_install.py http://homeassistant:8123 device.yaml
"""

import asyncio
import json
import os
import sys

import aiohttp

base, config = sys.argv[1].rstrip("/"), sys.argv[2]
token = os.environ["HA_TOKEN"]
ADDON = "5c53de3b_esphome"


async def main() -> int:
    ws_base = base.replace("https://", "wss://").replace("http://", "ws://")
    async with aiohttp.ClientSession() as http:
        # The REST proxy to the supervisor is closed off; the websocket API is not.
        async with http.ws_connect(f"{ws_base}/api/websocket") as api:
            await api.receive_json()
            await api.send_json({"type": "auth", "access_token": token})
            assert (await api.receive_json())["type"] == "auth_ok"
            await api.send_json({"id": 1, "type": "supervisor/api", "endpoint": f"/addons/{ADDON}/info", "method": "get"})
            ingress = (await api.receive_json())["result"]["ingress_url"].rstrip("/")
            await api.send_json({"id": 2, "type": "supervisor/api", "endpoint": "/ingress/session", "method": "post"})
            session = (await api.receive_json())["result"]["session"]

        headers = {"Cookie": f"ingress_session={session}"}
        async with http.ws_connect(f"{ws_base}{ingress}/ws", headers=headers, max_msg_size=0) as ws:
            next_id = 0

            async def command(name: str, args: dict | None = None) -> dict:
                nonlocal next_id
                next_id += 1
                message = {"command": name, "message_id": str(next_id)}
                if args:
                    message["args"] = args
                await ws.send_str(json.dumps(message))
                while True:
                    reply = await ws.receive_json()
                    if reply.get("message_id") == str(next_id):
                        return reply
                    print("  (unsolicited)", json.dumps(reply)[:200])

            started = await command("firmware/install", {"configuration": config, "port": "OTA"})
            print("install:", json.dumps(started)[:300])
            if started.get("error") or started.get("success") is False:
                return 1
            job_id = (started.get("result") or started.get("data") or {}).get("job_id")
            if not job_id:
                print("no job id in reply; raw follow-up messages:")
            next_id += 1
            await ws.send_str(json.dumps({"command": "firmware/follow_job", "message_id": str(next_id), "args": {"job_id": job_id}}))
            async for msg in ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    break
                event = json.loads(msg.data)
                payload = event.get("data") if isinstance(event.get("data"), dict) else event
                line = payload.get("line") or payload.get("output") or payload.get("message")
                if line:
                    sys.stdout.write(line if line.endswith("\n") else line + "\n")
                    sys.stdout.flush()
                else:
                    print(json.dumps(event)[:300])
                status = payload.get("status") or payload.get("state")
                if status in ("completed", "failed", "success", "error") or "exit_code" in payload:
                    print(f"--- job {status} exit={payload.get('exit_code')}")
                    return 0 if status in ("completed", "success") and not payload.get("exit_code") else 1
    return 1


sys.exit(asyncio.run(main()))
