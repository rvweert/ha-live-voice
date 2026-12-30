"""Bridge tests against a fake OpenAI Live server."""

from __future__ import annotations

import array
import asyncio
import base64
import json
from pathlib import Path
import sys
import time
from typing import Any

from aiohttp import ClientSession, WSMsgType, web
from aiohttp.test_utils import TestServer
import pytest


from custom_components.live_voice import bridge as bridge_module
from custom_components.live_voice.bridge import Bridge, BridgeConfig
from custom_components.live_voice.gemini_live import build_setup, gemini_schema
from custom_components.live_voice.live import SessionSpec
from custom_components.live_voice.openai_live import amplify, build_session

REPLY_AUDIO = b"\x01\x02" * 160


class FakeLive:
    """Scripted Live server: one delegation with one function call."""

    def __init__(
        self,
        *,
        reject: bool = False,
        script: bool = True,
        call: tuple[str, str] = ("set_lamp", '{"on": true}'),
    ) -> None:
        self.call = call
        self.reject = reject
        self.script = script
        self.received: list[dict[str, Any]] = []
        self.audio_bytes = 0
        self.auth: str | None = None

    async def handler(self, request: web.Request) -> web.WebSocketResponse:
        self.auth = request.headers.get("Authorization")
        ws = web.WebSocketResponse()
        await ws.prepare(request)

        async def send(event: dict[str, Any]) -> None:
            await ws.send_str(json.dumps(event))

        async def backend(event: dict[str, Any]) -> None:
            await send({"type": "response.event", "delegation_id": "del_1", "event": event})

        scripted = False
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            event = json.loads(msg.data)
            kind = event["type"]
            if kind == "session.input_audio.append":
                self.audio_bytes += len(base64.b64decode(event["audio"]))
                if self.script and not scripted:
                    scripted = True
                    await send({"type": "session.input_transcript.delta", "delta": "doe de lamp aan"})
                    await send({"type": "session.delegation.created", "delegation": {"id": "del_1", "target": "responses"}})
                    await backend({"type": "response.created", "response": {"id": "resp_1"}})
                    await backend(
                        {
                            "type": "response.output_item.done",
                            "item": {
                                "type": "function_call",
                                "call_id": "call_1",
                                "name": self.call[0],
                                "arguments": self.call[1],
                            },
                        }
                    )
                    await backend({"type": "response.completed", "response": {"id": "resp_1", "output": []}})
                continue
            self.received.append(event)
            if kind == "session.start":
                if self.reject:
                    await send({"type": "error", "error": {"message": "Incorrect API key provided"}})
                    break
                await send({"type": "session.started", "session": {"id": "live_test"}})
            elif kind == "response.create":
                await send({"type": "session.output_transcript.delta", "delta": "De lamp is aan."})
                await send({"type": "session.output_audio.delta", "delta": base64.b64encode(REPLY_AUDIO).decode()})
            elif kind == "session.close":
                await send({"type": "session.closed", "reason": "client_closed", "usage": {"seconds": 3}})
                break
        await ws.close()
        return ws


class Device:
    def __init__(self) -> None:
        self.audio = bytearray()
        self.messages: list[dict[str, Any]] = []
        self.got = asyncio.Event()

    async def send_audio(self, pcm: bytes) -> None:
        self.audio.extend(pcm)
        self.got.set()

    async def send_json(self, message: dict[str, Any]) -> None:
        self.messages.append(message)

    def types(self) -> list[str]:
        return [message["type"] for message in self.messages]


class Tools:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def async_setup(self):
        return [{"type": "function", "name": "set_lamp", "parameters": {"type": "object"}}], "Lamp."

    async def async_call(self, name: str, args: dict[str, Any]) -> Any:
        self.calls.append((name, args))
        return {"success": True}


async def _run(fake: FakeLive, incoming, *, idle_timeout: float = 5.0, tools: Tools | None = None):
    app = web.Application()
    app.router.add_get("/live", fake.handler)
    async with TestServer(app) as server, ClientSession() as http:
        config = BridgeConfig(
            api_key="sk-test",
            url=str(server.make_url("/live")).replace("http", "ws", 1),
            idle_timeout=idle_timeout,
        )
        device = Device()
        reason = await asyncio.wait_for(
            Bridge(http, config, device, tools).run(incoming(device)), 10
        )
        return reason, device


