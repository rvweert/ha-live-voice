"""WebSocket endpoint that satellites connect to."""

from __future__ import annotations

from collections.abc import AsyncIterator
import json
import logging
from typing import Any

from aiohttp import WSMsgType, web

from homeassistant.components.http import KEY_HASS, HomeAssistantView
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .arbiter import Arbiter
from .bridge import Bridge, BridgeConfig
from .const import (
    CONF_API_KEY,
    CONF_BACKEND_MODEL,
    CONF_GEMINI_API_KEY,
    CONF_GEMINI_MODEL,
    CONF_GEMINI_VOICE,
    CONF_HISTORY_HOURS,
    CONF_IDLE_TIMEOUT,
    CONF_INSTRUCTIONS,
    CONF_LANGUAGE,
    CONF_LLM_APIS,
    CONF_MODEL,
    CONF_PROVIDER,
    CONF_VOICE,
    CONF_WEB_SEARCH,
    DEFAULT_BACKEND_MODEL,
    DEFAULT_HISTORY_HOURS,
    DEFAULT_IDLE_TIMEOUT,
    DEFAULT_LANGUAGE,
    DOMAIN,
    EVENT_SESSION_ENDED,
    EVENT_SESSION_STARTED,
    PROVIDER_GEMINI,
    PROVIDER_OPENAI,
    PROVIDERS,
    WS_PATH,
)
from .ha_tools import HomeAssistantTools
from .history import History

_LOGGER = logging.getLogger(__name__)


_HISTORY_KEY = f"{DOMAIN}.history"


async def _load_history(hass: HomeAssistant, hours: float) -> tuple[History, Store]:
    """The stored conversations, without the ones past their time."""
    data = hass.data.setdefault(DOMAIN, {})
    if "history" not in data:
        store: Store = Store(hass, 1, _HISTORY_KEY, private=True)
        stored = await store.async_load()
        data.setdefault("history", (History(stored), store))
    history, store = data["history"]
    if history.prune(dt_util.now(), hours):
        store.async_delay_save(lambda: history.data, 1)
    return history, store


def _flag(value: str | None, default: bool) -> bool:
    if value is None:
        return bool(default)
    return value.lower() in ("1", "true", "yes", "on")


class _WsDevice:
    def __init__(self, ws: web.WebSocketResponse) -> None:
        self._ws = ws

    async def send_audio(self, pcm: bytes) -> None:
        await self._ws.send_bytes(pcm)

    async def send_json(self, message: dict[str, Any]) -> None:
        await self._ws.send_str(json.dumps(message))


async def _incoming(ws: web.WebSocketResponse) -> AsyncIterator[bytes | dict[str, Any]]:
    async for msg in ws:
        if msg.type == WSMsgType.BINARY:
            yield msg.data
        elif msg.type == WSMsgType.TEXT:
            try:
                data = json.loads(msg.data)
            except ValueError:
                continue
            if isinstance(data, dict):
                yield data


class LiveVoiceWebSocketView(HomeAssistantView):
    """One WebSocket connection is one Live session."""

    url = WS_PATH
    name = "api:live_voice:ws"
    requires_auth = True

    async def get(self, request: web.Request) -> web.StreamResponse:
        hass = request.app[KEY_HASS]
        entries = hass.config_entries.async_loaded_entries(DOMAIN)
        if not entries:
            return web.Response(status=503, text="Live Voice is not configured")
        settings = {**entries[0].data, **entries[0].options}

        device_id = request.query.get("device_id")
        area = None
        if device_id:
            if (device := dr.async_get(hass).async_get(device_id)) is None:
                _LOGGER.warning("Unknown device_id %s; ignoring it", device_id)
                device_id = None
            else:
                area = device.area_id
        try:
            wake_level = float(request.query.get("level") or 0)
        except ValueError:
            wake_level = 0.0

        provider = request.query.get("provider") or settings.get(
            CONF_PROVIDER, PROVIDER_OPENAI
        )
        if provider not in PROVIDERS:
            return web.Response(status=400, text=f"Unknown provider {provider}")
        gemini = provider == PROVIDER_GEMINI
        api_key = settings.get(CONF_GEMINI_API_KEY if gemini else CONF_API_KEY)
        if not api_key:
            return web.Response(status=503, text=f"No API key configured for {provider}")

        # Conversations are remembered per room; without a device there is none.
        room = area or device_id
        hours = float(settings.get(CONF_HISTORY_HOURS, DEFAULT_HISTORY_HOURS))
        history, store = await _load_history(hass, hours)
        remember = room is not None and hours > 0
        earlier = history.prompt(room, dt_util.now()) if remember else ""

        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=0)
        await ws.prepare(request)

        arbiter: Arbiter = hass.data.setdefault(DOMAIN, {}).setdefault("arbiter", Arbiter())
        if area and device_id and not await arbiter.claim(area, device_id, wake_level):
            # Another satellite in this room heard the wake word better, or
            # already has a session: this one goes quiet without an error.
            _LOGGER.debug("Device %s yields in area %s (level %.0f)", device_id, area, wake_level)
            await ws.send_str(json.dumps({"type": "end", "reason": "yielded"}))
            await ws.close()
            return ws

        config = BridgeConfig(
            api_key=api_key,
            provider=provider,
            model=settings.get(CONF_GEMINI_MODEL if gemini else CONF_MODEL) or None,
            voice=settings.get(CONF_GEMINI_VOICE if gemini else CONF_VOICE) or None,
            backend_model=settings.get(CONF_BACKEND_MODEL, DEFAULT_BACKEND_MODEL),
            language=settings.get(CONF_LANGUAGE, DEFAULT_LANGUAGE),
            instructions=settings.get(CONF_INSTRUCTIONS) or None,
            idle_timeout=float(settings.get(CONF_IDLE_TIMEOUT, DEFAULT_IDLE_TIMEOUT)),
            web_search=_flag(request.query.get("web_search"), settings.get(CONF_WEB_SEARCH, False)),
            history=earlier,
            # Not in the config flow: lets tests point at a fake server.
            url=settings.get("url"),
        )
        bridge = Bridge(
            http=async_get_clientsession(hass),
            config=config,
            device=_WsDevice(ws),
            tools=HomeAssistantTools(hass, device_id, settings.get(CONF_LLM_APIS)),
        )
        event_data = {"device_id": device_id, "area_id": area}
        hass.bus.async_fire(EVENT_SESSION_STARTED, event_data)
        try:
            await bridge.run(_incoming(ws))
        except Exception:
            _LOGGER.exception("Live Voice session crashed")
        finally:
            hass.bus.async_fire(EVENT_SESSION_ENDED, event_data)
            if area and device_id:
                arbiter.release(area, device_id)
            if remember and history.add(room, bridge.transcript.turns, dt_util.now()):
                store.async_delay_save(lambda: history.data, 1)
            await ws.close()
        return ws
