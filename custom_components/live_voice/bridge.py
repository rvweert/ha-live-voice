"""Bridge one device audio stream to one live model session.

The device side is transport-agnostic: anything that yields PCM chunks and
control messages and accepts PCM chunks and JSON messages. No Home Assistant
imports here, so the bridge can run standalone and under test.

Device protocol (see README):
  device -> bridge: binary = PCM16 mono 16 kHz,
                    text = {"type": "stop"} / {"type": "interrupt"} (informational)
  bridge -> device: binary = PCM16 mono at `output_sample_rate`,
                    text = ready / transcript / flush / error / end
"""

from __future__ import annotations

import array
import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
import json
import logging
import time
from typing import Any, Protocol

from aiohttp import ClientSession

from .const import (
    DEFAULT_BACKEND_MODEL,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_GEMINI_VOICE,
    DEFAULT_IDLE_TIMEOUT,
    DEFAULT_LANGUAGE,
    DEFAULT_MODEL,
    DEFAULT_VOICE,
    PROVIDER_GEMINI,
    PROVIDER_OPENAI,
    SAMPLE_RATE,
)
from .gemini_live import GeminiLiveProvider
from .history import TurnRecorder
from .live import (
    Activity,
    ApiError,
    Audio,
    Closed,
    Flush,
    LiveError,
    LiveProvider,
    SessionSpec,
    ToolCall,
    ToolCalls,
    Transcript,
)
from .openai_live import OpenAILiveProvider

_LOGGER = logging.getLogger(__name__)

_CLOSE_TIMEOUT = 5.0
_TOOL_TIMEOUT = 30.0
# Never let "the model is busy" keep a paid session open forever.
_MAX_BUSY = 60.0
# Send audio to the device at most this far ahead of real time. Gemini
# delivers a whole answer in a burst; pacing keeps the device buffer small.
# An interruption drops the device buffer, so the lead does not delay it.
# Must be above any provider's `start_cushion`.
_PACE_LEAD = 1.0
_PACE_CHUNK = 0.1
# After the model asks to end the conversation, let it finish its goodbye:
# close once the transcript has been quiet this long, or at the latest after
# _END_MAX seconds.
_END_QUIET = 1.5
# After the device's stop word, drop model audio this long: the model may
# keep talking for a moment before its own detection catches up.
_STOP_DISCARD = 1.5
# Incoming microphone audio louder than this (mean absolute sample value)
# counts as the user talking and keeps the session alive. At microphone gain 64
# background noise measures 150-400, speech mostly 400 and up.
_SPEECH_LEVEL = 300
# Sound alone keeps the session alive this long after the last sign of a real
# conversation (a transcript, a reply, a tool call). Long enough for a sentence
# whose transcript is still to come; a television does not hold it open.
_MAX_SOUND_ONLY = 12.0
_END_MAX = 8.0

END_TOOL = "end_conversation"
END_TOOL_DECLARATION = {
    "type": "function",
    "name": END_TOOL,
    "description": (
        "End the conversation. Call this when the user says goodbye, thanks you "
        "and is done, or asks you to stop listening. Say a short goodbye after "
        "calling it."
    ),
    "parameters": {"type": "object", "properties": {}},
}


@dataclass
class BridgeConfig:
    """Settings for one bridged session."""

    api_key: str
    provider: str = PROVIDER_OPENAI
    model: str | None = None
    voice: str | None = None
    backend_model: str = DEFAULT_BACKEND_MODEL
    language: str = DEFAULT_LANGUAGE
    instructions: str | None = None
    backend_instructions: str | None = None
    idle_timeout: float = DEFAULT_IDLE_TIMEOUT
    sample_rate: int = SAMPLE_RATE
    url: str | None = None
    web_search: bool = False
    history: str = ""


class ToolProvider(Protocol):
    """Supplies function tools to the model and executes them."""

    async def async_setup(self) -> tuple[list[dict[str, Any]], str]:
        """Return (function tool declarations, extra prompt)."""

    async def async_call(self, name: str, args: dict[str, Any]) -> Any:
        """Run one tool call and return a JSON-serialisable result."""


class DeviceChannel(Protocol):
    """Outgoing half of the device connection."""

    async def send_audio(self, pcm: bytes) -> None: ...

    async def send_json(self, message: dict[str, Any]) -> None: ...


