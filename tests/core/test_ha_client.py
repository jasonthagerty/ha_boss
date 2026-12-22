"""Tests for Home Assistant API client."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import ClientError

from ha_boss.core.config import Config, HomeAssistantConfig
from ha_boss.core.exceptions import (
    HomeAssistantAPIError,
    HomeAssistantAuthError,
    HomeAssistantConnectionError,
)
from ha_boss.core.ha_client import HomeAssistantClient, create_ha_client


@pytest.fixture
def mock_config():
    """Create mock configuration."""
    return Config(
        home_assistant=HomeAssistantConfig(
            url="http://homeassistant.local:8123",
            token="test_token",
        )
    )


@pytest.fixture
def client(mock_config):
    """Create HA client instance."""
    return HomeAssistantClient(mock_config)


@pytest.mark.asyncio
async def test_client_init(mock_config):
    """Test client initialization."""
    client = HomeAssistantClient(mock_config)
    assert client.base_url == "http://homeassistant.local:8123"
    assert client.token == "test_token"
    assert client._session is None


@pytest.mark.asyncio
async def test_ensure_session(client):
    """Test session creation."""
    await client._ensure_session()
    assert client._session is not None
    assert not client._session.closed


@pytest.mark.asyncio
async def test_close_session(client):
    """Test session cleanup."""
    await client._ensure_session()
    assert client._session is not None

    await client.close()
    assert client._session is None


@pytest.mark.asyncio
async def test_context_manager(mock_config):
    """Test async context manager."""
    async with HomeAssistantClient(mock_config) as client:
        assert client._session is not None
        assert not client._session.closed

    # Session should be closed after context exit
    assert client._session is None


@pytest.mark.asyncio
async def test_check_connection_success(client):
    """Test successful connection check."""
    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.content_type = "application/json"
    mock_response.json = AsyncMock(return_value={"message": "API running."})
    mock_response.raise_for_status = MagicMock()
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock()

    with patch.object(client, "_ensure_session"):
        client._session = AsyncMock()
        client._session.request = MagicMock(return_value=mock_response)

        result = await client.check_connection()
        assert result is True


@pytest.mark.asyncio
async def test_auth_error(client):
    """Test authentication error handling."""
    mock_response = AsyncMock()
    mock_response.status = 401
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=None)

    await client._ensure_session()
    client._session.request = MagicMock(return_value=mock_response)

    with pytest.raises(HomeAssistantAuthError) as exc_info:
        await client.check_connection()

    assert "Authentication failed" in str(exc_info.value)

    await client.close()


@pytest.mark.asyncio
async def test_not_found_error(client):
    """Test 404 error handling."""
    mock_response = AsyncMock()
    mock_response.status = 404
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=None)

    await client._ensure_session()
    client._session.request = MagicMock(return_value=mock_response)

    with pytest.raises(HomeAssistantAPIError) as exc_info:
        await client._request("GET", "/api/nonexistent")

    assert "not found" in str(exc_info.value)

    await client.close()


@pytest.mark.asyncio
async def test_get_states(client):
    """Test getting all entity states."""
    mock_states = [
        {"entity_id": "sensor.temperature", "state": "20.5"},
        {"entity_id": "light.living_room", "state": "on"},
    ]

    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.content_type = "application/json"
    mock_response.json = AsyncMock(return_value=mock_states)
    mock_response.raise_for_status = MagicMock()
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock()

    with patch.object(client, "_ensure_session"):
        client._session = AsyncMock()
        client._session.request = MagicMock(return_value=mock_response)

        states = await client.get_states()
        assert len(states) == 2
        assert states[0]["entity_id"] == "sensor.temperature"


@pytest.mark.asyncio
async def test_get_state(client):
    """Test getting specific entity state."""
    mock_state = {
        "entity_id": "sensor.temperature",
        "state": "20.5",
        "attributes": {"unit_of_measurement": "°C"},
    }

    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.content_type = "application/json"
    mock_response.json = AsyncMock(return_value=mock_state)
    mock_response.raise_for_status = MagicMock()
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock()

    with patch.object(client, "_ensure_session"):
        client._session = AsyncMock()
        client._session.request = MagicMock(return_value=mock_response)

        state = await client.get_state("sensor.temperature")
        assert state["entity_id"] == "sensor.temperature"
        assert state["state"] == "20.5"


@pytest.mark.asyncio
async def test_call_service(client):
    """Test calling a service."""
    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.content_type = "application/json"
    mock_response.json = AsyncMock(return_value=[])
    mock_response.raise_for_status = MagicMock()
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock()

    with patch.object(client, "_ensure_session"):
        client._session = AsyncMock()
        client._session.request = MagicMock(return_value=mock_response)

        await client.call_service("light", "turn_on", {"entity_id": "light.living_room"})

        # Verify the request was made to correct endpoint
        call_args = client._session.request.call_args
        assert "/api/services/light/turn_on" in str(call_args)


@pytest.mark.asyncio
async def test_create_persistent_notification(client):
    """Test creating notification."""
    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.content_type = "application/json"
    mock_response.json = AsyncMock(return_value=[])
    mock_response.raise_for_status = MagicMock()
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock()

    with patch.object(client, "_ensure_session"):
        client._session = AsyncMock()
        client._session.request = MagicMock(return_value=mock_response)

        await client.create_persistent_notification(
            "Test message", title="Test Title", notification_id="test_id"
        )

        # Verify correct endpoint
        call_args = client._session.request.call_args
        assert "/api/services/persistent_notification/create" in str(call_args)


@pytest.mark.asyncio
async def test_retry_logic(client, caplog):
    """Test exponential backoff retry logic."""
    # Mock to fail twice then succeed
    call_count = 0

    async def mock_request(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count < 3:
            raise ClientError("Connection failed")

        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.content_type = "application/json"
        mock_response.json = AsyncMock(return_value={"message": "success"})
        mock_response.raise_for_status = MagicMock()
        return mock_response

    mock_response_obj = AsyncMock()
    mock_response_obj.__aenter__ = mock_request
    mock_response_obj.__aexit__ = AsyncMock()

    with patch.object(client, "_ensure_session"):
        client._session = AsyncMock()
        client._session.request = MagicMock(return_value=mock_response_obj)

        # Should succeed after retries
        with patch("asyncio.sleep"):  # Speed up test
            result = await client._request("GET", "/api/")
            assert result["message"] == "success"
            assert call_count == 3


@pytest.mark.asyncio
async def test_retry_exhaustion(client):
    """Test retry exhaustion raises error."""
    mock_response = AsyncMock()
    mock_response.__aenter__ = AsyncMock(side_effect=ClientError("Connection failed"))
    mock_response.__aexit__ = AsyncMock()

    with patch.object(client, "_ensure_session"):
        client._session = AsyncMock()
        client._session.request = MagicMock(return_value=mock_response)

        with patch("asyncio.sleep"):  # Speed up test
            with pytest.raises(HomeAssistantConnectionError) as exc_info:
                await client._request("GET", "/api/")

            assert "Failed to connect" in str(exc_info.value)


@pytest.mark.asyncio
async def test_create_ha_client_success(mock_config):
    """Test successful client creation."""
    with patch.object(HomeAssistantClient, "check_connection", return_value=True):
        client = await create_ha_client(mock_config)
        assert client is not None
        await client.close()


@pytest.mark.asyncio
async def test_create_ha_client_failure(mock_config):
    """Test client creation with connection failure."""
    with patch.object(
        HomeAssistantClient, "check_connection", side_effect=HomeAssistantConnectionError("Failed")
    ):
        with patch.object(HomeAssistantClient, "close"):
            with pytest.raises(HomeAssistantConnectionError):
                await create_ha_client(mock_config)


def _ws_session(messages):
    """Build a mock aiohttp session whose ws_connect yields a ws replaying messages."""
    ws = AsyncMock()
    ws.receive_json = AsyncMock(side_effect=list(messages))
    ws.send_json = AsyncMock()

    cm = AsyncMock()
    cm.__aenter__ = AsyncMock(return_value=ws)
    cm.__aexit__ = AsyncMock(return_value=False)

    session = MagicMock()
    session.closed = False
    session.ws_connect = MagicMock(return_value=cm)
    return session, ws


@pytest.mark.asyncio
async def test_get_integration_manifests_ws(client):
    """manifest/list returns the command result after the auth handshake."""
    manifests = [{"domain": "hue", "iot_class": "local_push"}]
    session, ws = _ws_session(
        [
            {"type": "auth_required"},
            {"type": "auth_ok"},
            {"type": "result", "id": 1, "success": True, "result": manifests},
        ]
    )
    client._session = session

    result = await client.get_integration_manifests()
    assert result == manifests
    # The command sent was manifest/list with an id
    sent = ws.send_json.call_args_list[-1].args[0]
    assert sent["type"] == "manifest/list"
    assert "id" in sent


@pytest.mark.asyncio
async def test_get_entity_registry_ws(client):
    """config/entity_registry/list returns its result."""
    registry = [{"entity_id": "light.kitchen", "platform": "hue"}]
    session, _ = _ws_session(
        [
            {"type": "auth_required"},
            {"type": "auth_ok"},
            {"type": "result", "id": 1, "success": True, "result": registry},
        ]
    )
    client._session = session

    result = await client.get_entity_registry()
    assert result == registry


@pytest.mark.asyncio
async def test_ws_command_auth_invalid_raises(client):
    """auth_invalid during handshake raises HomeAssistantAuthError."""
    session, _ = _ws_session(
        [
            {"type": "auth_required"},
            {"type": "auth_invalid", "message": "bad token"},
        ]
    )
    client._session = session

    with pytest.raises(HomeAssistantAuthError):
        await client.get_integration_manifests()


@pytest.mark.asyncio
async def test_ws_command_unsuccessful_result_raises(client):
    """A result with success=false raises HomeAssistantAPIError."""
    session, _ = _ws_session(
        [
            {"type": "auth_required"},
            {"type": "auth_ok"},
            {"type": "result", "id": 1, "success": False, "error": {"code": "x"}},
        ]
    )
    client._session = session

    with pytest.raises(HomeAssistantAPIError):
        await client.get_entity_registry()


@pytest.mark.asyncio
async def test_get_repair_issues_and_translations(client) -> None:
    with patch.object(client, "_ws_command", new=AsyncMock()) as ws_command:
        ws_command.return_value = {"issues": [{"domain": "hue", "issue_id": "x"}]}
        assert await client.get_repair_issues() == [{"domain": "hue", "issue_id": "x"}]
        ws_command.assert_awaited_with({"type": "repairs/list_issues"})

        ws_command.return_value = {"resources": {"component.hue.issues.x.title": "X"}}
        assert await client.get_translations("issues", ["hue"]) == {
            "component.hue.issues.x.title": "X"
        }
        ws_command.assert_awaited_with(
            {
                "type": "frontend/get_translations",
                "language": "en",
                "category": "issues",
                "integration": ["hue"],
            }
        )
