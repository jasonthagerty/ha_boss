"""Tests for Home Assistant WebSocket client."""

import asyncio
import json
from datetime import UTC, timedelta
from datetime import datetime as real_dt
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ha_boss.core.config import Config, HomeAssistantConfig
from ha_boss.core.exceptions import (
    HomeAssistantAuthError,
    HomeAssistantConnectionError,
)
from ha_boss.monitoring.websocket_client import (
    WebSocketClient,
    create_websocket_client,
)


def _discard_task(coro: Any, *args: Any, **kwargs: Any) -> MagicMock:
    """Stand-in for asyncio.create_task that never schedules the coroutine.

    Closes it so it isn't reported as "never awaited".
    """
    coro.close()
    return MagicMock()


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
def ws_client(mock_config):
    """Create WebSocket client instance."""
    return WebSocketClient(mock_config)


@pytest.mark.asyncio
async def test_ws_client_init(mock_config):
    """Test WebSocket client initialization."""
    client = WebSocketClient(mock_config)
    assert client.ws_url == "ws://homeassistant.local:8123/api/websocket"
    assert client.token == "test_token"
    assert client._ws is None
    assert not client._running


@pytest.mark.asyncio
async def test_https_to_wss_conversion(mock_config):
    """Test HTTPS URL converts to WSS."""
    mock_config.home_assistant.url = "https://homeassistant.local:8123"
    client = WebSocketClient(mock_config)
    assert client.ws_url == "wss://homeassistant.local:8123/api/websocket"


@pytest.mark.asyncio
async def test_connect_success(ws_client):
    """Test successful WebSocket connection and authentication."""
    mock_ws = AsyncMock()

    # Mock the authentication flow
    async def mock_recv():
        if not hasattr(mock_recv, "call_count"):
            mock_recv.call_count = 0
        mock_recv.call_count += 1
        if mock_recv.call_count == 1:
            return json.dumps({"type": "auth_required"})
        elif mock_recv.call_count == 2:
            return json.dumps({"type": "auth_ok", "ha_version": "2024.1.0"})

    mock_ws.recv = mock_recv
    mock_ws.send = AsyncMock()

    with patch("websockets.connect", new=AsyncMock(return_value=mock_ws)):
        await ws_client.connect()

        assert ws_client._ws is not None
        # Verify auth message was sent
        calls = mock_ws.send.call_args_list
        assert len(calls) == 1
        auth_msg = json.loads(calls[0][0][0])
        assert auth_msg["type"] == "auth"
        assert auth_msg["access_token"] == "test_token"


@pytest.mark.asyncio
async def test_connect_auth_invalid(ws_client):
    """Test connection with invalid authentication."""
    mock_ws = AsyncMock()

    # Mock failed authentication
    async def mock_recv():
        if not hasattr(mock_recv, "call_count"):
            mock_recv.call_count = 0
        mock_recv.call_count += 1
        if mock_recv.call_count == 1:
            return json.dumps({"type": "auth_required"})
        elif mock_recv.call_count == 2:
            return json.dumps({"type": "auth_invalid", "message": "Invalid token"})

    mock_ws.recv = mock_recv
    mock_ws.send = AsyncMock()

    with patch("websockets.connect", new=AsyncMock(return_value=mock_ws)):
        with pytest.raises(HomeAssistantAuthError) as exc_info:
            await ws_client.connect()

        assert "Authentication failed" in str(exc_info.value)


@pytest.mark.asyncio
async def test_connect_unexpected_message(ws_client):
    """Test connection with unexpected message."""
    mock_ws = AsyncMock()

    # Mock unexpected message instead of auth_required
    async def mock_recv():
        return json.dumps({"type": "unexpected_type"})

    mock_ws.recv = mock_recv

    with patch("websockets.connect", new=AsyncMock(return_value=mock_ws)):
        with pytest.raises(HomeAssistantConnectionError) as exc_info:
            await ws_client.connect()

        assert "Expected auth_required" in str(exc_info.value)


