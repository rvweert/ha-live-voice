"""What is remembered between conversations, and for how long."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from custom_components.live_voice.history import MAX_CHARS, History, TurnRecorder

NOW = datetime(2026, 12, 30, 21, 0, tzinfo=timezone(timedelta(hours=1)))


def test_fragments_become_turns() -> None:
    recorder = TurnRecorder()
    for role, text in (
        ("user", "Hoe laat"),
        ("user", " is het"),
        ("assistant", "Het is"),
        ("user", "?"),  # late fragment while the reply already started
        ("assistant", " negen uur."),
    ):
        recorder.add(role, text)
    assert recorder.turns == [["user", "Hoe laat is het?"], ["assistant", "Het is negen uur."]]


def test_prompt_per_room_in_order() -> None:
    history = History()
    history.add("living", [["user", "Zet muziek op"], ["assistant", "Doe ik."]], NOW - timedelta(days=1))
    history.add("living", [["user", "Zachter"]], NOW - timedelta(minutes=5))
    history.add("kitchen", [["user", "Timer"]], NOW)
    prompt = history.prompt("living", NOW)
    assert prompt.index("[Yesterday 21:00, 1 day ago]\nUser: Zet muziek op\nYou: Doe ik.") < prompt.index(
        "[Today 20:55, 5 minutes ago]\nUser: Zachter"
    )
    assert "Timer" not in prompt
    assert history.prompt("bathroom", NOW) == ""


def test_noise_is_not_stored_and_old_is_forgotten() -> None:
    history = History()
    assert not history.add("living", [], NOW)
    assert not history.add("living", [["assistant", "Hallo"]], NOW)
    history.add("living", [["user", "oud"]], NOW - timedelta(hours=25))
    history.add("living", [["user", "nieuw"]], NOW - timedelta(hours=1))
    assert history.prune(NOW, 24)
    assert "oud" not in history.prompt("living", NOW)
    assert not history.prune(NOW, 24)
    assert history.prune(NOW, 0)
    assert history.data == {}


def test_prompt_keeps_the_newest_within_the_limit() -> None:
    history = History()
    for index in range(40):
        history.add("living", [["user", f"vraag {index} " + "x" * 250]], NOW - timedelta(minutes=40 - index))
    prompt = history.prompt("living", NOW)
    assert "vraag 39 " in prompt and "vraag 0 " not in prompt
    assert len(prompt) < MAX_CHARS + 1000
