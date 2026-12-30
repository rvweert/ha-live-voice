"""Pick one satellite when several in the same room hear the wake word.

Each device reports how loud the wake word was. A device that connects while
another in its room already has a session yields at once; otherwise it waits
a short window for other contenders and the loudest one wins.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import time

# How long a contender waits for other devices in its room to report.
WINDOW = 0.35


@dataclass
class _Contender:
    device_id: str
    level: float
    since: float = field(default_factory=time.monotonic)


class Arbiter:
    """One per Home Assistant instance; keyed by area."""

    def __init__(self) -> None:
        self._pending: dict[str, list[_Contender]] = {}
        self._active: dict[str, str] = {}  # area -> device with a session

    async def claim(self, area: str, device_id: str, level: float) -> bool:
        """Return True when this device may start a session in the area."""
        if area in self._active:
            return False
        me = _Contender(device_id, level)
        pending = self._pending.setdefault(area, [])
        pending.append(me)
        try:
            await asyncio.sleep(WINDOW)
            if area in self._active:
                return False
            for other in pending:
                if other is me:
                    continue
                if other.level > me.level or (
                    other.level == me.level and other.since < me.since
                ):
                    return False
            self._active[area] = device_id
            return True
        finally:
            pending.remove(me)
            if not pending:
                self._pending.pop(area, None)

    def release(self, area: str, device_id: str) -> None:
        if self._active.get(area) == device_id:
            del self._active[area]