@pytest.mark.asyncio
async def test_subscribe_events(ws_client):
    """Test subscribing to events."""
    mock_ws = AsyncMock()
    ws_client._ws = mock_ws

    # Mock subscription success
    mock_ws.recv = AsyncMock(return_value=json.dumps({"id": 1, "success": True, "type": "result"}))
    mock_ws.send = AsyncMock()

    await ws_client.subscribe_events("state_changed")

    # Verify subscription message
    calls = mock_ws.send.call_args_list
    assert len(calls) == 1
    sub_msg = json.loads(calls[0][0][0])
    assert sub_msg["type"] == "subscribe_events"
    assert sub_msg["event_type"] == "state_changed"


@pytest.mark.asyncio
async def test_subscribe_events_not_connected(ws_client):
    """Test subscribing when not connected."""
    with pytest.raises(HomeAssistantConnectionError) as exc_info:
        await ws_client.subscribe_events()

    assert "Not connected" in str(exc_info.value)


@pytest.mark.asyncio
async def test_subscribe_events_failure(ws_client):
    """Test subscription failure."""
    mock_ws = AsyncMock()
    ws_client._ws = mock_ws

    # Mock subscription failure
    mock_ws.recv = AsyncMock(
        return_value=json.dumps(
            {"id": 1, "type": "result", "success": False, "error": "Unknown event type"}
        )
    )
    mock_ws.send = AsyncMock()

    with pytest.raises(HomeAssistantConnectionError) as exc_info:
        await ws_client.subscribe_events("invalid_event")

    assert "Failed to subscribe" in str(exc_info.value)


@pytest.mark.asyncio
async def test_subscribe_events_skips_racing_event(ws_client):
    """A racing event before the subscription result must not break subscription.

    HA delivers events for an already-active subscription with that subscription's
    id; such a message can arrive before this subscribe's own result.
    """
    mock_ws = AsyncMock()
    ws_client._ws = mock_ws
    handled: list = []
    ws_client.on_state_changed = AsyncMock(side_effect=lambda data: handled.append(data))

    # First recv: a state_changed event from a prior subscription (id=1).
    # Second recv: our actual subscription result (id=2, the second _next_id()).
    racing_event = {
        "id": 1,
        "type": "event",
        "event": {"event_type": "state_changed", "data": {"entity_id": "sensor.x"}},
    }
    our_result = {"id": 2, "type": "result", "success": True}
    responses = [json.dumps(racing_event), json.dumps(our_result)]
    mock_ws.recv = AsyncMock(side_effect=responses)
    mock_ws.send = AsyncMock()

    ws_client._next_id()  # consume id 1 (as if state_changed was subscribed first)
    await ws_client.subscribe_events("call_service")  # uses id 2

    # The racing event was dispatched, not mistaken for the result.
    assert handled == [{"entity_id": "sensor.x"}]


@pytest.mark.asyncio
async def test_handle_state_changed_event(ws_client):
    """Test handling state_changed event."""
    callback_data = None

    async def on_state_changed(data):
        nonlocal callback_data
        callback_data = data

    ws_client.on_state_changed = on_state_changed

    event_message = {
        "type": "event",
        "event": {
            "event_type": "state_changed",
            "data": {
                "entity_id": "sensor.temperature",
                "new_state": {"state": "20.5"},
                "old_state": {"state": "20.0"},
            },
        },
    }

    await ws_client._handle_message(event_message)

    assert callback_data is not None
    assert callback_data["entity_id"] == "sensor.temperature"


@pytest.mark.asyncio
async def test_handle_notification_action_event(ws_client):
    """mobile_app_notification_action events route to on_notification_action."""
    received = None

    async def on_action(data):
        nonlocal received
        received = data

    ws_client.on_notification_action = on_action

    event_message = {
        "type": "event",
        "event": {
            "event_type": "mobile_app_notification_action",
            "data": {"action": "HABOSS_ACK::haboss_issue_detected_sensor_x"},
        },
    }

    await ws_client._handle_message(event_message)

    assert received is not None
    assert received["action"] == "HABOSS_ACK::haboss_issue_detected_sensor_x"


@pytest.mark.asyncio
async def test_handle_pong_message(ws_client):
    """Test handling pong message."""
    # Pong messages should be silently ignored
    pong_message = {"type": "pong", "id": 1}
    await ws_client._handle_message(pong_message)
    # Should not raise any errors


