"""The integration inside a real Home Assistant core, against a fake Live server."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestServer
from probatio import from_openapi
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
)

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, llm
from homeassistant.setup import async_setup_component

from custom_components.live_voice.const import (
    DOMAIN,
    EVENT_SESSION_ENDED,
    EVENT_SESSION_STARTED,
    WS_PATH,
)
from custom_components.live_voice.gemini_live import gemini_schema
from custom_components.live_voice.ha_tools import HomeAssistantTools, _to_openapi

from custom_components.live_voice.openai_live import amplify

from .test_bridge import REPLY_AUDIO, FakeLive


@pytest.fixture(autouse=True)
async def core_integration(hass: HomeAssistant) -> None:
    """Always present in a real install; provides the exposed-entities store."""
    assert await async_setup_component(hass, "homeassistant", {})


async def test_session_uses_assist_tools(hass: HomeAssistant, hass_client) -> None:
    fake = FakeLive(call=("llm__GetDateTime", "{}"))
    started = async_capture_events(hass, EVENT_SESSION_STARTED)
    ended = async_capture_events(hass, EVENT_SESSION_ENDED)
    app = web.Application()
    app.router.add_get("/live", fake.handler)
    async with TestServer(app) as server:
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={
                "api_key": "sk-test",
                "url": str(server.make_url("/live")).replace("http", "ws", 1),
            },
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        client = await hass_client()
        ws = await client.ws_connect(WS_PATH)
        messages = []
        audio = bytearray()
        await ws.send_bytes(b"\x00" * 640)
        async with asyncio.timeout(10):
            async for msg in ws:
                if msg.type == WSMsgType.BINARY:
                    audio.extend(msg.data)
                    await ws.send_str(json.dumps({"type": "stop"}))
                elif msg.type == WSMsgType.TEXT:
                    messages.append(json.loads(msg.data))
                    if messages[-1]["type"] == "end":
                        break
        await ws.close()
        await asyncio.sleep(0.1)  # let the server side finish its close

    assert [m["type"] for m in messages] == ["ready", "transcript", "transcript", "end"]
    assert messages[0]["provider"] == "openai"
    assert len(started) == len(ended) == 1
    assert started[0].data == {"device_id": None, "area_id": None}
    assert bytes(audio) == amplify(REPLY_AUDIO)

    start = fake.received[0]
    responses = start["session"]["delegation"]["responses"]
    names = {tool["name"] for tool in responses["tools"]}
    assert "llm__GetDateTime" in names
    assert all(tool["parameters"]["type"] == "object" for tool in responses["tools"])
    assert "Task instructions" in responses["instructions"]

    result = json.loads(fake.received[1]["item"]["output"])
    assert result["success"] is True
    assert "date" in result["result"]


async def test_next_session_knows_the_previous_one(hass: HomeAssistant, hass_client) -> None:
    fake = FakeLive()
    app = web.Application()
    app.router.add_get("/live", fake.handler)
    async with TestServer(app) as server:
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={
                "api_key": "sk-test",
                "url": str(server.make_url("/live")).replace("http", "ws", 1),
            },
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, "satellite")}
        )
        client = await hass_client()
        for _ in range(2):
            ws = await client.ws_connect(f"{WS_PATH}?device_id={device.id}")
            await ws.send_bytes(b"\x00" * 640)
            async with asyncio.timeout(10):
                async for msg in ws:
                    if msg.type == WSMsgType.BINARY:
                        await ws.send_str(json.dumps({"type": "stop"}))
                    elif msg.type == WSMsgType.TEXT and json.loads(msg.data)["type"] == "end":
                        break
            await ws.close()
            await asyncio.sleep(0.1)

    first, second = (
        m["session"]["instructions"] for m in fake.received if m["type"] == "session.start"
    )
    assert "Earlier conversations" not in first
    assert "Earlier conversations" in second
    assert "User: " in second


async def test_missing_api_does_not_block_the_rest(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """An MCP server that is down must not take the Assist tools with it."""
    assert await async_setup_component(hass, "llm", {})  # registers Assist
    tools, _ = await HomeAssistantTools(hass, None, ["assist", "mcp-gone"]).async_setup()
    assert "llm__GetDateTime" in {tool["name"] for tool in tools}
    assert "mcp-gone" in caplog.text


def test_numbers_of_mcp_tools_keep_their_type() -> None:
    """A volume level must reach the model as a number, not as text."""
    schema = {
        "type": "object",
        "properties": {
            "player": {"type": "string"},
            "level": {"type": "integer", "description": "0 to 100"},
            "speed": {"type": "number"},
            "ids": {"type": "array", "items": {"type": "integer"}},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
        },
        "required": ["player"],
    }
    tool = SimpleNamespace(parameters=from_openapi(schema))
    result = gemini_schema(_to_openapi(tool, llm.selector_serializer))["properties"]
    assert result["level"] == {"type": "integer", "description": "0 to 100"}
    assert result["speed"]["type"] == "number"
    assert result["ids"]["items"] == {"type": "integer"}
    assert result["limit"]["type"] in ("integer", "number")
    assert result["player"] == {"type": "string"}


async def test_requires_auth(hass: HomeAssistant, hass_client_no_auth) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={"api_key": "sk-test"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    client = await hass_client_no_auth()
    response = await client.get(WS_PATH)
    assert response.status == 401


async def test_config_flow_creates_entry(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] == "form"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            "api_key": "sk-test",
            "model": "gpt-live-1",
            "backend_model": "gpt-6-luna",
            "voice": "marin",
            "language": "Dutch",
            "idle_timeout": 15,
        },
    )
    assert result["type"] == "create_entry"
    assert result["data"]["api_key"] == "sk-test"


async def test_gemini_provider_via_query(hass: HomeAssistant, hass_client) -> None:
    """`?provider=gemini` picks the Gemini key and sends Assist tools in Gemini form."""
    from .test_bridge import FakeGemini

    fake = FakeGemini()
    app = web.Application()
    app.router.add_get("/gemini", fake.handler)
    async with TestServer(app) as server:
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={
                "api_key": "sk-test",
                "gemini_api_key": "g-test",
                "url": str(server.make_url("/gemini")).replace("http", "ws", 1),
            },
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        client = await hass_client()
        ws = await client.ws_connect(f"{WS_PATH}?provider=gemini")
        ready = json.loads((await ws.receive()).data)
        await ws.send_str(json.dumps({"type": "stop"}))
        async with asyncio.timeout(10):
            async for msg in ws:
                if msg.type == WSMsgType.TEXT and json.loads(msg.data)["type"] == "end":
                    break
        await ws.close()
        await asyncio.sleep(0.1)

    assert ready["provider"] == "gemini"
    assert ready["output_sample_rate"] == 24000
    assert fake.key == "g-test"
    declarations = fake.received[0]["setup"]["tools"][0]["functionDeclarations"]
    names = {d["name"] for d in declarations}
    assert "llm__GetDateTime" in names
    turn_on = next(d for d in declarations if d["name"].endswith("HassTurnOn"))
    assert turn_on["parameters"]["type"] == "object"
    assert "additionalProperties" not in json.dumps(declarations)


async def test_missing_key_for_provider(hass: HomeAssistant, hass_client) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={"api_key": "sk-test"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    client = await hass_client()
    response = await client.get(f"{WS_PATH}?provider=gemini")
    assert response.status == 503
