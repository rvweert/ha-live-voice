"""The loudest satellite in a room wins; a running session blocks the room."""

import asyncio

from custom_components.live_voice import arbiter
from custom_components.live_voice.arbiter import Arbiter


async def test_loudest_wins_and_room_stays_claimed(monkeypatch) -> None:
    monkeypatch.setattr(arbiter, "WINDOW", 0.05)
    judge = Arbiter()

    async def late_loud():
        await asyncio.sleep(0.02)
        return await judge.claim("kitchen", "loud", 300)

    quiet, loud = await asyncio.gather(judge.claim("kitchen", "quiet", 100), late_loud())
    assert (quiet, loud) == (False, True)

    # While "loud" has its session, a new wake word in the room is refused at once.
    assert await judge.claim("kitchen", "quiet", 500) is False
    # Other rooms are independent.
    assert await judge.claim("bedroom", "other", 10) is True

    judge.release("kitchen", "loud")
    assert await judge.claim("kitchen", "quiet", 100) is True


async def test_single_device_wins_and_ties_go_to_the_first(monkeypatch) -> None:
    monkeypatch.setattr(arbiter, "WINDOW", 0.05)
    judge = Arbiter()
    assert await judge.claim("hall", "a", 0) is True
    judge.release("hall", "a")

    async def second():
        await asyncio.sleep(0.01)
        return await judge.claim("hall", "b", 200)

    first, later = await asyncio.gather(judge.claim("hall", "a", 200), second())
    assert (first, later) == (True, False)
