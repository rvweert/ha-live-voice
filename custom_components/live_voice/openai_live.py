"""OpenAI gpt-live provider: primary WebSocket with Responses delegation.

The live model speaks; a backend Responses model reasons and calls tools.
Output audio is a continuous real-time stream that includes silence.
"""

from __future__ import annotations

import array
import asyncio
import base64
from collections.abc import AsyncIterator
import json
import logging
from typing import Any

from aiohttp import ClientSession, ClientWebSocketResponse, WSMsgType

from .const import (
    DEFAULT_BACKEND_INSTRUCTIONS,
    DEFAULT_BACKEND_MODEL,
    DEFAULT_INSTRUCTIONS,
    LIVE_URL,
    OPENAI_WEB_SEARCH_CAPABILITY,
    OPENAI_WEB_SEARCH_DELEGATE,
)
from .live import (
    Activity,
    ApiError,
    Audio,
    Closed,
    LiveError,
    LiveEvent,
    SessionSpec,
    ToolCall,
    ToolCalls,
    Transcript,
)

_LOGGER = logging.getLogger(__name__)
_RESPONSE_ENDED = ("response.completed", "response.failed", "response.incomplete")


def build_session(spec: SessionSpec) -> dict[str, Any]:
    """Build the `session` object for `session.start`."""
    instructions = (
        (spec.instructions or DEFAULT_INSTRUCTIONS)
        .replace("{language}", spec.language)
        .replace(
            "{web_search_capability}",
            OPENAI_WEB_SEARCH_CAPABILITY if spec.web_search else "",
        )
        .replace(
            "{web_search_delegate}",
            OPENAI_WEB_SEARCH_DELEGATE if spec.web_search else "",
        )
    )
    if spec.history:
        instructions = f"{instructions}\n\n{spec.history}"
    backend = (spec.backend_instructions or DEFAULT_BACKEND_INSTRUCTIONS).replace(
        "{language}", spec.language
    )
    if spec.tool_prompt:
        backend = f"{backend}\n## Task instructions\n{spec.tool_prompt}"
    responses: dict[str, Any] = {
        "model": spec.backend_model or DEFAULT_BACKEND_MODEL,
        "instructions": backend,
    }
    tools = list(spec.tools)
    if spec.web_search:
        tools.append({"type": "web_search"})
    if tools:
        responses["tools"] = tools
        responses["tool_choice"] = "auto"
    return {
        "model": spec.model,
        "instructions": instructions,
        "audio": {
            "format": {"type": "audio/pcm", "rate": spec.input_sample_rate},
            "output": {"voice": spec.voice},
        },
        "delegation": {"type": "responses", "responses": responses},
    }


# gpt-live-1 speaks about 2.5x (8 dB) softer than Gemini Live. Bring it to
# the same level, with a soft knee so loud peaks do not clip.
OUTPUT_GAIN = 2.5
_KNEE = 20000
_KNEE_SLOPE = 0.3


def amplify(pcm: bytes) -> bytes:
    """Scale PCM16 by OUTPUT_GAIN, compressing peaks above _KNEE."""
    samples = array.array("h", pcm[: len(pcm) - len(pcm) % 2])
    for index, sample in enumerate(samples):
        value = sample * OUTPUT_GAIN
        if value > _KNEE:
            value = _KNEE + (value - _KNEE) * _KNEE_SLOPE
        elif value < -_KNEE:
            value = -_KNEE + (value + _KNEE) * _KNEE_SLOPE
        samples[index] = int(max(-32768.0, min(32767.0, value)))
    return samples.tobytes()