@pytest.mark.asyncio
async def test_ping(ws_client):
    """Test ping functionality."""
    mock_ws = AsyncMock()
    ws_client._ws = mock_ws

    # Mock pong response
    mock_ws.send = AsyncMock()
    mock_ws.recv = AsyncMock(return_value=json.dumps({"type": "pong", "id": 1}))

    result = await ws_client.ping()
    assert result is True

    # Verify ping was sent
    calls = mock_ws.send.call_args_list
    ping_msg = json.loads(calls[0][0][0])
    assert ping_msg["type"] == "ping"


@pytest.mark.asyncio
async def test_ping_timeout(ws_client):
    """Test ping timeout."""
    mock_ws = AsyncMock()
    ws_client._ws = mock_ws

    # Mock timeout
    mock_ws.send = AsyncMock()
    mock_ws.recv = AsyncMock(side_effect=TimeoutError())

    result = await ws_client.ping()
    assert result is False


@pytest.mark.asyncio
async def test_ping_not_connected(ws_client):
    """Test ping when not connected."""
    result = await ws_client.ping()
    assert result is False


@pytest.mark.asyncio
async def test_stop(ws_client):
    """Test stopping WebSocket client."""
    mock_ws = AsyncMock()
    ws_client._ws = mock_ws
    ws_client._running = True

    await ws_client.stop()

    assert not ws_client._running
    assert ws_client._ws is None
    mock_ws.close.assert_called_once()


@pytest.mark.asyncio
async def test_reconnect_logic(ws_client):
    """Test reconnection with exponential backoff."""
    ws_client._running = True

    # Mock successful reconnection on second attempt
    attempt_count = 0

    async def mock_connect():
        nonlocal attempt_count
        attempt_count += 1
        if attempt_count < 2:
            raise HomeAssistantConnectionError("Connection failed")

    ws_client.connect = mock_connect
    ws_client.subscribe_events = AsyncMock()

    with patch("asyncio.sleep"):  # Speed up test
        with patch(
            "asyncio.create_task", side_effect=_discard_task
        ):  # Don't actually start listen loop
            await ws_client._reconnect()

    assert attempt_count == 2


@pytest.mark.asyncio
async def test_reconnect_runs_indefinitely(ws_client):
    """Reconnect loop runs until _running is cleared externally, not a retry cap."""
    ws_client._running = True
    attempt_count = [0]

    async def fail_then_stop():
        attempt_count[0] += 1
        if attempt_count[0] >= 5:
            ws_client._running = False
        raise HomeAssistantConnectionError("Failed")

    ws_client.connect = fail_then_stop
    ws_client.subscribe_events = AsyncMock()

    with patch("asyncio.sleep"):
        await ws_client._reconnect()

    # Loop ran until we explicitly stopped it — did not self-terminate
    assert attempt_count[0] == 5
    assert not ws_client._running


@pytest.mark.asyncio
async def test_reconnect_fires_connection_lost_callback(ws_client):
    """on_connect_lost fires exactly once after reconnect_notify_after_seconds elapses."""
    ws_client._running = True
    ws_client.config.websocket.reconnect_notify_after_seconds = 60

    lost_calls: list[int] = []

    async def on_lost() -> None:
        lost_calls.append(1)

    ws_client.on_connect_lost = on_lost

    attempt_n = [0]

    async def fail_then_stop() -> None:
        attempt_n[0] += 1
        if attempt_n[0] >= 3:
            ws_client._running = False
        raise HomeAssistantConnectionError("oops")

    ws_client.connect = fail_then_stop
    ws_client.subscribe_events = AsyncMock()

    t0 = real_dt(2024, 1, 1, 0, 0, 0, tzinfo=UTC)
    call_idx = [0]

    def fake_now(tz=None) -> real_dt:
        call_idx[0] += 1
        if call_idx[0] == 1:
            return t0  # _reconnect_started_at assignment
        # subsequent calls: always past the 60s threshold
        return t0 + timedelta(seconds=90 * call_idx[0])

    with patch("ha_boss.monitoring.websocket_client.datetime") as mock_dt:
        mock_dt.now.side_effect = fake_now
        with patch("asyncio.sleep"):
            await ws_client._reconnect()

    assert lost_calls == [1], "on_connect_lost should fire exactly once"


