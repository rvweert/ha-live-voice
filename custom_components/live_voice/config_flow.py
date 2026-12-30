"""Config and options flow for Live Voice."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import llm
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    CONF_API_KEY,
    CONF_BACKEND_MODEL,
    CONF_GEMINI_API_KEY,
    CONF_GEMINI_MODEL,
    CONF_GEMINI_VOICE,
    CONF_PROVIDER,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_GEMINI_VOICE,
    PROVIDER_OPENAI,
    PROVIDERS,
    CONF_HISTORY_HOURS,
    CONF_IDLE_TIMEOUT,
    CONF_INSTRUCTIONS,
    CONF_LANGUAGE,
    CONF_LLM_APIS,
    CONF_MODEL,
    CONF_VOICE,
    CONF_WEB_SEARCH,
    DEFAULT_BACKEND_MODEL,
    DEFAULT_HISTORY_HOURS,
    DEFAULT_IDLE_TIMEOUT,
    DEFAULT_LANGUAGE,
    DEFAULT_MODEL,
    DEFAULT_VOICE,
    DOMAIN,
)


def _settings_schema(hass: HomeAssistant, current: dict[str, Any]) -> dict[Any, Any]:
    password = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
    apis = [SelectOptionDict(value=api.id, label=api.name) for api in llm.async_get_apis(hass)]
    return {
        vol.Required(
            CONF_PROVIDER, default=current.get(CONF_PROVIDER, PROVIDER_OPENAI)
        ): SelectSelector(SelectSelectorConfig(options=PROVIDERS)),
        vol.Optional(
            CONF_API_KEY,
            description={"suggested_value": current.get(CONF_API_KEY, "")},
        ): password,
        vol.Optional(
            CONF_GEMINI_API_KEY,
            description={"suggested_value": current.get(CONF_GEMINI_API_KEY, "")},
        ): password,
        vol.Required(CONF_MODEL, default=current.get(CONF_MODEL, DEFAULT_MODEL)): str,
        vol.Required(
            CONF_BACKEND_MODEL,
            default=current.get(CONF_BACKEND_MODEL, DEFAULT_BACKEND_MODEL),
        ): str,
        vol.Required(CONF_VOICE, default=current.get(CONF_VOICE, DEFAULT_VOICE)): str,
        vol.Required(
            CONF_GEMINI_MODEL,
            default=current.get(CONF_GEMINI_MODEL, DEFAULT_GEMINI_MODEL),
        ): str,
        vol.Required(
            CONF_GEMINI_VOICE,
            default=current.get(CONF_GEMINI_VOICE, DEFAULT_GEMINI_VOICE),
        ): str,
        vol.Required(
            CONF_LANGUAGE, default=current.get(CONF_LANGUAGE, DEFAULT_LANGUAGE)
        ): str,
        vol.Required(
            CONF_IDLE_TIMEOUT,
            default=current.get(CONF_IDLE_TIMEOUT, DEFAULT_IDLE_TIMEOUT),
        ): NumberSelector(NumberSelectorConfig(min=2, max=120, step=1)),
        vol.Required(
            CONF_HISTORY_HOURS,
            default=current.get(CONF_HISTORY_HOURS, DEFAULT_HISTORY_HOURS),
        ): NumberSelector(NumberSelectorConfig(min=0, max=168, step=1)),
        vol.Required(
            CONF_WEB_SEARCH, default=current.get(CONF_WEB_SEARCH, False)
        ): bool,
        # Which Home Assistant LLM APIs supply tools: Assist, and any MCP servers
        # added through the Model Context Protocol integration.
        vol.Required(
            CONF_LLM_APIS, default=current.get(CONF_LLM_APIS, [llm.LLM_API_ASSIST])
        ): SelectSelector(SelectSelectorConfig(options=apis, multiple=True)),
        vol.Optional(
            CONF_INSTRUCTIONS,
            description={"suggested_value": current.get(CONF_INSTRUCTIONS, "")},
        ): TextSelector(TextSelectorConfig(multiline=True)),
    }


class LiveVoiceConfigFlow(ConfigFlow, domain=DOMAIN):
    """Single-instance setup: an API key plus session settings."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")
        if user_input is not None:
            return self.async_create_entry(title="Live Voice", data=user_input)
        return self.async_show_form(
            step_id="user", data_schema=vol.Schema(_settings_schema(self.hass, {}))
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return LiveVoiceOptionsFlow()


class LiveVoiceOptionsFlow(OptionsFlow):
    """Change session settings without re-entering the key."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        current = {**self.config_entry.data, **self.config_entry.options}
        return self.async_show_form(
            step_id="init", data_schema=vol.Schema(_settings_schema(self.hass, current))
        )