def _mean_level(pcm: bytes) -> float:
    """Mean absolute sample value of PCM16 audio."""
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - len(pcm) % 2])
    if not samples:
        return 0.0
    # Every 4th sample is plenty for a level estimate.
    picked = samples[::4]
    return sum(abs(value) for value in picked) / len(picked)


def make_provider(
    http: ClientSession, config: BridgeConfig, tools: list[dict[str, Any]], tool_prompt: str
) -> LiveProvider:
    """Create the provider for one session."""
    gemini = config.provider == PROVIDER_GEMINI
    spec = SessionSpec(
        api_key=config.api_key,
        model=config.model or (DEFAULT_GEMINI_MODEL if gemini else DEFAULT_MODEL),
        voice=config.voice or (DEFAULT_GEMINI_VOICE if gemini else DEFAULT_VOICE),
        language=config.language,
        instructions=config.instructions,
        backend_model=config.backend_model,
        backend_instructions=config.backend_instructions,
        tools=tools,
        tool_prompt=tool_prompt,
        input_sample_rate=config.sample_rate,
        url=config.url,
        web_search=config.web_search,
        history=config.history,
    )
    if gemini:
        return GeminiLiveProvider(http, spec)
    if config.provider == PROVIDER_OPENAI:
        return OpenAILiveProvider(http, spec)
    raise LiveError(f"Unknown provider {config.provider}")