@pytest.mark.asyncio
async def test_create_websocket_client_success(mock_config):
    """Test successful client creation."""
    mock_ws = AsyncMock()

    # Mock the authentication and subscription flow
    async def mock_recv():
        if not hasattr(mock_recv, "call_count"):
            mock_recv.call_count = 0
        mock_recv.call_count += 1
        if mock_recv.call_count == 1:
            return json.dumps({"type": "auth_required"})
        elif mock_recv.call_count == 2:
            return json.dumps({"type": "auth_ok", "ha_version": "2024.1.0"})
        elif mock_recv.call_count == 3:
            return json.dumps({"id": 1, "success": True, "type": "result"})

    mock_ws.recv = mock_recv
    mock_ws.send = AsyncMock()
    mock_ws.close = AsyncMock()

    with patch("websockets.connect", new=AsyncMock(return_value=mock_ws)):
        with patch("asyncio.create_task", side_effect=_discard_task):  # Don't start listen loop
            client = await create_websocket_client(mock_config)
            assert client is not None
            assert client._running

            await client.stop()


@pytest.mark.asyncio
async def test_create_websocket_client_failure(mock_config):
    """Test client creation with connection failure."""
    with patch("websockets.connect", side_effect=Exception("Connection failed")):
        with pytest.raises(HomeAssistantConnectionError):
            await create_websocket_client(mock_config)


@pytest.mark.asyncio
async def test_callback_error_handling(ws_client):
    """Test that errors in callbacks don't crash the client."""

    async def failing_callback(data):
        raise ValueError("Callback error")

    ws_client.on_state_changed = failing_callback

    event_message = {
        "type": "event",
        "event": {
            "event_type": "state_changed",
            "data": {"entity_id": "sensor.test"},
        },
    }

    # Should not raise, just log
    await ws_client._handle_message(event_message)


class _FakeSocket:
    """Async-iterable stand-in for a websockets connection.

    Yields the queued messages, then either ends iteration (a clean close, which
    the websockets iterator does NOT raise on) or raises the supplied error.
    """

    def __init__(self, messages=None, raises=None, close_code=None):
        self._messages = list(messages or [])
        self._raises = raises
        self.close_code = close_code
        self.sent: list[str] = []
        self.closed_calls = 0

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        for message in self._messages:
            yield message
        if self._raises is not None:
            raise self._raises

    async def send(self, message):
        self.sent.append(message)

    async def close(self):
        self.closed_calls += 1


@pytest.mark.asyncio
async def test_listen_loop_reconnects_on_clean_close(ws_client):
    """A normal server-side close ends iteration without raising — still reconnect.

    Regression: HA closes the socket cleanly when it restarts for an upgrade.
    The websockets iterator swallows ConnectionClosedOK, so the old
    `except WebSocketException` never fired and the client sat dead for days.
    """
    ws_client._running = True
    ws_client._ws = _FakeSocket(messages=[])

    with patch.object(ws_client, "_reconnect", new=AsyncMock()) as mock_reconnect:
        await ws_client._listen_loop()
        assert ws_client._reconnect_task is not None
        await ws_client._reconnect_task

    mock_reconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_listen_loop_reconnects_on_non_websocket_error(ws_client):
    """A non-WebSocketException (e.g. OSError) also means the stream is dead."""
    ws_client._running = True
    ws_client._ws = _FakeSocket(raises=OSError("connection reset"))

    with patch.object(ws_client, "_reconnect", new=AsyncMock()) as mock_reconnect:
        await ws_client._listen_loop()
        assert ws_client._reconnect_task is not None
        await ws_client._reconnect_task

    mock_reconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_listen_loop_no_reconnect_after_stop(ws_client):
    """A deliberate stop must not trigger a reconnect."""
    ws_client._running = False
    ws_client._ws = _FakeSocket(messages=[])

    with patch.object(ws_client, "_reconnect", new=AsyncMock()) as mock_reconnect:
        await ws_client._listen_loop()

    mock_reconnect.assert_not_awaited()
    assert ws_client._reconnect_task is None


