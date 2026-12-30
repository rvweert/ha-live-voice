"""The mute blueprint in a real Home Assistant core."""

from __future__ import annotations

import asyncio
from pathlib import Path
import shutil

from pytest_homeassistant_custom_component.common import async_mock_service

from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.live_voice.const import EVENT_SESSION_ENDED, EVENT_SESSION_STARTED

SOURCE = Path(__file__).parents[1] / "blueprints/automation/live_voice/mute_music.yaml"


async def test_mutes_what_plays_until_the_session_ends(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    hass.config.config_dir = str(tmp_path)
    target = tmp_path / "blueprints/automation/live_voice"
    target.mkdir(parents=True)
    shutil.copy(SOURCE, target)
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": {
                "use_blueprint": {
                    "path": "live_voice/mute_music.yaml",
                    "input": {
                        "satellites": ["voice-1"],
                        "speakers": ["media_player.a", "media_player.b", "media_player.c"],
                    },
                }
            }
        },
    )
    hass.states.async_set("media_player.a", "playing", {"is_volume_muted": False})
    hass.states.async_set("media_player.b", "idle", {"is_volume_muted": False})
    hass.states.async_set("media_player.c", "playing", {"is_volume_muted": True})
    calls = async_mock_service(hass, "media_player", "volume_mute")

    async def fire(event: str, device: str) -> None:
        hass.bus.async_fire(event, {"device_id": device, "area_id": "living"})
        # Not async_block_till_done: that waits for the running automation,
        # which waits for the next event.
        await asyncio.sleep(0.1)

    await fire(EVENT_SESSION_STARTED, "another")
    assert calls == []
    await fire(EVENT_SESSION_STARTED, "voice-1")
    assert [(c.data["entity_id"], c.data["is_volume_muted"]) for c in calls] == [
        (["media_player.a"], True)
    ]
    await fire(EVENT_SESSION_ENDED, "another")
    assert len(calls) == 1
    await fire(EVENT_SESSION_ENDED, "voice-1")
    assert [(c.data["entity_id"], c.data["is_volume_muted"]) for c in calls[1:]] == [
        (["media_player.a"], False)
    ]
