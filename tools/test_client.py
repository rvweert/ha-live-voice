"""Play WAV utterances into a Live Voice endpoint and measure the reply.

Streams 16 kHz mono PCM16 at real-time pace like a microphone, keeps sending
silence between and after utterances, records everything that comes back and
prints when the first audible reply arrived after each utterance.

    python tools/test_client.py --url ws://localhost:8765/ws question.wav
    HA_TOKEN=... python tools/test_client.py \
        --url wss://hass.example/api/live_voice/ws?device_id=... question.wav

Make a test utterance on macOS:
    say -v Xander -o q.aiff "Hoe laat is het?"
    afconvert -f WAVE -d LEI16@16000 -c 1 q.aiff q.wav
"""

from __future__ import annotations

import argparse
import array
import asyncio
import json
import os
import time
import wave

import aiohttp

RATE = 16000
CHUNK = 640  # 20 ms
AUDIBLE_RMS = 300


def read_wav(path: str) -> bytes:
    with wave.open(path, "rb") as wav:
        if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (RATE, 1, 2):
            raise SystemExit(f"{path}: need 16 kHz mono 16-bit PCM")
        return wav.readframes(wav.getnframes())


def rms(pcm: bytes) -> float:
    samples = array.array("h", pcm[: len(pcm) - len(pcm) % 2])
    if not samples:
        return 0.0
    return (sum(s * s for s in samples) / len(samples)) ** 0.5


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("wav", nargs="+", help="utterances, played in order")
    parser.add_argument("--url", required=True)
    parser.add_argument("--token", default=os.environ.get("HA_TOKEN"))
    parser.add_argument("--gap", type=float, default=8.0, help="silence after each utterance (s)")
    parser.add_argument("--out", default="reply.wav")
    args = parser.parse_args()

    utterances = [read_wav(path) for path in args.wav]
    headers = {"Authorization": f"Bearer {args.token}"} if args.token else {}
    start = time.monotonic()
    received = bytearray()
    state = {"speech_end": None, "reported": True, "ready": asyncio.Event(), "done": False, "rate": RATE}
    latencies: list[float] = []

    def log(text: str) -> None:
        print(f"[{time.monotonic() - start:6.2f}s] {text}", flush=True)

    async with aiohttp.ClientSession() as http:
        async with http.ws_connect(args.url, headers=headers, max_msg_size=0) as ws:

            async def receive() -> None:
                transcript = {"user": "", "assistant": ""}
                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.BINARY:
                        received.extend(msg.data)
                        if not state["reported"] and rms(msg.data) > AUDIBLE_RMS:
                            latency = time.monotonic() - state["speech_end"]
                            latencies.append(latency)
                            state["reported"] = True
                            log(f"first audible reply {latency * 1000:.0f} ms after end of speech")
                    elif msg.type == aiohttp.WSMsgType.TEXT:
                        event = json.loads(msg.data)
                        if event["type"] == "ready":
                            log(f"ready: {event}")
                            state["rate"] = event.get("output_sample_rate", RATE)
                            state["ready"].set()
                        elif event["type"] == "flush":
                            log("flush (interrupted)")
                        elif event["type"] == "transcript":
                            transcript[event["role"]] += event["text"]
                            log(f"{event['role']}: {event['text']}")
                        else:
                            log(f"{event}")
                            if event["type"] == "end":
                                break
                state["done"] = True
                state["ready"].set()
                print("\nuser said:     ", transcript["user"].strip())
                print("assistant said:", transcript["assistant"].strip())

            async def send() -> None:
                await state["ready"].wait()
                silence = bytes(CHUNK)
                next_at = time.monotonic()

                async def paced(chunk: bytes) -> None:
                    nonlocal next_at
                    await ws.send_bytes(chunk)
                    next_at += CHUNK / 2 / RATE
                    await asyncio.sleep(max(0.0, next_at - time.monotonic()))

                for index, pcm in enumerate(utterances):
                    log(f"speaking {args.wav[index]}")
                    for pos in range(0, len(pcm), CHUNK):
                        if state["done"]:
                            return
                        await paced(pcm[pos : pos + CHUNK].ljust(CHUNK, b"\0"))
                    state["speech_end"] = time.monotonic()
                    state["reported"] = False
                    log("end of speech")
                    last = index == len(utterances) - 1
                    until = time.monotonic() + args.gap
                    while not state["done"] and (last or time.monotonic() < until):
                        await paced(silence)

            receiver = asyncio.create_task(receive())
            sender = asyncio.create_task(send())
            await receiver
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)

    with wave.open(args.out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(state["rate"])
        wav.writeframes(bytes(received))
    print(f"reply audio: {args.out} ({len(received) / 2 / state['rate']:.1f} s)")
    if latencies:
        print("latency per utterance (ms):", ", ".join(f"{l * 1000:.0f}" for l in latencies))
    else:
        print("no audible reply received")


if __name__ == "__main__":
    asyncio.run(main())