@pytest.mark.asyncio
async def test_schedule_reconnect_is_idempotent(ws_client):
    """A second trigger while a reconnect is in flight does not start another."""
    ws_client._running = True

    async def _never():
        await asyncio.sleep(3600)

    with patch.object(ws_client, "_reconnect", new=_never):
        ws_client._schedule_reconnect("first")
        first_task = ws_client._reconnect_task
        ws_client._schedule_reconnect("second")
        assert ws_client._reconnect_task is first_task

        first_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first_task


@pytest.mark.asyncio
async def test_handle_message_refreshes_liveness(ws_client):
    """Any inbound message — including a pong — proves the stream is alive."""
    assert ws_client.seconds_since_last_message() is None

    await ws_client._handle_message({"type": "pong", "id": 1})

    silent_for = ws_client.seconds_since_last_message()
    assert silent_for is not None and silent_for < 5


@pytest.mark.asyncio
async def test_send_ping_does_not_consume_replies(ws_client):
    """send_ping writes a ping without calling recv(), so the listen loop is safe."""
    fake = _FakeSocket()
    ws_client._ws = fake

    assert await ws_client.send_ping() is True
    assert json.loads(fake.sent[0])["type"] == "ping"


@pytest.mark.asyncio
async def test_send_ping_returns_false_when_disconnected(ws_client):
    """No socket means no ping."""
    ws_client._ws = None
    assert await ws_client.send_ping() is False


@pytest.mark.asyncio
async def test_force_reconnect_closes_socket_and_reconnects(ws_client):
    """The watchdog's teardown path closes the socket and schedules a reconnect."""
    ws_client._running = True
    fake = _FakeSocket()
    ws_client._ws = fake

    with patch.object(ws_client, "_reconnect", new=AsyncMock()) as mock_reconnect:
        await ws_client.force_reconnect("event stream stale")
        assert ws_client._reconnect_task is not None
        await ws_client._reconnect_task

    assert fake.closed_calls == 1
    assert ws_client._ws is None
    mock_reconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_is_connected_false_for_closed_modern_socket(ws_client):
    """Modern websockets exposes close_code instead of .closed.

    Regression: the old implementation read only .closed, hit AttributeError,
    and fell through to "assume connected" — reporting a dead socket as healthy.
    """
    ws_client._running = True
    ws_client._ws = _FakeSocket(close_code=1000)

    assert ws_client.is_connected() is False


@pytest.mark.asyncio
async def test_is_connected_true_for_open_modern_socket(ws_client):
    """close_code is None while the connection is open."""
    ws_client._running = True
    ws_client._ws = _FakeSocket(close_code=None)

    assert ws_client.is_connected() is True


@pytest.mark.asyncio
async def test_is_connected_false_while_reconnecting(ws_client):
    """An in-flight reconnect means the stream is down regardless of the socket."""
    ws_client._running = True
    ws_client._ws = _FakeSocket(close_code=None)

    async def _never():
        await asyncio.sleep(3600)

    task = asyncio.create_task(_never())
    ws_client._reconnect_task = task
    try:
        assert ws_client.is_connected() is False
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_reload_refresh_deferred_logs_no_error(mock_config, caplog):
    """HA not RUNNING yet: the reload-triggered refresh is quietly deferred."""
    from ha_boss.core.exceptions import HomeAssistantNotReadyError

    discovery = MagicMock()
    discovery.discover_and_refresh = AsyncMock(
        side_effect=HomeAssistantNotReadyError("Home Assistant is not running yet")
    )
    client = WebSocketClient(mock_config, entity_discovery=discovery)

    with caplog.at_level("DEBUG"):
        await client._handle_service_call({"domain": "automation", "service": "reload"})
        assert client._refresh_task is not None
        await client._refresh_task

    discovery.discover_and_refresh.assert_awaited_once_with(
        trigger_type="event", trigger_source="automation_reload"
    )
    assert not [r for r in caplog.records if r.levelname == "ERROR" or r.exc_info]