async def test_tool_call_round_trip() -> None:
    fake, tools = FakeLive(), Tools()

    async def incoming(device: Device):
        yield b"\x00" * 641  # odd length: last byte must be carried, not sent
        await asyncio.wait_for(device.got.wait(), 5)
        yield {"type": "stop"}

    reason, device = await _run(fake, incoming, tools=tools)

    assert reason == "client"
    assert fake.auth == "Bearer sk-test"
    assert fake.audio_bytes == 640
    assert tools.calls == [("set_lamp", {"on": True})]
    sent = [event["type"] for event in fake.received]
    assert sent == ["session.start", "response.item.create", "response.create", "session.close"]
    result = fake.received[1]["item"]
    assert result == {"type": "function_call_output", "call_id": "call_1", "output": '{"success": true}'}
    assert bytes(device.audio) == amplify(REPLY_AUDIO)  # gpt-live-1 is brought up to Gemini's level
    assert device.messages[0]["output_sample_rate"] == 16000
    assert device.types() == ["ready", "transcript", "transcript", "end"]
    assert device.messages[1] == {"type": "transcript", "role": "user", "text": "doe de lamp aan"}
    assert device.messages[-1] == {"type": "end", "reason": "client", "usage": {"seconds": 3}}


async def test_idle_timeout_closes_session() -> None:
    fake = FakeLive(script=False)

    async def incoming(device: Device):
        while True:
            yield b"\x00" * 640
            await asyncio.sleep(0.02)

    reason, device = await _run(fake, incoming, idle_timeout=0.6)

    assert reason == "idle"
    assert fake.received[-1]["type"] == "session.close"
    assert device.messages[-1]["reason"] == "idle"
    assert device.messages[-1]["usage"] == {"seconds": 3}


async def test_background_sound_does_not_hold_the_session_open(monkeypatch) -> None:
    """A television keeps making sound; without a conversation it must end."""
    monkeypatch.setattr(bridge_module, "_MAX_SOUND_ONLY", 1.0)
    fake = FakeLive(script=False)
    television = array.array("h", [2000] * 320).tobytes()

    async def incoming(device: Device):
        while True:
            yield television
            await asyncio.sleep(0.02)

    started = time.monotonic()
    async with asyncio.timeout(5):
        reason, _ = await _run(fake, incoming, idle_timeout=0.5)

    assert reason == "idle"
    assert time.monotonic() - started >= 1.4  # sound did extend it, once


async def test_rejected_start_reports_error() -> None:
    fake = FakeLive(reject=True)

    async def incoming(device: Device):
        if False:
            yield b""

    reason, device = await _run(fake, incoming)

    assert reason == "error"
    # The device is told to stream before the provider is connected, so the
    # rejection follows a `ready`.
    assert device.types() == ["ready", "error", "end"]
    assert "Incorrect API key" in device.messages[1]["message"]


def test_session_config_shape() -> None:
    spec = SessionSpec(
        api_key="k",
        model="gpt-live-1",
        voice="marin",
        language="Dutch",
        tools=[{"type": "function", "name": "x"}],
        tool_prompt="PROMPT",
    )
    session = build_session(spec)
    assert session["model"] == "gpt-live-1"
    assert session["audio"]["format"] == {"type": "audio/pcm", "rate": 16000}
    assert "Speak Dutch" in session["instructions"]
    responses = session["delegation"]["responses"]
    assert session["delegation"]["type"] == "responses"
    assert responses["model"] == "gpt-6-luna"
    assert responses["tools"] == [{"type": "function", "name": "x"}]
    assert responses["instructions"].endswith("PROMPT")


