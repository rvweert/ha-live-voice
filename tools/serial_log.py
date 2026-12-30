"""Capture the Voice PE log over USB, surviving reboots and OTA updates.

    python tools/serial_log.py /dev/cu.usbmodem1101 3600 out.log

Opening the USB serial port resets an ESP32-S3. A reset within a minute of an
OTA update makes the bootloader roll back to the previous firmware, so after
the device disappears (reboot, OTA) this waits before opening the port again.
"""

import os
import re
import sys
import time

import serial

port, seconds, out = sys.argv[1], float(sys.argv[2]), sys.argv[3]
SETTLE = 80  # seconds: longer than ESPHome's 60 s "boot is good" window
ansi = re.compile(rb"\x1b\[[0-9;]*m")
deadline = time.monotonic() + seconds


def stamp() -> bytes:
    return time.strftime("%H:%M:%S ").encode()


with open(out, "wb") as log:

    def note(text: str) -> None:
        log.write(stamp() + f"--- {text}\n".encode())
        log.flush()

    first = True
    while time.monotonic() < deadline:
        if not os.path.exists(port):
            time.sleep(0.5)
            continue
        if not first:
            note(f"device is back; waiting {SETTLE} s before opening the port")
            time.sleep(SETTLE)
        first = False
        try:
            link = serial.Serial()
            link.port = port
            link.baudrate = 115200
            link.timeout = 0.5
            link.dtr = False
            link.rts = False
            link.open()
            note("port opened (this resets the device)")
            while time.monotonic() < deadline:
                data = link.readline()
                if data:
                    log.write(stamp() + ansi.sub(b"", data))
                    log.flush()
            link.close()
        except (serial.SerialException, OSError) as err:
            note(f"port lost: {err}")
            time.sleep(1)