@pytest.mark.asyncio
async def test_reload_refresh_failure_logged_as_error(mock_config, caplog):
    discovery = MagicMock()
    discovery.discover_and_refresh = AsyncMock(side_effect=RuntimeError("boom"))
    client = WebSocketClient(mock_config, entity_discovery=discovery)

    await client._handle_service_call({"domain": "script", "service": "reload"})
    assert client._refresh_task is not None
    await client._refresh_task

    assert "Discovery refresh failed after script reload: boom" in caplog.text


@pytest.mark.asyncio
async def test_stop_cancels_listen_loop_and_in_flight_handler(mock_config):
    """stop() ends the listen loop, including a handler still running for an event.

    Regression: the listen task was untracked, so an event (or a reload-triggered
    discovery refresh) still being handled at shutdown carried on into components
    the service had already stopped.
    """
    entered = asyncio.Event()
    cancelled: list[bool] = []

    async def slow_handler(_data: dict[str, Any]) -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    client = WebSocketClient(mock_config, on_state_changed=slow_handler)
    event = {"type": "event", "event": {"event_type": "state_changed", "data": {}}}
    client._ws = _FakeSocket(messages=[json.dumps(event)])

    with (
        patch.object(client, "connect", new=AsyncMock()),
        patch.object(client, "_resubscribe", new=AsyncMock()),
        patch.object(client, "_reconnect", new=AsyncMock()) as mock_reconnect,
    ):
        await client.start()
        await asyncio.wait_for(entered.wait(), timeout=1)

        await client.stop()

    assert cancelled == [True]
    mock_reconnect.assert_not_awaited()


def _blocking_discovery() -> tuple[MagicMock, asyncio.Event, list[str]]:
    """Discovery whose refreshes block until the returned event is set.

    Returns:
        (discovery mock, release event, trigger_source of each refresh started)
    """
    release = asyncio.Event()
    sources: list[str] = []

    async def refresh(trigger_type: str, trigger_source: str) -> dict[str, int]:
        sources.append(trigger_source)
        await release.wait()
        return {}

    discovery = MagicMock()
    discovery.discover_and_refresh = AsyncMock(side_effect=refresh)
    return discovery, release, sources


_AUTOMATION_RELOAD = {
    "type": "event",
    "event": {
        "event_type": "call_service",
        "data": {"domain": "automation", "service": "reload"},
    },
}


@pytest.mark.asyncio
async def test_reload_refresh_does_not_block_event_handling(mock_config):
    """A reload-triggered refresh runs beside the listen loop, not inside it.

    Regression: the refresh (~10 s of REST calls in production) ran inline, so no
    state_changed event was handled until it finished.
    """
    discovery, release, sources = _blocking_discovery()
    on_state_changed = AsyncMock()
    client = WebSocketClient(
        mock_config, entity_discovery=discovery, on_state_changed=on_state_changed
    )
    state_event = {"type": "event", "event": {"event_type": "state_changed", "data": {"x": 1}}}

    await asyncio.wait_for(client._handle_message(_AUTOMATION_RELOAD), timeout=1)
    await asyncio.wait_for(client._handle_message(state_event), timeout=1)
    await asyncio.sleep(0)

    on_state_changed.assert_awaited_once_with({"x": 1})
    assert sources == ["automation_reload"]  # started, still running
    release.set()
    assert client._refresh_task is not None
    await client._refresh_task


@pytest.mark.asyncio
async def test_reload_burst_coalesces_into_one_follow_up(mock_config):
    """Reloads arriving while a refresh runs trigger exactly one more refresh."""
    discovery, release, sources = _blocking_discovery()
    client = WebSocketClient(mock_config, entity_discovery=discovery)

    reload = {"domain": "automation", "service": "reload"}
    await asyncio.wait_for(client._handle_service_call(reload), timeout=1)
    await asyncio.sleep(0)  # first refresh starts and blocks
    for domain in ("script", "automation", "scene", "script"):
        await client._handle_service_call({"domain": domain, "service": "reload"})
    release.set()
    assert client._refresh_task is not None
    await client._refresh_task

    assert sources == ["automation_reload", "automation+scene+script_reload"]