class FakeGemini:
    """Scripted Gemini Live server: one blocking tool call, then a burst of audio."""

    def __init__(
        self,
        *,
        reply_seconds: float = 0.2,
        interrupt: bool = False,
        call: tuple[str, str] = ("set_lamp", '{"on": true}'),
    ) -> None:
        self.reply = b"\x03\x04" * int(24000 * reply_seconds)
        self.interrupt = interrupt
        self.call = call
        self.received: list[dict[str, Any]] = []
        self.audio_bytes = 0
        self.key: str | None = None

    async def handler(self, request: web.Request) -> web.WebSocketResponse:
        self.key = request.query.get("key")
        ws = web.WebSocketResponse()
        await ws.prepare(request)

        async def send(message: dict[str, Any]) -> None:
            # The real API sends JSON in binary frames.
            await ws.send_bytes(json.dumps(message).encode())

        scripted = False
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            message = json.loads(msg.data)
            if "realtimeInput" in message:
                audio = message["realtimeInput"]["audio"]
                assert audio["mimeType"] == "audio/pcm;rate=16000"
                self.audio_bytes += len(base64.b64decode(audio["data"]))
                if not scripted:
                    scripted = True
                    await send({"serverContent": {"inputTranscription": {"text": "doe de lamp aan"}}})
                    await send({"toolCall": {"functionCalls": [{"id": "fc_1", "name": self.call[0], "args": json.loads(self.call[1])}]}})
                continue
            self.received.append(message)
            if "setup" in message:
                await send({"setupComplete": {}})
            elif "toolResponse" in message:
                await send(
                    {
                        "serverContent": {
                            "modelTurn": {"parts": [{"inlineData": {"mimeType": "audio/pcm;rate=24000", "data": base64.b64encode(self.reply).decode()}}]},
                            "outputTranscription": {"text": "De lamp is aan."},
                        }
                    }
                )
                if self.interrupt:
                    await asyncio.sleep(0.3)
                    await send({"serverContent": {"interrupted": True}})
                await send({"serverContent": {"turnComplete": True}, "usageMetadata": {"totalTokenCount": 42}})
        return ws


async def _run_gemini(fake: FakeGemini, incoming, *, idle_timeout: float = 5.0, tools: Tools | None = None):
    app = web.Application()
    app.router.add_get("/gemini", fake.handler)
    async with TestServer(app) as server, ClientSession() as http:
        config = BridgeConfig(
            api_key="g-test",
            provider="gemini",
            url=str(server.make_url("/gemini")).replace("http", "ws", 1),
            idle_timeout=idle_timeout,
        )
        device = Device()
        reason = await asyncio.wait_for(
            Bridge(http, config, device, tools).run(incoming(device)), 15
        )
        return reason, device


async def test_gemini_tool_call_round_trip() -> None:
    fake, tools = FakeGemini(), Tools()

    async def incoming(device: Device):
        yield b"\x00" * 640
        await asyncio.wait_for(device.got.wait(), 5)
        await asyncio.sleep(0.4)
        yield {"type": "stop"}

    reason, device = await _run_gemini(fake, incoming, tools=tools)

    assert reason == "client"
    assert fake.key == "g-test"
    assert fake.audio_bytes == 640
    assert tools.calls == [("set_lamp", {"on": True})]
    setup = fake.received[0]["setup"]
    assert setup["model"] == "models/gemini-live-1"
    assert setup["generationConfig"]["responseModalities"] == ["AUDIO"]
    assert setup["tools"][0]["functionDeclarations"][0]["behavior"] == "BLOCKING"
    assert fake.received[1] == {
        "toolResponse": {
            "functionResponses": [
                {"id": "fc_1", "name": "set_lamp", "response": {"result": {"success": True}}}
            ]
        }
    }
    assert bytes(device.audio) == fake.reply
    assert device.messages[0]["type"] == "ready"
    assert device.messages[0]["output_sample_rate"] == 24000
    assert device.types() == ["ready", "transcript", "transcript", "end"]
    assert device.messages[-1]["usage"] == {"tokens": 42}


async def test_gemini_burst_is_paced_and_keeps_session_alive() -> None:
    """A 2 s answer arrives at once; the device gets it near real time and the
    session must not idle out while it is still being played."""
    fake = FakeGemini(reply_seconds=2.0)
    arrival: list[float] = []

    async def incoming(device: Device):
        original = device.send_audio

        async def timed(pcm: bytes) -> None:
            arrival.append(asyncio.get_running_loop().time())
            await original(pcm)

        device.send_audio = timed  # type: ignore[method-assign]
        while True:
            yield b"\x00" * 640
            await asyncio.sleep(0.02)

    reason, device = await _run_gemini(fake, incoming, idle_timeout=0.5, tools=Tools())

    assert reason == "idle"
    assert bytes(device.audio) == fake.reply
    # 2 s of audio with a 1 s lead takes about 1 s to hand over.
    assert 0.6 < arrival[-1] - arrival[0] < 1.6


async def test_gemini_interruption_flushes_pending_audio() -> None:
    fake = FakeGemini(reply_seconds=3.0, interrupt=True)

    async def incoming(device: Device):
        yield b"\x00" * 640
        while "flush" not in device.types():
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.3)
        yield {"type": "stop"}

    reason, device = await _run_gemini(fake, incoming, tools=Tools())

    assert reason == "client"
    assert "flush" in device.types()
    # Interrupted 0.3 s in with a 1 s lead: under 2 s of the 3 s answer reached the device.
    assert len(device.audio) < 24000 * 2 * 2.0