class OpenAILiveProvider:
    """One gpt-live session."""

    # Audio arrives at real-time pace, with silence padded in between: the
    # device must keep a cushion or every late packet is an audible gap.
    start_cushion = 0.6

    def __init__(self, http: ClientSession, spec: SessionSpec) -> None:
        self._http = http
        self._spec = spec
        self._ws: ClientWebSocketResponse | None = None
        self.session_id: str | None = None
        # Input and output share one format on this API.
        self.output_sample_rate = spec.input_sample_rate
        self._calls: dict[str, list[ToolCall]] = {}
        self._active_responses: set[str] = set()
        self._usage: dict[str, Any] | None = None

    @property
    def busy(self) -> bool:
        return bool(self._active_responses)

    async def connect(self, timeout: float = 15.0) -> None:
        self._ws = await self._http.ws_connect(
            self._spec.url or LIVE_URL,
            headers={"Authorization": f"Bearer {self._spec.api_key}"},
            heartbeat=20,
            max_msg_size=0,
        )
        await self._send(
            {
                "type": "session.start",
                "event_id": "start",
                "session": build_session(self._spec),
            }
        )
        try:
            async with asyncio.timeout(timeout):
                async for event in self._raw_events():
                    if event["type"] == "session.started":
                        self.session_id = event.get("session", {}).get("id")
                        return
                    if event["type"] == "error":
                        raise LiveError(_error_message(event))
        except BaseException:
            await self.abort()
            raise
        await self.abort()
        raise LiveError("Connection closed before session.started")

    async def _send(self, event: dict[str, Any]) -> None:
        if self._ws is None or self._ws.closed:
            raise LiveError("Live connection is closed")
        await self._ws.send_str(json.dumps(event))

    async def send_audio(self, pcm: bytes) -> None:
        await self._send(
            {
                "type": "session.input_audio.append",
                "audio": base64.b64encode(pcm).decode("ascii"),
            }
        )

    async def send_tool_results(self, results: list[tuple[ToolCall, str]]) -> None:
        """Send every function result, then continue the backend response."""
        for call, output in results:
            await self._send(
                {
                    "type": "response.item.create",
                    "event_id": f"result_{call.call_id}",
                    "item": {
                        "type": "function_call_output",
                        "call_id": call.call_id,
                        "output": output,
                    },
                }
            )
        await self._send(
            {
                "type": "response.create",
                "event_id": f"continue_{results[0][0].call_id}",
            }
        )

    async def request_close(self) -> None:
        await self._send({"type": "session.close"})

    async def abort(self) -> None:
        if self._ws is not None and not self._ws.closed:
            await self._ws.close()

    async def _raw_events(self) -> AsyncIterator[dict[str, Any]]:
        assert self._ws is not None
        async for msg in self._ws:
            if msg.type == WSMsgType.TEXT:
                yield json.loads(msg.data)
            elif msg.type == WSMsgType.ERROR:
                raise LiveError(f"WebSocket error: {self._ws.exception()}")

    async def events(self) -> AsyncIterator[LiveEvent]:
        async for event in self._raw_events():
            kind = event.get("type")
            if kind == "session.output_audio.delta":
                yield Audio(amplify(base64.b64decode(event["delta"])))
            elif kind == "session.input_transcript.delta":
                yield Transcript("user", event.get("delta") or "")
            elif kind == "session.output_transcript.delta":
                yield Transcript("assistant", event.get("delta") or "")
            elif kind == "session.delegation.created":
                _LOGGER.debug("Delegation created: %s", event.get("delegation"))
                yield Activity()
            elif kind == "response.event":
                if (calls := self._handle_response_event(event)) is not None:
                    yield ToolCalls(calls)
            elif kind == "session.usage.updated":
                self._usage = event.get("usage")
            elif kind == "session.closed":
                yield Closed(
                    event.get("reason") or "closed", event.get("usage") or self._usage
                )
                return
            elif kind == "error":
                yield ApiError(_error_message(event))
            else:
                _LOGGER.debug("Live event %s", kind)

    def _handle_response_event(self, envelope: dict[str, Any]) -> list[ToolCall] | None:
        """Collect backend function calls; hand them out when the response ends."""
        delegation_id = envelope.get("delegation_id") or ""
        event = envelope.get("event") or {}
        kind = event.get("type")
        if kind in _RESPONSE_ENDED:
            self._active_responses.discard(delegation_id)
        if kind == "response.created":
            self._calls[delegation_id] = []
            self._active_responses.add(delegation_id)
        elif kind == "response.output_item.done":
            item = event.get("item") or {}
            if item.get("type") == "function_call" and item.get("call_id"):
                try:
                    arguments = json.loads(item.get("arguments") or "{}")
                except ValueError:
                    arguments = {}
                self._calls.setdefault(delegation_id, []).append(
                    ToolCall(item["call_id"], item.get("name") or "", arguments)
                )
        elif kind == "response.completed":
            if calls := self._calls.pop(delegation_id, []):
                # The continuation is a new response; stay busy until it ends.
                self._active_responses.add(delegation_id)
                return calls
        elif kind in ("response.failed", "response.incomplete"):
            _LOGGER.warning("Backend response ended with %s", kind)
            self._calls.pop(delegation_id, None)
        return None


def _error_message(event: dict[str, Any]) -> str:
    error = event.get("error") or {}
    return error.get("message") or json.dumps(event)