@pytest.mark.asyncio
async def test_stop_cancels_reload_refresh(mock_config):
    """A reload-triggered refresh in flight is cancelled (and awaited) by stop()."""
    discovery, _release, sources = _blocking_discovery()
    client = WebSocketClient(mock_config, entity_discovery=discovery)

    reload = {"domain": "scene", "service": "reload"}
    await asyncio.wait_for(client._handle_service_call(reload), timeout=1)
    await asyncio.sleep(0)
    task = client._refresh_task
    assert task is not None and sources == ["scene_reload"]
    # A reload queued behind it must not run after stop() either
    await client._handle_service_call({"domain": "automation", "service": "reload"})

    await client.stop()

    assert task.cancelled()
    assert client._refresh_task is None
    await asyncio.sleep(0)
    assert sources == ["scene_reload"]


@pytest.mark.asyncio
async def test_stop_propagates_its_own_cancellation(mock_config):
    """stop() swallows the cancelled task's CancelledError, not one aimed at its caller."""
    release = asyncio.Event()

    async def slow_to_die() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await release.wait()  # still cleaning up when the caller is cancelled
            raise

    client = WebSocketClient(mock_config)
    client._listen_task = asyncio.create_task(slow_to_die())
    await asyncio.sleep(0)

    stopper = asyncio.create_task(client.stop())
    await asyncio.sleep(0)  # stop() is now waiting for the listen task
    stopper.cancel()
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(stopper, return_exceptions=True)

    assert stopper.cancelled()


@pytest.mark.asyncio
async def test_subscription_event_before_result_reaches_handler(ws_client):
    """config_entries/flow/subscribe sends its snapshot event before its result."""
    mock_ws = AsyncMock()
    ws_client._ws = mock_ws
    received: list = []
    snapshot = [{"type": None, "flow_id": "f1", "flow": {"context": {"source": "reauth"}}}]
    mock_ws.recv = AsyncMock(
        side_effect=[
            json.dumps({"id": 1, "type": "event", "event": snapshot}),
            json.dumps({"id": 1, "type": "result", "success": True}),
        ]
    )
    mock_ws.send = AsyncMock()

    await ws_client._subscribe({"type": "config_entries/flow/subscribe"}, received.append)

    assert json.loads(mock_ws.send.call_args.args[0]) == {
        "id": 1,
        "type": "config_entries/flow/subscribe",
    }
    assert received == [snapshot]

    # Later events for the same subscription go to the same handler
    change = [{"type": "removed", "flow_id": "f1"}]
    await ws_client._handle_message({"id": 1, "type": "event", "event": change})
    assert received == [snapshot, change]


@pytest.mark.asyncio
async def test_refused_config_entry_subscription_does_not_break_resubscribe(mock_config, caplog):
    """A non-admin token can't use config_entries/*; state monitoring carries on."""
    entries: list = []
    unavailable = MagicMock()
    client = WebSocketClient(
        mock_config,
        on_config_entries=entries.append,
        on_config_flows=entries.append,
        on_config_entries_unavailable=unavailable,
    )
    mock_ws = AsyncMock()
    client._ws = mock_ws
    mock_ws.send = AsyncMock()
    mock_ws.recv = AsyncMock(
        side_effect=[
            json.dumps({"id": 1, "type": "result", "success": True}),  # state_changed
            json.dumps(
                {"id": 2, "type": "result", "success": False, "error": {"code": "unauthorized"}}
            ),
        ]
    )

    await client._resubscribe()

    # The pair is abandoned at the first refusal
    sent = [json.loads(c.args[0])["type"] for c in mock_ws.send.call_args_list]
    assert sent == ["subscribe_events", "config_entries/subscribe"]
    assert client._subscription_handlers == {}
    assert "integration failure/reauth alerts are unavailable" in caplog.text
    # Told to drop state from an earlier connection; no fake snapshot is sent
    unavailable.assert_called_once_with()
    assert entries == []


@pytest.mark.asyncio
async def test_config_entry_subscriptions_skipped_without_handlers(ws_client):
    mock_ws = AsyncMock()
    ws_client._ws = mock_ws
    mock_ws.send = AsyncMock()
    mock_ws.recv = AsyncMock(return_value=json.dumps({"id": 1, "type": "result", "success": True}))

    await ws_client._resubscribe()

    sent = [json.loads(c.args[0])["type"] for c in mock_ws.send.call_args_list]
    assert sent == ["subscribe_events"]


