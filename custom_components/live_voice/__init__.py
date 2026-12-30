"""Live Voice: full-duplex voice sessions for satellites via OpenAI gpt-live.

Home Assistant imports stay inside functions so that `bridge` and
`openai_live` can be imported without Home Assistant installed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_VIEW_REGISTERED = f"{DOMAIN}_view_registered"


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Register the device WebSocket endpoint."""
    from .http import LiveVoiceWebSocketView  # noqa: PLC0415

    if not hass.data.get(_VIEW_REGISTERED):
        hass.http.register_view(LiveVoiceWebSocketView())
        hass.data[_VIEW_REGISTERED] = True
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload the entry. The view stays and answers 503 without an entry."""
    return True


async def _async_reload(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