@dataclass
class Bridge:
    """Runs one session from `ready` to `end`."""

    http: ClientSession
    config: BridgeConfig
    device: DeviceChannel
    tools: ToolProvider | None = None
    transcript: TurnRecorder = field(default_factory=TurnRecorder, init=False)

    _live: LiveProvider | None = field(default=None, init=False)
    _last_activity: float = field(default=0.0, init=False)
    _last_confirmed: float = field(default=0.0, init=False)
    _busy: int = field(default=0, init=False)
    _busy_since: float | None = field(default=None, init=False)
    _background: set[asyncio.Task[None]] = field(default_factory=set, init=False)
    _usage: dict[str, Any] | None = field(default=None, init=False)
    _closed_reason: str | None = field(default=None, init=False)
    _audio: asyncio.Queue[bytes] = field(default_factory=asyncio.Queue, init=False)
    _sent_until: float = field(default=0.0, init=False)
    _drops: int = field(default=0, init=False)
    _discard_until: float = field(default=0.0, init=False)
    _end_requested: float | None = field(default=None, init=False)
    _last_transcript: float = field(default=0.0, init=False)
    _level_logged: float = field(default=0.0, init=False)

    async def run(self, incoming: AsyncIterator[bytes | dict[str, Any]]) -> str:
        """Bridge until either side ends. Returns the end reason."""
        tool_decls: list[dict[str, Any]] = []
        tool_prompt = ""
        try:
            if self.tools is not None:
                tool_decls, tool_prompt = await self.tools.async_setup()
            tool_decls = [*tool_decls, END_TOOL_DECLARATION]
            self._live = make_provider(self.http, self.config, tool_decls, tool_prompt)
            # Tell the device to stream now, before the provider is connected:
            # connecting takes up to 2 s and the user is already talking. What
            # arrives meanwhile queues on the socket and is sent on afterwards.
            await self.device.send_json(
                {
                    "type": "ready",
                    "output_sample_rate": self._live.output_sample_rate,
                    "provider": self.config.provider,
                }
            )
            await self._live.connect()
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Could not start %s session: %s", self.config.provider, err)
            await self.device.send_json({"type": "error", "message": str(err)})
            await self.device.send_json({"type": "end", "reason": "error"})
            return "error"

        _LOGGER.debug(
            "%s session %s started with %d tools",
            self.config.provider,
            self._live.session_id,
            len(tool_decls),
        )
        self._touch()

        live = asyncio.create_task(self._pump_live())
        device = asyncio.create_task(self._pump_device(incoming))
        idle = asyncio.create_task(self._watch_idle())
        pacer = asyncio.create_task(self._pace_audio())
        reason = "error"
        try:
            done, _ = await asyncio.wait(
                {live, device, idle}, return_when=asyncio.FIRST_COMPLETED
            )
            if live in done:
                reason = self._closed_reason or "closed"
                if (exc := live.exception()) is not None:
                    _LOGGER.error("Live session failed: %s", exc)
                    reason = "error"
                else:
                    # Let the device hear what the model already said.
                    await self._drain_audio()
            else:
                reason = "client"
                if idle in done:
                    reason = "ended" if self._end_requested else "idle"
                if (exc := next(iter(done)).exception()) is not None:
                    _LOGGER.error("Bridge task failed: %s", exc)
                await self._close_gracefully(live)
        finally:
            for task in (live, device, idle, pacer, *self._background):
                task.cancel()
            await asyncio.gather(
                live, device, idle, pacer, *self._background, return_exceptions=True
            )
            await self._live.abort()
            try:
                await self.device.send_json(
                    {"type": "end", "reason": reason, "usage": self._usage}
                )
            except Exception:  # noqa: BLE001 - device may already be gone
                pass
        _LOGGER.debug("Live session ended: %s usage=%s", reason, self._usage)
        return reason

    def _touch(self) -> None:
        self._last_activity = self._last_confirmed = time.monotonic()

    def _touch_sound(self) -> None:
        """Microphone sound: may be the user, may be the television."""
        now = time.monotonic()
        if now - self._last_confirmed < _MAX_SOUND_ONLY:
            self._last_activity = now

    async def _close_gracefully(self, live: asyncio.Task[None]) -> None:
        """Ask the provider to confirm the end so final usage is known."""
        assert self._live is not None
        try:
            await self._live.request_close()
            await asyncio.wait_for(asyncio.shield(live), _CLOSE_TIMEOUT)
        except (TimeoutError, LiveError, ConnectionError):
            _LOGGER.debug("Live session did not confirm close")
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Error while closing live session: %s", err)

    async def _pump_device(
        self, incoming: AsyncIterator[bytes | dict[str, Any]]
    ) -> None:
        assert self._live is not None
        carry = b""
        async for message in incoming:
            if isinstance(message, dict):
                if message.get("type") == "stop":
                    return
                if message.get("type") == "interrupt":
                    if message.get("hard"):
                        # The device recognised the stop word itself and went
                        # quiet: drop the rest of this reply here too.
                        _LOGGER.debug("Device stop word: dropping the reply")
                        self._drop_audio()
                        self._discard_until = time.monotonic() + _STOP_DISCARD
                    else:
                        # Loud input went through; the model decides whether
                        # it was an interruption (Flush, or going quiet).
                        _LOGGER.debug("Device passed loud input during a reply")
                continue
            chunk = carry + message
            complete = len(chunk) - len(chunk) % 2
            carry = chunk[complete:]
            if complete:
                level = _mean_level(chunk[:complete])
                if level > _SPEECH_LEVEL:
                    # The transcript can lag a long sentence by many seconds;
                    # do not let the idle timer close the session mid-sentence.
                    self._touch_sound()
                    now = time.monotonic()
                    if now - self._level_logged > 1.0:
                        # One line per second while the user is audible, so a
                        # missing transcript can be told from missing audio.
                        self._level_logged = now
                        _LOGGER.debug("Microphone audible: level %.0f", level)
                await self._live.send_audio(chunk[:complete])

    def _is_busy(self) -> bool:
        """True while an answer is being worked on or still being played."""
        assert self._live is not None
        now = time.monotonic()
        if self._sent_until - now > _PACE_LEAD * 0.75:
            return True  # the device has not heard the whole answer yet
        if self._busy or self._live.busy:
            if self._busy_since is None:
                self._busy_since = now
            return now - self._busy_since < _MAX_BUSY
        self._busy_since = None
        return False

    def _goodbye_done(self) -> bool:
        if self._end_requested is None:
            return False
        now = time.monotonic()
        if now - self._end_requested > _END_MAX:
            return True
        spoken = self._sent_until - now < 0.1  # nothing queued for the device
        quiet = now - max(self._last_transcript, self._end_requested) > _END_QUIET
        return spoken and quiet

    async def _watch_idle(self) -> None:
        while True:
            await asyncio.sleep(0.25)
            if self._goodbye_done():
                return
            if self._is_busy():
                self._touch()
            elif time.monotonic() - self._last_activity > self.config.idle_timeout:
                return

    async def _pace_audio(self) -> None:
        """Forward model audio, at most `_PACE_LEAD` ahead of real time."""
        assert self._live is not None
        bytes_per_second = self._live.output_sample_rate * 2
        cushion = getattr(self._live, "start_cushion", 0.0)
        while True:
            pcm = await self._audio.get()
            try:
                now = time.monotonic()
                if cushion and self._sent_until <= now:
                    # The device has run dry and this provider streams in
                    # real time: gather a cushion before forwarding again.
                    drops = self._drops
                    deadline = now + cushion
                    while (
                        (self._audio.qsize() + 1) * _PACE_CHUNK < cushion
                        and time.monotonic() < deadline
                    ):
                        await asyncio.sleep(0.02)
                    if self._drops != drops:
                        continue  # flushed while waiting; this chunk is stale
                    now = time.monotonic()
                self._sent_until = max(self._sent_until, now)
                if (wait := self._sent_until - now - _PACE_LEAD) > 0:
                    await asyncio.sleep(wait)
                await self.device.send_audio(pcm)
                self._sent_until += len(pcm) / bytes_per_second
            finally:
                self._audio.task_done()

    def _queue_audio(self, pcm: bytes) -> None:
        assert self._live is not None
        step = int(self._live.output_sample_rate * _PACE_CHUNK) * 2
        for start in range(0, len(pcm), step):
            self._audio.put_nowait(pcm[start : start + step])

    def _drop_audio(self) -> None:
        self._drops += 1
        while not self._audio.empty():
            self._audio.get_nowait()
            self._audio.task_done()
        self._sent_until = time.monotonic()

    async def _drain_audio(self) -> None:
        try:
            await asyncio.wait_for(self._audio.join(), 30)
        except TimeoutError:
            pass

    async def _pump_live(self) -> None:
        assert self._live is not None
        async for event in self._live.events():
            if isinstance(event, Audio):
                if time.monotonic() >= self._discard_until:
                    self._queue_audio(event.pcm)
            elif isinstance(event, Transcript):
                self._touch()
                self._last_transcript = time.monotonic()
                self.transcript.add(event.role, event.text)
                _LOGGER.debug("%s: %s", event.role, event.text)
                await self.device.send_json(
                    {"type": "transcript", "role": event.role, "text": event.text}
                )
            elif isinstance(event, Flush):
                self._touch()
                self._drop_audio()
                # The provider confirmed it: what follows is a new reply.
                self._discard_until = 0.0
                await self.device.send_json({"type": "flush"})
            elif isinstance(event, ToolCalls):
                self._touch()
                self._spawn(self._answer_tools(event.calls))
            elif isinstance(event, Activity):
                self._touch()
            elif isinstance(event, ApiError):
                _LOGGER.warning("Live API error: %s", event.message)
                await self.device.send_json({"type": "error", "message": event.message})
            elif isinstance(event, Closed):
                self._usage = event.usage
                self._closed_reason = event.reason
                return

    def _spawn(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _run_tool(self, call: ToolCall) -> str:
        """Execute one function call. Always returns a JSON string."""
        started = time.monotonic()
        try:
            if call.name == END_TOOL:
                _LOGGER.debug("Model asked to end the conversation")
                self._end_requested = time.monotonic()
                return json.dumps({"success": True, "note": "Say goodbye now."})
            if self.tools is None:
                raise LiveError("No tools are configured")
            async with asyncio.timeout(_TOOL_TIMEOUT):
                result = await self.tools.async_call(call.name, call.arguments)
        except Exception as err:  # noqa: BLE001 - report failure to the model
            _LOGGER.warning("Tool %s failed: %s", call.name, err)
            result = {"error": str(err) or type(err).__name__}
        _LOGGER.debug(
            "Tool %s(%s) -> %s in %.0f ms",
            call.name,
            call.arguments,
            result,
            (time.monotonic() - started) * 1000,
        )
        return json.dumps(result, default=str, ensure_ascii=False)

    async def _answer_tools(self, calls: list[ToolCall]) -> None:
        """Run the calls together and hand every result back in one go."""
        assert self._live is not None
        self._busy += 1
        try:
            outputs = await asyncio.gather(*(self._run_tool(call) for call in calls))
            await self._live.send_tool_results(list(zip(calls, outputs, strict=True)))
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Could not return tool results: %s", err)
        finally:
            self._busy -= 1
