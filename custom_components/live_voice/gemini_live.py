"""Google Gemini Live provider: raw BidiGenerateContent WebSocket.

One model listens, reasons, calls tools and speaks. Output audio is PCM16 at
24 kHz, arrives faster than real time, and only while the model is speaking.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
import json
import logging
from typing import Any

from aiohttp import ClientSession, ClientWebSocketResponse, WSMsgType

from .const import DEFAULT_GEMINI_INSTRUCTIONS, GEMINI_URL, GEMINI_WEB_SEARCH_INSTRUCTION
from .live import (
    Activity,
    ApiError,
    Audio,
    Closed,
    Flush,
    LiveError,
    LiveEvent,
    SessionSpec,
    ToolCall,
    ToolCalls,
    Transcript,
)

_LOGGER = logging.getLogger(__name__)

# Gemini accepts a subset of OpenAPI in function parameters.
_SCHEMA_KEYS = (
    "type",
    "description",
    "enum",
    "format",
    "nullable",
    "required",
    "minimum",
    "maximum",
    "minItems",
    "maxItems",
)


def gemini_schema(schema: Any) -> dict[str, Any]:
    """Reduce a JSON schema to what Gemini function declarations accept."""
    if not isinstance(schema, dict):
        return {"type": "string"}
    result: dict[str, Any] = {key: schema[key] for key in _SCHEMA_KEYS if key in schema}
    kind = result.get("type")
    if isinstance(kind, list):  # e.g. ["string", "null"]
        kinds = [item for item in kind if item != "null"]
        result["type"] = kinds[0] if kinds else "string"
        if "null" in kind:
            result["nullable"] = True
    if "type" not in result:
        # anyOf / oneOf and friends: fall back to the first usable branch.
        for keyword in ("anyOf", "oneOf", "allOf"):
            branches = [b for b in schema.get(keyword, ()) if isinstance(b, dict)]
            if branches:
                return {**gemini_schema(branches[0]), **result}
        result["type"] = "object" if "properties" in schema else "string"
    if result.get("format") not in (None, "enum", "date-time"):
        result.pop("format")
    if isinstance(schema.get("properties"), dict):
        result["properties"] = {
            name: gemini_schema(sub) for name, sub in schema["properties"].items()
        }
    if "items" in schema:
        result["items"] = gemini_schema(schema["items"])
    elif result["type"] == "array":
        result["items"] = {"type": "string"}
    return result


# How much audio from before the detected start of speech the model gets. With
# 200 it loses the first word of a sentence that starts right after the wake
# word: 3 of 10 test sentences arrived whole, against 10 of 10 with 500.
GEMINI_PREFIX_PADDING_MS = 500


def build_setup(spec: SessionSpec) -> dict[str, Any]:
    """Build the `setup` message that opens the session."""
    instruction = (spec.instructions or DEFAULT_GEMINI_INSTRUCTIONS).replace(
        "{language}", spec.language
    )
    if spec.web_search:
        instruction = f"{instruction}{GEMINI_WEB_SEARCH_INSTRUCTION}"
    if spec.tool_prompt:
        instruction = f"{instruction}\n{spec.tool_prompt}"
    if spec.history:
        instruction = f"{instruction}\n\n{spec.history}"
    setup: dict[str, Any] = {
        "model": f"models/{spec.model}",
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {
                "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": spec.voice}}
            },
        },
        "systemInstruction": {"parts": [{"text": instruction}]},
        # The device sends the microphone during replies (behind the XMOS
        # echo canceller); the leftover echo must not count as the user
        # starting to speak. Gemini's default start sensitivity is HIGH.
        "realtimeInputConfig": {
            "automaticActivityDetection": {
                "startOfSpeechSensitivity": "START_SENSITIVITY_LOW",
                "prefixPaddingMs": GEMINI_PREFIX_PADDING_MS,
            }
        },
        "inputAudioTranscription": {},
        "outputAudioTranscription": {},
    }
    declarations = []
    for tool in spec.tools:
        declaration: dict[str, Any] = {
            "name": tool["name"],
            "description": tool.get("description") or tool["name"],
            # Home Assistant tools answer in milliseconds; let the model wait
            # for the result instead of talking over it.
            "behavior": "BLOCKING",
        }
        parameters = gemini_schema(tool.get("parameters") or {})
        if parameters.get("properties"):
            declaration["parameters"] = parameters
        declarations.append(declaration)
    tools: list[dict[str, Any]] = []
    if spec.web_search:
        tools.append({"googleSearch": {}})
    if declarations:
        tools.append({"functionDeclarations": declarations})
    if tools:
        setup["tools"] = tools
    return {"setup": setup}


class GeminiLiveProvider:
    """One Gemini Live session."""

    output_sample_rate = 24000

    def __init__(self, http: ClientSession, spec: SessionSpec) -> None:
        self._http = http
        self._spec = spec
        self._ws: ClientWebSocketResponse | None = None
        self.session_id: str | None = None
        self._mime = f"audio/pcm;rate={spec.input_sample_rate}"
        self._pending_tools = 0
        self._usage: dict[str, Any] | None = None
        self._closing = False

    @property
    def busy(self) -> bool:
        return self._pending_tools > 0

    async def connect(self, timeout: float = 15.0) -> None:
        self._ws = await self._http.ws_connect(
            self._spec.url or GEMINI_URL,
            params={"key": self._spec.api_key},
            heartbeat=20,
            max_msg_size=0,
        )
        await self._send(build_setup(self._spec))
        try:
            async with asyncio.timeout(timeout):
                async for message in self._raw_messages():
                    if "setupComplete" in message:
                        self.session_id = (message["setupComplete"] or {}).get(
                            "sessionId"
                        )
                        return
                    if "error" in message:
                        raise LiveError(json.dumps(message["error"]))
        except BaseException:
            await self.abort()
            raise
        reason = self._close_reason() or "Connection closed before setupComplete"
        await self.abort()
        raise LiveError(reason)

    def _close_reason(self) -> str | None:
        """Gemini reports setup problems in the WebSocket close frame."""
        if self._ws is None or self._ws.close_code in (None, 1000):
            return None
        return f"Gemini closed the connection ({self._ws.close_code})"

    async def _send(self, message: dict[str, Any]) -> None:
        if self._ws is None or self._ws.closed:
            raise LiveError("Live connection is closed")
        await self._ws.send_str(json.dumps(message))

    async def send_audio(self, pcm: bytes) -> None:
        await self._send(
            {
                "realtimeInput": {
                    "audio": {
                        "data": base64.b64encode(pcm).decode("ascii"),
                        "mimeType": self._mime,
                    }
                }
            }
        )

    async def send_tool_results(self, results: list[tuple[ToolCall, str]]) -> None:
        self._pending_tools = max(0, self._pending_tools - len(results))
        await self._send(
            {
                "toolResponse": {
                    "functionResponses": [
                        {
                            "id": call.call_id,
                            "name": call.name,
                            "response": {"result": json.loads(output)},
                        }
                        for call, output in results
                    ]
                }
            }
        )

    async def request_close(self) -> None:
        # There is no close handshake with usage; closing the socket is it.
        self._closing = True
        await self.abort()

    async def abort(self) -> None:
        if self._ws is not None and not self._ws.closed:
            await self._ws.close()

    async def _raw_messages(self) -> AsyncIterator[dict[str, Any]]:
        assert self._ws is not None
        async for msg in self._ws:
            # Gemini sends its JSON in binary frames.
            if msg.type in (WSMsgType.TEXT, WSMsgType.BINARY):
                yield json.loads(msg.data)
            elif msg.type == WSMsgType.ERROR:
                raise LiveError(f"WebSocket error: {self._ws.exception()}")

    async def events(self) -> AsyncIterator[LiveEvent]:
        async for message in self._raw_messages():
            if usage := message.get("usageMetadata"):
                self._usage = {"tokens": usage.get("totalTokenCount")}
            if content := message.get("serverContent"):
                if content.get("interrupted"):
                    yield Flush()
                for part in (content.get("modelTurn") or {}).get("parts") or []:
                    data = (part.get("inlineData") or {}).get("data")
                    if data:
                        yield Audio(base64.b64decode(data))
                if text := (content.get("inputTranscription") or {}).get("text"):
                    yield Transcript("user", text)
                if text := (content.get("outputTranscription") or {}).get("text"):
                    yield Transcript("assistant", text)
            if tool_call := message.get("toolCall"):
                calls = [
                    ToolCall(call.get("id") or "", call.get("name") or "", call.get("args") or {})
                    for call in tool_call.get("functionCalls") or []
                ]
                if calls:
                    self._pending_tools += len(calls)
                    yield ToolCalls(calls)
            if "toolCallCancellation" in message:
                self._pending_tools = 0
                yield Activity()
            if "goAway" in message:
                _LOGGER.debug("Gemini announced the end of the session")
                yield Closed("expired", self._usage)
                return
            if "error" in message:
                yield ApiError(json.dumps(message["error"]))
        if self._closing:
            yield Closed("client_closed", self._usage)
        elif reason := self._close_reason():
            yield ApiError(reason)
            yield Closed("error", self._usage)
