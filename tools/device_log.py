"""Stream the Voice PE log over Wi-Fi through its native API, no USB, no reset.

    ESPHOME_API_KEY=... python tools/device_log.py <host> <seconds> <out.log>

Only one extra API client fits next to Home Assistant and the dashboard
(the device allows five); close other log viewers first.
"""

import asyncio
import os
import re
import sys
import time

from aioesphomeapi import APIClient, LogLevel

host, seconds, out = sys.argv[1], float(sys.argv[2]), sys.argv[3]
ansi = re.compile(rb"\x1b\[[0-9;]*m")


async def main() -> None:
    client = APIClient(host, 6053, None, noise_psk=os.environ["ESPHOME_API_KEY"], client_info="ha-live-voice log")
    with open(out, "wb") as log:
        def on_log(message) -> None:
            line = ansi.sub(b"", bytes(message.message)).rstrip(b"\n") + b"\n"
            log.write(time.strftime("%H:%M:%S ").encode() + line)
            log.flush()

        await client.connect(login=True)
        info = await client.device_info()
        log.write(f"--- connected to {info.name} ({info.esphome_version}) compiled {info.compilation_time}\n".encode())
        client.subscribe_logs(on_log, log_level=LogLevel.LOG_LEVEL_DEBUG, dump_config=False)
        await asyncio.sleep(seconds)
        await client.disconnect()


asyncio.run(main())