@pytest.mark.asyncio
async def test_list_event_for_unknown_subscription_is_ignored(ws_client, caplog):
    """E.g. a late event from a socket whose subscriptions were reset by a reconnect."""
    await ws_client._handle_message({"id": 99, "type": "event", "event": [{"type": None}]})
    assert "Error" not in caplog.text


@pytest.mark.asyncio
async def test_connect_resets_subscription_handlers(ws_client):
    """Ids restart per connection; a handler from the old one must not catch new events."""
    ws_client._subscription_handlers = {7: lambda changes: None}
    mock_ws = AsyncMock()
    mock_ws.recv = AsyncMock(
        side_effect=[
            json.dumps({"type": "auth_required"}),
            json.dumps({"type": "auth_ok", "ha_version": "2026.12.2"}),
        ]
    )
    with patch(
        "ha_boss.monitoring.websocket_client.websockets.connect",
        new=AsyncMock(return_value=mock_ws),
    ):
        await ws_client.connect()
    assert ws_client._subscription_handlers == {}


@pytest.mark.asyncio
async def test_refusing_the_second_subscription_drops_the_first_too(mock_config):
    """Half the picture (entries without flows) must not keep feeding a reset monitor."""
    entries: list = []
    flows: list = []
    unavailable = MagicMock()
    client = WebSocketClient(
        mock_config,
        on_config_entries=entries.append,
        on_config_flows=flows.append,
        on_config_entries_unavailable=unavailable,
    )
    mock_ws = AsyncMock()
    client._ws = mock_ws
    mock_ws.send = AsyncMock()
    mock_ws.recv = AsyncMock(
        side_effect=[
            json.dumps({"id": 1, "type": "result", "success": True}),  # state_changed
            json.dumps({"id": 2, "type": "result", "success": True}),  # config_entries
            json.dumps({"id": 3, "type": "result", "success": False, "error": {}}),  # flows
        ]
    )

    await client._resubscribe()

    unavailable.assert_called_once_with()
    assert client._subscription_handlers == {}
    # A later entries event (id 2) no longer reaches the monitor
    await client._handle_message({"id": 2, "type": "event", "event": [{"type": "updated"}]})
    assert entries == [] and flows == []


@pytest.mark.asyncio
async def test_failed_send_does_not_leave_a_handler_behind(ws_client):
    mock_ws = AsyncMock()
    ws_client._ws = mock_ws
    mock_ws.send = AsyncMock(side_effect=OSError("connection reset"))

    with pytest.raises(OSError):
        await ws_client._subscribe({"type": "config_entries/subscribe"}, lambda changes: None)
    assert ws_client._subscription_handlers == {}


@pytest.mark.asyncio
async def test_repairs_event_prompts_the_callback(mock_config):
    updated = MagicMock()
    client = WebSocketClient(mock_config, on_repairs_updated=updated)
    await client._handle_message(
        {
            "id": 1,
            "type": "event",
            "event": {
                "event_type": "repairs_issue_registry_updated",
                "data": {"action": "create", "domain": "hue", "issue_id": "x"},
            },
        }
    )
    updated.assert_called_once_with()


@pytest.mark.asyncio
async def test_refused_repairs_subscription_does_not_break_resubscribe(mock_config, caplog):
    client = WebSocketClient(mock_config, on_repairs_updated=MagicMock())
    mock_ws = AsyncMock()
    client._ws = mock_ws
    mock_ws.send = AsyncMock()
    mock_ws.recv = AsyncMock(
        side_effect=[
            json.dumps({"id": 1, "type": "result", "success": True}),  # state_changed
            json.dumps(
                {"id": 2, "type": "result", "success": False, "error": {"code": "unauthorized"}}
            ),
        ]
    )

    await client._resubscribe()

    sent = [json.loads(c.args[0]).get("event_type") for c in mock_ws.send.call_args_list]
    assert sent == ["state_changed", "repairs_issue_registry_updated"]
    assert "repair issues are checked every 5 minutes instead" in caplog.text
