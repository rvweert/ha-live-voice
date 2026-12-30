import pytest


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations, socket_enabled):
    """Load custom_components/live_voice and allow the local fake Live server."""
    yield


@pytest.fixture
def expected_lingering_timers() -> bool:
    """aiohttp re-arms one heartbeat timer while a WebSocket is closing.

    It fires once on the closed socket and does nothing; allow it.
    """
    return True
