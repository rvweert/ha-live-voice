"""Provider-neutral contract between the bridge and a live speech model.

No Home Assistant imports: also used by the standalone runner and tests.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Protocol


class LiveError(Exception):
    """An error returned by, or while talking to, a live model API."""


@dataclass
class ToolCall:
    call_id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class Audio:
    """Model speech, PCM16 mono at the provider's output rate."""

    pcm: bytes


@dataclass
class Transcript:
    role: str  # "user" or "assistant"
    text: str


@dataclass
class Flush:
    """The user interrupted: audio not yet played is stale."""


@dataclass
class ToolCalls:
    """Run these and answer with `send_tool_results`."""

    calls: list[ToolCall]


@dataclass
class Activity:
    """Something happened that should keep the session from idling out."""


@dataclass
class ApiError:
    message: str


@dataclass
class Closed:
    reason: str
    usage: dict[str, Any] | None = None


LiveEvent = Audio | Transcript | Flush | ToolCalls | Activity | ApiError | Closed


@dataclass
class SessionSpec:
    """Everything a provider needs to open a session."""

    api_key: str
    model: str
    voice: str
    language: str
    instructions: str | None = None
    backend_model: str | None = None
    backend_instructions: str | None = None
    tools: list[dict[str, Any]] = field(default_factory=list)
    tool_prompt: str = ""
    input_sample_rate: int = 16000
    url: str | None = None
    web_search: bool = False
    history: str = ""  # earlier conversations, added to the system prompt


class LiveProvider(Protocol):
    """One live session. Created per conversation."""

    session_id: str | None
    output_sample_rate: int

    @property
    def busy(self) -> bool:
        """True while the model is working on an answer it has not spoken yet."""

    async def connect(self) -> None:
        """Open the session. Raises LiveError when it cannot start."""

    async def send_audio(self, pcm: bytes) -> None: ...

    async def send_tool_results(self, results: list[tuple[ToolCall, str]]) -> None:
        """Return one JSON string per call from a ToolCalls event."""

    def events(self) -> AsyncIterator[LiveEvent]:
        """Yield events until the session is over; ends with Closed when known."""

    async def request_close(self) -> None:
        """Ask for a graceful end. `events()` finishes when it is confirmed."""

    async def abort(self) -> None: ...
