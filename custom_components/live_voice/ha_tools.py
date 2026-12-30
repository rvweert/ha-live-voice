"""Expose Home Assistant's Assist LLM API as backend function tools."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import llm

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
_COMBINATORS = ("oneOf", "anyOf", "allOf")
_JSON_NUMBERS = {"JsonInteger()": "integer", "JsonNumber()": "number"}


def _to_openapi(tool: llm.Tool, custom_serializer: Any) -> dict[str, Any]:
    if not tool.parameters.schema:
        return {"type": "object", "properties": {}}
    try:
        # Home Assistant 2026.8 and newer.
        from probatio import UNSUPPORTED, to_openapi  # type: ignore[import]  # noqa: PLC0415

        def serializer(value: Any) -> Any:
            # Numbers of MCP tools come from a JSON schema; probatio reads them
            # but does not write their type back. Without a type the model
            # sends "12" instead of 12, which the MCP server refuses.
            if repr(value) in _JSON_NUMBERS:
                return {"type": _JSON_NUMBERS[repr(value)]}
            return custom_serializer(value) if custom_serializer else UNSUPPORTED

        return to_openapi(tool.parameters, custom_serializer=serializer)
    except ImportError:
        from voluptuous_openapi import convert  # type: ignore[import]  # noqa: PLC0415

        return convert(tool.parameters, custom_serializer=custom_serializer)


def _flatten(schema: dict[str, Any]) -> dict[str, Any]:
    """OpenAI rejects combinators at the root of function parameters.

    Expose the union of their properties instead; Home Assistant still
    validates the arguments when the tool runs.
    """
    result = {
        key: value
        for key, value in schema.items()
        if key not in (*_COMBINATORS, "enum", "const", "not")
    }
    properties = dict(result.get("properties", {}))
    required = set(result.get("required", ()))
    for keyword in _COMBINATORS:
        for sub in schema.get(keyword, ()):
            if isinstance(sub, dict):
                properties.update(sub.get("properties", {}))
                if keyword == "allOf":
                    required.update(sub.get("required", ()))
    result["type"] = "object"
    result["properties"] = properties
    if required:
        result["required"] = sorted(required)
    else:
        result.pop("required", None)
    return result


class HomeAssistantTools:
    """ToolProvider backed by the Assist API for one device."""

    def __init__(
        self, hass: HomeAssistant, device_id: str | None, api_ids: list[str] | None = None
    ) -> None:
        self._hass = hass
        self._device_id = device_id
        self._api_ids = api_ids or [llm.LLM_API_ASSIST]
        self._api: llm.APIInstance | None = None

    def _available_api_ids(self) -> list[str]:
        """Leave out APIs that are gone, such as an MCP server that is down.

        Home Assistant refuses the whole request when one API is missing; the
        user would then lose the lights because the music server is off.
        """
        registered = {api.id for api in llm.async_get_apis(self._hass)}
        available = [api_id for api_id in self._api_ids if api_id in registered]
        if missing := [api_id for api_id in self._api_ids if api_id not in registered]:
            _LOGGER.warning("Tools not available, continuing without: %s", missing)
        return available or [llm.LLM_API_ASSIST]

    async def async_setup(self) -> tuple[list[dict[str, Any]], str]:
        self._api = await llm.async_get_api(
            hass=self._hass,
            api_id=self._available_api_ids(),
            llm_context=llm.LLMContext(
                platform=DOMAIN,
                context=Context(),
                language=self._hass.config.language,
                assistant="conversation",
                device_id=self._device_id,
            ),
        )
        tools: list[dict[str, Any]] = []
        for tool in self._api.tools:
            try:
                parameters = _flatten(_to_openapi(tool, self._api.custom_serializer))
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Skipping schema of tool %s: %s", tool.name, err)
                parameters = {"type": "object", "properties": {}}
            tools.append(
                {
                    "type": "function",
                    "name": tool.name,
                    "description": tool.description or f"Execute {tool.name}",
                    "parameters": parameters,
                }
            )
        return tools, self._api.api_prompt

    async def async_call(self, name: str, args: dict[str, Any]) -> Any:
        if self._api is None:
            raise RuntimeError("Tools are not set up")
        result = await self._api.async_call_tool(
            llm.ToolInput(tool_name=name, tool_args=args)
        )
        if isinstance(result, dict):
            return result
        if hasattr(result, "data"):
            # Newer cores return a ToolResult object instead of a dict.
            return {
                "success": not getattr(result, "error", False),
                "result": result.data,
            }
        return {"success": True, "result": result}