def test_gemini_schema_reduction() -> None:
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "name": {"type": ["string", "null"], "title": "Name"},
            "level": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]},
            "areas": {"type": "array"},
        },
        "required": ["name"],
    }
    assert gemini_schema(schema) == {
        "type": "object",
        "required": ["name"],
        "properties": {
            "name": {"type": "string", "nullable": True},
            "level": {"type": "integer", "minimum": 0},
            "areas": {"type": "array", "items": {"type": "string"}},
        },
    }


def test_gemini_setup_shape() -> None:
    spec = SessionSpec(api_key="k", model="gemini-live-1", voice="Kore", language="Dutch", tool_prompt="PROMPT")
    setup = build_setup(spec)["setup"]
    assert "Always speak Dutch" in setup["systemInstruction"]["parts"][0]["text"]
    assert setup["systemInstruction"]["parts"][0]["text"].endswith("PROMPT")
    assert setup["generationConfig"]["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"] == "Kore"
    assert "tools" not in setup


async def test_device_interrupt_message_does_not_cut_the_reply() -> None:
    """Loud input on the device is passed on; only the model decides on a cut."""
    fake = FakeGemini(reply_seconds=1.0)

    async def incoming(device: Device):
        yield b"\x00" * 640
        await asyncio.wait_for(device.got.wait(), 5)
        yield {"type": "interrupt"}
        await asyncio.sleep(1.5)
        yield {"type": "stop"}

    reason, device = await _run_gemini(fake, incoming, tools=Tools())

    assert reason == "client"
    assert bytes(device.audio) == fake.reply


async def test_end_conversation_tool_closes_after_goodbye() -> None:
    """The model calls end_conversation; the bridge lets it say goodbye, then ends."""
    fake = FakeGemini(call=("end_conversation", "{}"), reply_seconds=0.3)
    tools = Tools()

    async def incoming(device: Device):
        while True:
            yield b"\x00" * 640
            await asyncio.sleep(0.02)

    reason, device = await _run_gemini(fake, incoming, idle_timeout=30, tools=tools)

    assert reason == "ended"
    assert tools.calls == []  # handled by the bridge, not Home Assistant
    assert fake.received[1]["toolResponse"]["functionResponses"][0]["name"] == "end_conversation"
    assert bytes(device.audio) == fake.reply  # the goodbye was played in full
    assert device.messages[-1]["reason"] == "ended"
    declared = {d["name"] for d in fake.received[0]["setup"]["tools"][0]["functionDeclarations"]}
    assert "end_conversation" in declared


def test_web_search_toggle_shapes() -> None:
    spec = SessionSpec(api_key="k", model="gpt-live-1", voice="marin", language="Dutch", web_search=True)
    responses = build_session(spec)["delegation"]["responses"]
    assert {"type": "web_search"} in responses["tools"]
    assert "Web search" in build_session(spec)["instructions"]
    assert "web_search" not in json.dumps(build_session(SessionSpec(api_key="k", model="m", voice="v", language="Dutch")))

    gspec = SessionSpec(api_key="k", model="gemini-live-1", voice="Kore", language="Dutch", web_search=True,
                        tools=[{"type": "function", "name": "x", "parameters": {"type": "object", "properties": {"a": {"type": "string"}}}}])
    setup = build_setup(gspec)["setup"]
    assert setup["tools"][0] == {"googleSearch": {}}
    assert "functionDeclarations" in setup["tools"][1]
    assert "Google Search" in setup["systemInstruction"]["parts"][0]["text"]
    assert "tools" not in build_setup(SessionSpec(api_key="k", model="g", voice="v", language="Dutch"))["setup"]


async def test_user_speech_keeps_session_alive_before_transcript() -> None:
    """Loud microphone audio counts as activity even when no transcript arrives."""
    fake = FakeGemini()

    async def incoming(device: Device):
        loud = (b"\x10\x27" * 320)  # ~10000: clearly speech
        for _ in range(40):  # 2 s of "speech" while the idle timeout is 0.8 s
            yield loud
            await asyncio.sleep(0.05)
        yield {"type": "stop"}

    reason, device = await _run_gemini(fake, incoming, idle_timeout=0.8, tools=Tools())
    assert reason == "client"
