"""Remember recent conversations, as background for the next one.

One list of conversations per room. No Home Assistant imports: the caller
persists `data` and passes the current time.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import time
from typing import Any

# The newest conversations win when the text gets longer than this.
MAX_CHARS = 4000
MAX_TURN_CHARS = 300
MAX_CONVERSATIONS = 40
# Both sides can talk at once; a fragment this soon after the speaker's
# previous one belongs to the same sentence.
_SAME_SENTENCE = 1.5

INTRO = (
    "Earlier conversations in this room, oldest first, for background only. Each "
    "one ended; the time shows how long ago. This is a new conversation. Use "
    'them when the user refers back to something ("and the other one?", "what did '
    'I ask just now?"). Speech recognition errors are possible. Never repeat or '
    "undo an action because of them, and never read the state of a device from "
    "them: check that with a tool. After more than an hour, ask what the user "
    "means when it is not clear. Do not bring them up yourself."
)


def _age(delta: timedelta) -> str:
    """How long ago, the way a person would say it."""
    minutes = int(delta.total_seconds() // 60)
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes} minute{'s' * (minutes > 1)} ago"
    hours = round(minutes / 60)
    if hours < 24:
        return f"{hours} hour{'s' * (hours > 1)} ago"
    days = round(hours / 24)
    return f"{days} day{'s' * (days > 1)} ago"


class TurnRecorder:
    """Join transcript fragments into turns."""

    def __init__(self) -> None:
        self._turns: list[list[Any]] = []  # [role, text, time of last fragment]

    def add(self, role: str, text: str) -> None:
        now = time.monotonic()
        for turn in self._turns[-1:-3:-1]:
            if turn[0] == role and (turn is self._turns[-1] or now - turn[2] < _SAME_SENTENCE):
                turn[1] += text
                turn[2] = now
                return
        self._turns.append([role, text, now])

    @property
    def turns(self) -> list[list[str]]:
        turns = [[role, " ".join(text.split())] for role, text, _ in self._turns]
        return [[role, text[:MAX_TURN_CHARS]] for role, text in turns if text]


class History:
    """Conversations per room: {room: [{"at": iso time, "turns": [[role, text]]}]}."""

    def __init__(self, data: dict[str, Any] | None = None) -> None:
        self.data: dict[str, list[dict[str, Any]]] = data or {}

    def add(self, room: str, turns: list[list[str]], at: datetime) -> bool:
        """Store a conversation. One without the user is noise."""
        if not any(role == "user" for role, _ in turns):
            return False
        entry = {"at": at.isoformat(), "turns": turns}
        self.data[room] = [*self.data.get(room, []), entry][-MAX_CONVERSATIONS:]
        return True

    def prune(self, now: datetime, hours: float) -> bool:
        """Forget what is older than `hours`. True when something was removed."""
        limit = now - timedelta(hours=hours)
        kept = {
            room: recent
            for room, entries in self.data.items()
            if (recent := [e for e in entries if datetime.fromisoformat(e["at"]) > limit])
        }
        changed = kept != self.data
        self.data = kept
        return changed

    def prompt(self, room: str, now: datetime) -> str:
        """Text for the system prompt; empty when there is nothing to tell."""
        blocks: list[str] = []
        size = 0
        for entry in reversed(self.data.get(room, [])):
            at = datetime.fromisoformat(entry["at"]).astimezone(now.tzinfo)
            days = (now.date() - at.date()).days
            day = {0: "Today", 1: "Yesterday"}.get(days, at.strftime("%A"))
            lines = [f"[{day} {at:%H:%M}, {_age(now - at)}]"]
            lines += [f"{'User' if r == 'user' else 'You'}: {t}" for r, t in entry["turns"]]
            block = "\n".join(lines)
            size += len(block)
            if size > MAX_CHARS:
                break
            blocks.append(block)
        return "\n".join([INTRO, *reversed(blocks)]) if blocks else ""
