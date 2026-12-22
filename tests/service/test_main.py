"""Tests for main service orchestration."""

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ha_boss.core.config import Config, HomeAssistantConfig
from ha_boss.core.exceptions import ConfigurationError
from ha_boss.core.types import ConfigEntryProblem, HealthIssue
from ha_boss.monitoring.state_tracker import EntityState
from ha_boss.service.main import HABossService, ServiceState


@pytest.fixture
def mock_config() -> Config:
    """Create a mock configuration for testing."""
    return Config(
        home_assistant={"url": "http://localhost:8123", "token": "test_token"},
        monitoring={
            "grace_period_seconds": 300,
            "stale_threshold_seconds": 3600,
            "snapshot_interval_seconds": 300,
        },
        healing={
            "enabled": True,
            "max_attempts": 3,
            "cooldown_seconds": 300,
            "circuit_breaker_threshold": 10,
            "circuit_breaker_reset_seconds": 3600,
        },
        notifications={"on_issue_detected": True},
        database={"path": ":memory:", "retention_days": 30},
        mode="testing",
    )


@pytest.fixture
def service(mock_config: Config) -> HABossService:
    """Create a HABossService instance for testing."""
    return HABossService(mock_config)


class TestHABossServiceInitialization:
    """Test service initialization."""

    def test_service_creation(self, service: HABossService) -> None:
        """Test that service can be created."""
        assert service.state == ServiceState.STOPPED
        assert service.database is None
        # Components are created by start()
        assert service.ha_client is None
        assert service.websocket_client is None
        assert service.state_tracker is None

    def test_service_has_config(self, service: HABossService, mock_config: Config) -> None:
        """Test that service has configuration."""
        assert service.config == mock_config
        assert service.config.mode == "testing"


class TestHABossServiceStart:
    """Test service startup."""

    @pytest.mark.asyncio
    async def test_start_initializes_components(
        self, service: HABossService, mock_config: Config, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Test that start() initializes all components."""
        caplog.set_level(logging.INFO, logger="ha_boss.service.main")
        # Mock all component initializations
        with (
            patch("ha_boss.service.main.Database") as mock_db_class,
            patch("ha_boss.core.ha_client.HomeAssistantClient") as mock_ha_client_class,
            patch(
                "ha_boss.discovery.entity_discovery.EntityDiscoveryService"
            ) as mock_entity_discovery,
            patch("ha_boss.service.main.StateTracker") as mock_state_tracker,
            patch("ha_boss.service.main.HealthMonitor") as mock_health_monitor,
            patch("ha_boss.service.main.NotificationEscalator"),
            patch("ha_boss.service.main.NotificationManager"),
            patch("ha_boss.service.main.WebSocketClient") as mock_websocket_client,
        ):
            # Set up mocks
            mock_db = AsyncMock()
            mock_db.init_db = AsyncMock()
            mock_db.validate_version = AsyncMock(
                return_value=(True, "Database version v1 is current")
            )
            mock_db_class.return_value = mock_db

            mock_client = AsyncMock()
            mock_client.get_states = AsyncMock(
                return_value=[
                    {"entity_id": "light.porch", "state": "on"},
                    {"entity_id": "sensor.unreferenced", "state": "1"},
                ]
            )
            mock_client.get_integration_manifests = AsyncMock(return_value=[])
            mock_client.get_entity_registry = AsyncMock(return_value=[])
            mock_ha_client_class.return_value = mock_client

            # Entity discovery mock that calls get_states during refresh
            async def mock_discover_and_refresh(trigger_type, trigger_source):
                # Simulate EntityDiscoveryService calling get_states
                await mock_client.get_states()
                return {
                    "automations_found": 0,
                    "scenes_found": 0,
                    "scripts_found": 0,
                    "entities_discovered": 0,
                }

            mock_entity_disc = AsyncMock()
            mock_entity_disc.discover_and_refresh = mock_discover_and_refresh
            mock_entity_disc._monitored_set = set()
            mock_entity_disc._auto_discovered_entities = set()
            mock_entity_discovery.return_value = mock_entity_disc

            mock_tracker = AsyncMock()
            mock_tracker.initialize = AsyncMock()
            # Discovery scoped the snapshot down to one entity
            mock_tracker.get_all_states = AsyncMock(return_value={"light.porch": MagicMock()})
            mock_state_tracker.return_value = mock_tracker

            mock_monitor = AsyncMock()
            mock_monitor.start = AsyncMock()
            mock_health_monitor.return_value = mock_monitor

            mock_ws = AsyncMock()
            mock_ws.connect = AsyncMock()
            mock_ws.subscribe_to_state_changes = AsyncMock()
            mock_ws.start = AsyncMock()
            mock_websocket_client.return_value = mock_ws

            # Mock background task creation
            def discard_task(coro: Any, *args: Any, **kwargs: Any) -> MagicMock:
                coro.close()  # never scheduled; close so it isn't "never awaited"
                return MagicMock()

            with patch("asyncio.create_task", side_effect=discard_task):
                await service.start()

            # Verify state
            assert service.state == ServiceState.RUNNING
            assert service.database is not None

            assert service.ha_client is not None
            assert service.websocket_client is not None
            assert service.state_tracker is not None
            assert service.health_monitor is not None

            # Verify initializations were called
            mock_db.init_db.assert_called_once()
            # get_states is called 3 times: connection test, initial snapshot, entity discovery
            assert mock_client.get_states.call_count == 3
            mock_monitor.start.assert_called_once()

            # Regression: the StateTracker MUST be wired with entity discovery,
            # otherwise its cache (and thus the health monitor) is never scoped to the
            # discovered set and every entity — including unreferenced cloud ones like
            # PSN/Plex — gets monitored and flagged when it flaps.
            tracker_kwargs = mock_state_tracker.call_args.kwargs
            assert tracker_kwargs.get("entity_discovery") is mock_entity_disc

            # Config entry alerts are on by default and fed by the WebSocket client
            monitor = service.config_entry_monitor
            assert monitor is not None
            ws_kwargs = mock_websocket_client.call_args.kwargs
            assert ws_kwargs["on_config_entries"] == monitor.handle_entries_event
            assert ws_kwargs["on_config_flows"] == monitor.handle_flows_event
            assert (
                ws_kwargs["on_config_entries_unavailable"] == service._on_config_entries_unavailable
            )
            # Repair issue alerts too: events only prompt the monitor to list issues
            assert service.repairs_monitor is not None
            assert ws_kwargs["on_repairs_updated"] == service.repairs_monitor.request_refresh
            hm_kwargs = mock_health_monitor.call_args.kwargs
            assert hm_kwargs["used_by"] == mock_entity_disc.used_by
            # WebSocket now uses start() instead of connect() for initialization
            mock_ws.start.assert_called_once()

            # The startup log reports the scoped count, not the size of the snapshot
            assert "tracking 1 of 2 entities" in caplog.text

    @staticmethod
    async def _start_with_mocked_components(
        service: HABossService,
        client: AsyncMock,
        spawned: list[str] | None = None,
        discovery_error: Exception | None = None,
        real_websocket: bool = False,
    ) -> dict[str, Any]:
        """Start the service with every component mocked except the integration classifier.

        Background tasks are not run; when ``spawned`` is given, the name of each
        coroutine handed to ``asyncio.create_task`` is appended to it. With
        ``discovery_error``, the startup entity discovery raises it. With
        ``real_websocket``, the real WebSocketClient is built (patch its start()).

        Returns:
            The EntityDiscoveryService and StateTracker class mocks.
        """
        from ha_boss.monitoring.websocket_client import WebSocketClient

        with (
            patch("ha_boss.service.main.Database") as mock_db_class,
            patch("ha_boss.core.ha_client.HomeAssistantClient", return_value=client),
            patch(
                "ha_boss.discovery.entity_discovery.EntityDiscoveryService"
            ) as mock_entity_discovery,
            patch(
                "ha_boss.service.main.StateTracker", return_value=AsyncMock()
            ) as mock_tracker_cls,
            patch("ha_boss.service.main.HealthMonitor", return_value=AsyncMock()),
            patch("ha_boss.service.main.NotificationEscalator"),
            patch("ha_boss.service.main.NotificationManager"),
            patch(
                "ha_boss.service.main.WebSocketClient",
                **({"new": WebSocketClient} if real_websocket else {"return_value": AsyncMock()}),
            ),
        ):
            mock_db = AsyncMock()
            mock_db.validate_version = AsyncMock(return_value=(True, "current"))
            mock_db.async_session = MagicMock()  # sync factory; persistence errors are ignored
            mock_db_class.return_value = mock_db
            mock_entity_disc = AsyncMock()
            mock_entity_disc.discover_and_refresh = AsyncMock(
                return_value={
                    "automations_found": 0,
                    "scenes_found": 0,
                    "scripts_found": 0,
                    "entities_discovered": 0,
                }
            )
            if discovery_error is not None:
                mock_entity_disc.discover_and_refresh.side_effect = discovery_error
            mock_entity_disc._monitored_set = set()
            mock_entity_disc._auto_discovered_entities = set()
            mock_entity_discovery.return_value = mock_entity_disc

            def discard_task(coro: Any, *args: Any, **kwargs: Any) -> MagicMock:
                if spawned is not None:
                    spawned.append(coro.__name__)
                coro.close()
                return MagicMock()

            with patch("asyncio.create_task", side_effect=discard_task):
                await service.start()

            return {"entity_discovery_cls": mock_entity_discovery, "tracker_cls": mock_tracker_cls}

    @staticmethod
    def _client(registry: list[dict[str, Any]] | Exception) -> AsyncMock:
        client = AsyncMock()
        client.get_states = AsyncMock(return_value=[])
        client.get_integration_manifests = AsyncMock(return_value=[])
        if isinstance(registry, Exception):
            client.get_entity_registry = AsyncMock(side_effect=registry)
        else:
            client.get_entity_registry = AsyncMock(return_value=registry)
        return client

    @pytest.mark.asyncio
    async def test_classifier_created_when_cloud_handling_disabled(
        self, service: HABossService
    ) -> None:
        """Integration links don't depend on cloud handling, so the classifier is built."""
        from ha_boss.discovery.integration_classifier import IntegrationClassifier

        service.config.monitoring.cloud_handling.enabled = False
        registry = [{"entity_id": "light.kitchen", "platform": "hue", "config_entry_id": "abc"}]
        spawned: list[str] = []

        await self._start_with_mocked_components(service, self._client(registry), spawned)

        # The periodic refresh isn't gated on cloud handling either.
        assert "_periodic_classifier_refresh" in spawned

        classifier = service.integration_classifier
        assert isinstance(classifier, IntegrationClassifier)
        assert classifier.integration_url_for("light.kitchen") == (
            "/config/integrations/integration/hue?config_entry=abc"
        )
        assert classifier.is_cloud("light.kitchen") is False

    @pytest.mark.asyncio
    async def test_classifier_refresh_failure_does_not_block_startup(
        self, service: HABossService
    ) -> None:
        """A failed first refresh keeps a usable (empty) classifier for the periodic retry."""
        from ha_boss.discovery.integration_classifier import IntegrationClassifier
        from ha_boss.service.main import ServiceState

        spawned: list[str] = []
        await self._start_with_mocked_components(
            service, self._client(RuntimeError("registry unavailable")), spawned
        )

        assert service.state == ServiceState.RUNNING
        # The periodic refresh is still scheduled, so links/cloud handling recover.
        assert "_periodic_classifier_refresh" in spawned
        classifier = service.integration_classifier
        assert isinstance(classifier, IntegrationClassifier)
        assert classifier.integration_url_for("light.kitchen") is None
        assert classifier.is_cloud("light.kitchen") is False

    @pytest.mark.asyncio
    async def test_startup_discovery_failure_monitors_nothing_and_retries(
        self, service: HABossService
    ) -> None:
        """A failed startup discovery keeps the (empty) scope instead of running unfiltered."""
        spawned: list[str] = []
        mocks = await self._start_with_mocked_components(
            service, self._client([]), spawned, discovery_error=RuntimeError("HA busy")
        )

        assert service.state == ServiceState.RUNNING
        entity_discovery = mocks["entity_discovery_cls"].return_value
        # Kept (not None): the tracker stays scoped to its still-empty monitored set
        assert service.entity_discovery is entity_discovery
        tracker_kwargs = mocks["tracker_cls"].call_args.kwargs
        assert tracker_kwargs["entity_discovery"] is entity_discovery
        assert "_retry_initial_discovery" in spawned
        # Refreshes are wired back to the tracker
        on_refreshed = mocks["entity_discovery_cls"].call_args.kwargs["on_refreshed"]
        assert on_refreshed is not None
        # Not notified yet: a host reboot with HA still starting would page for nothing
        contexts = [c.args[0] for c in service.notification_manager.notify.call_args_list]
        assert not any(ctx.integration_name == "entity_discovery" for ctx in contexts)

    @pytest.mark.asyncio
    async def test_startup_discovery_success_does_not_retry(self, service: HABossService) -> None:
        spawned: list[str] = []
        await self._start_with_mocked_components(service, self._client([]), spawned)

        assert "_retry_initial_discovery" not in spawned
        assert service._discovery_failing_since is None
        # A notification left by a previous run's failure is cleared
        manager = service.notification_manager
        ids_for = [c.args[0].integration_name for c in manager.notification_id_for.call_args_list]
        assert "entity_discovery" in ids_for
        manager.dismiss.assert_any_call(manager.notification_id_for.return_value)

    @pytest.mark.asyncio
    async def test_disabled_discovery_is_unchanged(self, service: HABossService) -> None:
        """Discovery off: no discovery service, unfiltered tracker, no retry."""
        service.config.monitoring.auto_discovery.enabled = False
        spawned: list[str] = []
        mocks = await self._start_with_mocked_components(service, self._client([]), spawned)

        mocks["entity_discovery_cls"].assert_not_called()
        assert service.entity_discovery is None
        assert mocks["tracker_cls"].call_args.kwargs["entity_discovery"] is None
        assert "_retry_initial_discovery" not in spawned

    @pytest.mark.asyncio
    async def test_start_handles_connection_errors(self, service: HABossService) -> None:
        """Test that start() handles connection errors gracefully."""
        with (
            patch("ha_boss.service.main.Database") as mock_db_class,
            patch("ha_boss.core.ha_client.HomeAssistantClient") as mock_ha_client_class,
        ):
            mock_db = AsyncMock()
            mock_db.init_db = AsyncMock()
            mock_db.validate_version = AsyncMock(
                return_value=(True, "Database version v1 is current")
            )
            mock_db_class.return_value = mock_db

            mock_client = AsyncMock()
            mock_client.get_states = AsyncMock(side_effect=Exception("Connection failed"))
            mock_ha_client_class.return_value = mock_client

            with pytest.raises(Exception, match="Connection failed"):
                await service.start()

            # Verify state is ERROR
            assert service.state == ServiceState.ERROR

    @pytest.mark.asyncio
    async def test_start_idempotent(self, service: HABossService) -> None:
        """Test that calling start() when already started does nothing."""
        service.state = ServiceState.RUNNING

        await service.start()

        # Should not change state
        assert service.state == ServiceState.RUNNING


class TestStartWithoutConnection:
    """start() without home_assistant url/token."""

    @pytest.mark.asyncio
    async def test_start_fails_clearly(self, mock_config: Config) -> None:
        """No url/token is a configuration error, not a service monitoring nothing."""
        config = mock_config.model_copy(update={"home_assistant": HomeAssistantConfig()})
        service = HABossService(config)
        with patch("ha_boss.service.main.Database") as mock_db_class:
            mock_db = mock_db_class.return_value
            mock_db.init_db = AsyncMock()
            mock_db.validate_version = AsyncMock(return_value=(True, "ok"))
            mock_db.close = AsyncMock()

            with pytest.raises(ConfigurationError, match="home_assistant.url"):
                await service.start()

        assert service.state == ServiceState.ERROR
        mock_db.close.assert_awaited_once()


class TestHABossServiceStop:
    """Test service shutdown."""

    @pytest.mark.asyncio
    async def test_stop_cleans_up_components(self, service: HABossService) -> None:
        """Test that stop() cleans up all components."""
        # Set up service as if it's running
        service.state = ServiceState.RUNNING
        service.database = AsyncMock()
        service.database.close = AsyncMock()

        mock_ha_client = AsyncMock()
        mock_ha_client.close = AsyncMock()
        service.ha_client = mock_ha_client

        mock_health_monitor = AsyncMock()
        mock_health_monitor.stop = AsyncMock()
        service.health_monitor = mock_health_monitor

        mock_websocket = AsyncMock()
        mock_websocket.stop = AsyncMock()
        service.websocket_client = mock_websocket

        await service.stop()

        # Verify cleanup
        assert service.state == ServiceState.STOPPED
        service.database.close.assert_called_once()
        mock_ha_client.close.assert_called_once()
        mock_health_monitor.stop.assert_called_once()
        mock_websocket.stop.assert_called_once()

    @pytest.mark.asyncio
    async def test_stop_when_not_running(self, service: HABossService) -> None:
        """Test that stop() when not running does nothing."""
        assert service.state == ServiceState.STOPPED

        await service.stop()

        assert service.state == ServiceState.STOPPED

    @pytest.mark.asyncio
    async def test_stop_stops_producers_before_consumers(self, service: HABossService) -> None:
        """Nothing that feeds the health monitor may still run once it is stopped.

        Regression: the health monitor was stopped first, then the periodic discovery
        refresh and the WebSocket client (with any reload-triggered refresh in flight),
        so a refresh finishing during shutdown reconciled into a stopped monitor.
        """
        order: list[str] = []

        def recorder(name: str) -> AsyncMock:
            return AsyncMock(side_effect=lambda *_a, **_k: order.append(name))

        service.state = ServiceState.RUNNING
        service.websocket_client = MagicMock(stop=recorder("websocket"))
        service.entity_discovery = MagicMock(stop_periodic_refresh=recorder("periodic_discovery"))
        service.action_verifier = MagicMock(shutdown=recorder("action_verifier"))
        service.health_monitor = MagicMock(stop=recorder("health_monitor"))
        service.ha_client = MagicMock(close=recorder("ha_client"))
        service.database = MagicMock(close=recorder("database"))

        async def background() -> None:
            try:
                await asyncio.Event().wait()
            finally:
                order.append("background_task")

        service._spawn(background(), "initial_discovery_retry")
        await asyncio.sleep(0)

        await service.stop()

        assert order == [
            "websocket",
            "background_task",
            "periodic_discovery",
            "action_verifier",
            "health_monitor",
            "ha_client",
            "database",
        ]
        assert service._tasks == []
        assert service.state == ServiceState.STOPPED

    @pytest.mark.asyncio
    async def test_stop_logs_background_task_failure(
        self, service: HABossService, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A task that fails while being cancelled is logged; stop() still completes."""
        service.state = ServiceState.RUNNING
        service.health_monitor = MagicMock(stop=AsyncMock())

        async def fails_on_cancel() -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                raise RuntimeError("boom") from None

        service._spawn(fails_on_cancel(), "periodic_heartbeat")
        await asyncio.sleep(0)

        await service.stop()

        assert service.state == ServiceState.STOPPED
        service.health_monitor.stop.assert_awaited_once()
        assert "Background task periodic_heartbeat failed during shutdown: boom" in caplog.text


class TestStopDuringStartup:
    """stop() while start() is still running ends in one clean, stopped state."""

    @staticmethod
    async def _start_and_stop(
        service: HABossService, init_error: Exception | None = None
    ) -> tuple[list[Any], MagicMock, MagicMock]:
        gate = asyncio.Event()

        async def slow_init() -> None:
            await gate.wait()  # e.g. waiting for Home Assistant
            if init_error is not None:
                raise init_error

        db = MagicMock(init_db=AsyncMock(), close=AsyncMock())
        db.validate_version = AsyncMock(return_value=(True, "current"))
        with (
            patch("ha_boss.service.main.Database", return_value=db),
            patch.object(service, "_initialize_components", new=slow_init),
            patch.object(service, "_start_background_tasks") as start_tasks,
        ):
            starter = asyncio.create_task(service.start())
            for _ in range(3):
                await asyncio.sleep(0)
            assert service.state == ServiceState.STARTING
            stopper = asyncio.create_task(service.stop())
            for _ in range(3):
                await asyncio.sleep(0)
            gate.set()
            results = await asyncio.gather(starter, stopper, return_exceptions=True)
        return results, db, start_tasks

    @pytest.mark.asyncio
    async def test_startup_aborts_into_one_cleanup(self, service: HABossService) -> None:
        """Regression: stop() cleaned up while start() carried on, which then spawned
        background tasks and set RUNNING after STOPPED."""
        results, db, start_tasks = await self._start_and_stop(service)

        assert results == [None, None]
        assert service.state == ServiceState.STOPPED
        start_tasks.assert_not_called()
        db.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_startup_failure_while_stopping(self, service: HABossService) -> None:
        """start() failing while stop() waits: one cleanup, the error still raised."""
        results, db, start_tasks = await self._start_and_stop(
            service, init_error=RuntimeError("HA unreachable")
        )

        assert isinstance(results[0], RuntimeError)
        assert results[1] is None
        assert service.state == ServiceState.ERROR
        start_tasks.assert_not_called()
        db.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_cancelled_startup_does_not_hang_stop(self, service: HABossService) -> None:
        """start() cancelled mid-way: it cleans up, so a waiting stop() returns."""
        gate = asyncio.Event()

        async def slow_init() -> None:
            await gate.wait()

        db = MagicMock(init_db=AsyncMock(), close=AsyncMock())
        db.validate_version = AsyncMock(return_value=(True, "current"))
        with (
            patch("ha_boss.service.main.Database", return_value=db),
            patch.object(service, "_initialize_components", new=slow_init),
            patch.object(service, "_start_background_tasks"),
        ):
            starter = asyncio.create_task(service.start())
            for _ in range(3):
                await asyncio.sleep(0)
            stopper = asyncio.create_task(service.stop())
            for _ in range(3):
                await asyncio.sleep(0)
            starter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await starter
            await asyncio.wait_for(stopper, timeout=2)

        assert service.state == ServiceState.ERROR
        db.close.assert_awaited_once()


class TestRunForever:
    """run_forever() returns only once shutdown has finished cleaning up."""

    @pytest.mark.asyncio
    async def test_waits_for_cleanup_after_signal(self, service: HABossService) -> None:
        """Regression: it returned as soon as stop() set the shutdown event (its first
        step), so asyncio.run() cancelled the rest of the cleanup."""
        import signal

        async def fake_start() -> None:
            service.state = ServiceState.RUNNING

        release = asyncio.Event()

        async def slow_monitor_stop() -> None:
            await release.wait()

        service.health_monitor = MagicMock(stop=AsyncMock(side_effect=slow_monitor_stop))
        service.database = MagicMock(close=AsyncMock())
        loop = asyncio.get_running_loop()
        with (
            patch.object(service, "start", new=fake_start),
            patch.object(loop, "add_signal_handler") as add_handler,
        ):
            runner = asyncio.create_task(service.run_forever())
            for _ in range(3):
                await asyncio.sleep(0)
            handlers = {c.args[0]: c.args[1] for c in add_handler.call_args_list}
            handlers[signal.SIGTERM]()  # what the loop does on SIGTERM
            for _ in range(10):
                await asyncio.sleep(0)

            assert not runner.done()  # still waiting for the health monitor to stop
            service.database.close.assert_not_awaited()

            release.set()
            await asyncio.wait_for(runner, timeout=1)

        service.database.close.assert_awaited_once()
        assert service.state == ServiceState.STOPPED

    @pytest.mark.asyncio
    async def test_cleanup_runs_once(self, service: HABossService) -> None:
        """Concurrent cleanups share one run; the second waits for the first."""
        release = asyncio.Event()

        async def slow_close() -> None:
            await release.wait()

        service.database = MagicMock(close=AsyncMock(side_effect=slow_close))
        first = asyncio.create_task(service._cleanup())
        second = asyncio.create_task(service._cleanup())
        await asyncio.sleep(0)
        assert not second.done()
        release.set()
        await asyncio.gather(first, second)

        service.database.close.assert_awaited_once()


class TestHABossServiceCallbacks:
    """Test service callback handlers."""

    @pytest.mark.asyncio
    async def test_on_state_updated_uses_stateful_pipeline(self, service: HABossService) -> None:
        """State updates go through the grace-aware pipeline, not the bypass.

        Regression: this used to call `check_entity_now`, which ignores the grace
        period and the reported-issue dedup, so every state event alerted.
        """
        service.ha_client = AsyncMock()

        mock_health_monitor = AsyncMock()
        service.health_monitor = mock_health_monitor

        new_state = EntityState(
            entity_id="sensor.test",
            state="unavailable",
            last_updated=datetime.now(UTC),
        )

        await service._on_state_updated(new_state, None)

        mock_health_monitor.check_entity_state.assert_awaited_once_with(new_state)
        mock_health_monitor.check_entity_now.assert_not_called()

    @pytest.mark.asyncio
    async def test_on_state_updated_does_not_notify_directly(self, service: HABossService) -> None:
        """The state path must not raise alerts itself — the monitor's callback does.

        Notifying here as well as from the pipeline would double every alert.
        """
        service.ha_client = AsyncMock()
        service.health_monitor = AsyncMock()
        mock_escalation = AsyncMock()
        service.escalation_manager = mock_escalation

        new_state = EntityState(
            entity_id="sensor.test",
            state="unavailable",
            last_updated=datetime.now(UTC),
        )

        await service._on_state_updated(new_state, None)

        mock_escalation.notify_issue_detected.assert_not_called()

    @pytest.mark.asyncio
    async def test_on_health_issue_dismisses_alert_on_recovery(
        self, service: HABossService
    ) -> None:
        """Recovery clears the alert that was raised for the entity."""
        service.config.notifications.on_issue_detected = True
        mock_escalation = AsyncMock()
        service.escalation_manager = mock_escalation

        issue = HealthIssue(
            entity_id="sensor.test",
            issue_type="recovered",
            detected_at=datetime.now(UTC),
        )
        await service._on_health_issue(issue)

        mock_escalation.dismiss_issue_detected.assert_awaited_once_with("sensor.test")

    @pytest.mark.asyncio
    async def test_websocket_connect_opens_settling_window(self, service: HABossService) -> None:
        """Every connect (startup or reconnect) quiets reporting while HA repopulates."""
        service.config.monitoring.reconnect_settle_seconds = 120
        mock_health_monitor = AsyncMock()
        mock_health_monitor.begin_settling_period = MagicMock()
        service.health_monitor = mock_health_monitor

        await service._on_websocket_connected("2026.7.4")

        mock_health_monitor.begin_settling_period.assert_called_once_with(120)

    @pytest.mark.asyncio
    async def test_reconnect_opens_settling_window_with_self_test_off(
        self, service: HABossService
    ) -> None:
        """reconnect_settle_seconds must not depend on self_test.enabled.

        Regression: start() only wired on_connected when the deep self-test was
        enabled (off by default), so with it off nothing quieted health reporting
        after a Home Assistant restart. Builds the real WebSocketClient as start()
        does and drives a reconnect through its auth handshake.
        """
        import json

        from ha_boss.monitoring.websocket_client import WebSocketClient

        assert not service.config.self_test.enabled
        service.config.monitoring.reconnect_settle_seconds = 120
        client = TestHABossServiceStart._client([])
        with patch.object(WebSocketClient, "start", new=AsyncMock()):
            await TestHABossServiceStart._start_with_mocked_components(
                service, client, real_websocket=True
            )
        assert isinstance(service.websocket_client, WebSocketClient)
        assert service.health_monitor is not None
        service.health_monitor.begin_settling_period = MagicMock()

        socket = AsyncMock()
        socket.recv = AsyncMock(
            side_effect=[
                json.dumps({"type": "auth_required"}),
                json.dumps({"type": "auth_ok", "ha_version": "2026.12.0"}),
            ]
        )
        with patch("websockets.connect", new=AsyncMock(return_value=socket)):
            await service.websocket_client.connect()

        service.health_monitor.begin_settling_period.assert_called_once_with(120)
        # The deep self-test part stays off
        assert service.deep_selftest is None
        assert not [t for t in service._tasks if t.get_name() == "deep_selftest_version_check"]

    @pytest.mark.asyncio
    async def test_on_health_issue_notifies_on_detection(self, service: HABossService) -> None:
        """A detected issue triggers an issue-detected notification."""
        service.config.notifications.on_issue_detected = True
        mock_escalation = AsyncMock()
        service.escalation_manager = mock_escalation

        issue = HealthIssue(
            entity_id="sensor.test",
            issue_type="unavailable",
            detected_at=datetime.now(UTC),
        )
        await service._on_health_issue(issue)
        mock_escalation.notify_issue_detected.assert_called_once()

    @pytest.mark.asyncio
    async def test_on_health_issue_notifies_on_unknown(self, service: HABossService) -> None:
        """An entity stuck in 'unknown' alerts through the same path as 'unavailable'."""
        service.config.notifications.on_issue_detected = True
        mock_escalation = AsyncMock()
        service.escalation_manager = mock_escalation

        issue = HealthIssue(
            entity_id="sensor.test",
            issue_type="unknown",
            detected_at=datetime.now(UTC),
        )
        await service._on_health_issue(issue)
        mock_escalation.notify_issue_detected.assert_awaited_once_with(issue)

    @pytest.mark.asyncio
    async def test_on_health_issue_skips_recovery_events(self, service: HABossService) -> None:
        """Recovery events do not send an issue-detected notification."""
        service.config.notifications.on_issue_detected = True
        mock_escalation = AsyncMock()
        service.escalation_manager = mock_escalation

        issue = HealthIssue(
            entity_id="sensor.test",
            issue_type="recovered",
            detected_at=datetime.now(UTC),
        )
        await service._on_health_issue(issue)
        mock_escalation.notify_issue_detected.assert_not_called()


class TestHABossServiceStatus:
    """Test service status reporting."""

    def test_get_status_when_stopped(self, service: HABossService) -> None:
        """Test status when service is stopped."""
        status = service.get_status()

        assert status["state"] == ServiceState.STOPPED
        assert status["mode"] == "testing"
        assert status["uptime_seconds"] == 0
        assert status["start_time"] is None
        assert status["websocket_connected"] is False
        assert "statistics" not in status

    def test_get_status_when_running(self, service: HABossService) -> None:
        """Test status when service is running."""
        service.state = ServiceState.RUNNING
        service.start_time = datetime.now(UTC)

        mock_ws = AsyncMock()
        mock_ws.is_connected = lambda: True
        service.websocket_client = mock_ws
        service.ha_client = AsyncMock()

        status = service.get_status()

        assert status["state"] == ServiceState.RUNNING
        assert status["uptime_seconds"] > 0
        assert status["start_time"] is not None
        assert "healing_enabled" not in status
        assert status["websocket_connected"] is True

    @pytest.mark.asyncio
    async def test_state_tracker_callback_integration(self, service: HABossService) -> None:
        """Test that StateTracker actually calls _on_state_updated callback."""
        service.ha_client = AsyncMock()

        # Track callback invocations
        callback_called = False
        callback_args = None

        async def track_callback(new_state: EntityState, old_state: EntityState | None) -> None:
            nonlocal callback_called, callback_args
            callback_called = True
            callback_args = (new_state, old_state)

        # Replace _on_state_updated with tracking version
        service._on_state_updated = track_callback

        from ha_boss.monitoring.state_tracker import StateTracker

        state_tracker = StateTracker(on_state_updated=service._on_state_updated)

        # Simulate state update (WebSocket event format)
        state_data = {
            "entity_id": "sensor.test",
            "new_state": {
                "state": "unavailable",
                "last_changed": datetime.now(UTC).isoformat(),
                "last_updated": datetime.now(UTC).isoformat(),
                "attributes": {},
            },
        }

        await state_tracker.update_state(state_data)

        # Verify callback was called
        assert callback_called, "Callback should have been invoked"
        assert callback_args is not None
        assert callback_args[0].entity_id == "sensor.test"


class _FakeWebSocketClient:
    """Minimal WebSocket client stand-in for liveness/watchdog tests."""

    def __init__(self, connected=True, silent_for=0.0, ping_ok=True):
        self._connected = connected
        self.silent_for = silent_for
        self.ping_ok = ping_ok
        self.ping_calls = 0
        self.force_reconnect_calls: list[str] = []

    def is_connected(self) -> bool:
        return self._connected

    def seconds_since_last_message(self):
        return self.silent_for

    async def send_ping(self) -> bool:
        self.ping_calls += 1
        return self.ping_ok

    async def force_reconnect(self, reason: str) -> None:
        self.force_reconnect_calls.append(reason)


class TestWebSocketLiveness:
    """The event stream must be proven live, not assumed live."""

    def test_stream_not_live_without_client(self, service: HABossService) -> None:
        assert service._websocket_stream_is_live() is False

    def test_stream_not_live_when_disconnected(self, service: HABossService) -> None:
        service.websocket_client = _FakeWebSocketClient(connected=False)
        assert service._websocket_stream_is_live() is False

    def test_stream_not_live_when_silent(self, service: HABossService) -> None:
        """Connected but delivering nothing is not alive — the exact 3-day failure."""
        service.config.websocket.event_staleness_seconds = 900
        service.websocket_client = _FakeWebSocketClient(silent_for=5000)
        assert service._websocket_stream_is_live() is False

    def test_stream_live_when_messages_recent(self, service: HABossService) -> None:
        service.config.websocket.event_staleness_seconds = 900
        service.websocket_client = _FakeWebSocketClient(silent_for=10)
        assert service._websocket_stream_is_live() is True

    def test_staleness_check_disabled_by_zero(self, service: HABossService) -> None:
        service.config.websocket.event_staleness_seconds = 0
        service.websocket_client = _FakeWebSocketClient(silent_for=99999)
        assert service._websocket_stream_is_live() is True


class TestPeriodicHeartbeat:
    """The heartbeat must not report healthy while HA Boss is blind."""

    async def _run_one_beat(self, service: HABossService) -> None:
        async def stop_after_sleep(_delay: float) -> None:
            service._shutdown_event.set()

        with patch("asyncio.sleep", new=stop_after_sleep):
            await service._periodic_heartbeat()

    @pytest.mark.asyncio
    async def test_heartbeat_withheld_when_stream_dead(self, service: HABossService) -> None:
        service.config.heartbeat.require_websocket = True
        service.config.websocket.event_staleness_seconds = 900
        service.ha_client = AsyncMock()
        service.websocket_client = _FakeWebSocketClient(silent_for=5000)

        with patch("ha_boss.monitoring.heartbeat.send_heartbeat", new=AsyncMock()) as mock_send:
            await self._run_one_beat(service)

        mock_send.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_heartbeat_sent_when_stream_live(self, service: HABossService) -> None:
        service.config.heartbeat.require_websocket = True
        service.config.websocket.event_staleness_seconds = 900
        service.ha_client = AsyncMock()
        service.websocket_client = _FakeWebSocketClient(silent_for=10)

        with patch("ha_boss.monitoring.heartbeat.send_heartbeat", new=AsyncMock()) as mock_send:
            await self._run_one_beat(service)

        mock_send.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_heartbeat_sent_when_gate_disabled(self, service: HABossService) -> None:
        """Opting out restores the old unconditional beat."""
        service.config.heartbeat.require_websocket = False
        service.ha_client = AsyncMock()
        service.websocket_client = _FakeWebSocketClient(silent_for=5000)

        with patch("ha_boss.monitoring.heartbeat.send_heartbeat", new=AsyncMock()) as mock_send:
            await self._run_one_beat(service)

        mock_send.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_heartbeat_withheld_while_discovery_stuck(self, service: HABossService) -> None:
        """Discovery failing past the threshold: monitoring nothing, so stop beating."""
        import time

        service.config.heartbeat.require_websocket = True
        service.config.websocket.event_staleness_seconds = 900
        service.ha_client = AsyncMock()
        service.websocket_client = _FakeWebSocketClient(silent_for=10)
        service._discovery_failing_since = time.monotonic() - 16 * 60

        with patch("ha_boss.monitoring.heartbeat.send_heartbeat", new=AsyncMock()) as mock_send:
            await self._run_one_beat(service)

        mock_send.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_heartbeat_sent_while_discovery_failure_is_recent(
        self, service: HABossService
    ) -> None:
        """A short discovery outage (e.g. an HA restart) doesn't trip the dead-man's switch."""
        import time

        service.config.heartbeat.require_websocket = False
        service.ha_client = AsyncMock()
        service._discovery_failing_since = time.monotonic() - 60

        with patch("ha_boss.monitoring.heartbeat.send_heartbeat", new=AsyncMock()) as mock_send:
            await self._run_one_beat(service)

        mock_send.assert_awaited_once()


class TestWebSocketWatchdog:
    """A silent stream must be probed and, if dead, torn down."""

    async def _run_one_cycle(self, service: HABossService, sleeps_before_stop: int) -> list[float]:
        sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)
            if len(sleeps) >= sleeps_before_stop:
                service._shutdown_event.set()

        with patch("asyncio.sleep", new=fake_sleep):
            await service._periodic_websocket_watchdog()
        return sleeps

    @pytest.mark.asyncio
    async def test_forces_reconnect_when_probe_unanswered(self, service: HABossService) -> None:
        service.config.websocket.event_staleness_seconds = 900
        client = _FakeWebSocketClient(silent_for=5000, ping_ok=True)
        service.websocket_client = client

        await self._run_one_cycle(service, sleeps_before_stop=3)

        assert client.ping_calls == 1
        assert client.force_reconnect_calls == ["event stream stale"]

    @pytest.mark.asyncio
    async def test_no_reconnect_when_stream_fresh(self, service: HABossService) -> None:
        service.config.websocket.event_staleness_seconds = 900
        client = _FakeWebSocketClient(silent_for=10)
        service.websocket_client = client

        await self._run_one_cycle(service, sleeps_before_stop=2)

        assert client.ping_calls == 0
        assert client.force_reconnect_calls == []

    @pytest.mark.asyncio
    async def test_no_reconnect_when_probe_answered(self, service: HABossService) -> None:
        """A quiet-but-healthy instance answers the ping; don't churn the socket."""
        service.config.websocket.event_staleness_seconds = 900
        client = _FakeWebSocketClient(silent_for=5000, ping_ok=True)
        service.websocket_client = client

        original_send_ping = client.send_ping

        async def answer_ping() -> bool:
            result = await original_send_ping()
            client.silent_for = 1.0  # pong arrived and refreshed liveness
            return result

        client.send_ping = answer_ping

        await self._run_one_cycle(service, sleeps_before_stop=3)

        assert client.ping_calls == 1
        assert client.force_reconnect_calls == []


class TestVersionPoll:
    """HA-update detection must not depend on the WebSocket reconnect hook."""

    @pytest.mark.asyncio
    async def test_polls_rest_version_and_checks_for_change(self, service: HABossService) -> None:
        service.config.self_test.version_poll_interval_seconds = 3600
        ha_client = AsyncMock()
        ha_client.get_config.return_value = {"version": "2026.7.4"}
        service.ha_client = ha_client

        deep_selftest = AsyncMock()
        service.deep_selftest = deep_selftest

        sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)
            if len(sleeps) >= 2:
                service._shutdown_event.set()

        with patch("asyncio.sleep", new=fake_sleep):
            await service._periodic_version_poll()

        deep_selftest.check_version_change.assert_awaited_once_with("2026.7.4")


class TestRunPeriodic:
    """The shared periodic-loop helper behind every background task."""

    @staticmethod
    def _stop_after(service: HABossService, n: int, sleeps: list[float]) -> Any:
        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)
            if len(sleeps) >= n:
                service._shutdown_event.set()

        return fake_sleep

    @pytest.mark.asyncio
    async def test_sleeps_before_first_run_by_default(self, service: HABossService) -> None:
        events: list[str] = []
        sleeps: list[float] = []

        async def run_once() -> None:
            events.append("run")

        with patch("asyncio.sleep", new=self._stop_after(service, 2, sleeps)):
            await service._run_periodic("test", 60, run_once)

        assert sleeps == [60, 60]
        assert events == ["run"]

    @pytest.mark.asyncio
    async def test_run_first_runs_before_sleeping(self, service: HABossService) -> None:
        events: list[str] = []
        sleeps: list[float] = []

        async def run_once() -> None:
            events.append("run")

        with patch("asyncio.sleep", new=self._stop_after(service, 1, sleeps)):
            await service._run_periodic("test", 60, run_once, run_first=True)

        assert events == ["run"]
        assert sleeps == [60]

    @pytest.mark.asyncio
    async def test_failure_waits_for_next_interval(self, service: HABossService) -> None:
        """A run that raises is logged and retried only after the next sleep."""
        calls = 0
        sleeps: list[float] = []

        async def run_once() -> None:
            nonlocal calls
            calls += 1
            if calls >= 5:  # guard: never spin forever if the sleep is skipped
                service._shutdown_event.set()
            raise RuntimeError("boom")

        with patch("asyncio.sleep", new=self._stop_after(service, 3, sleeps)):
            await service._run_periodic("test", 60, run_once, run_first=True)

        assert calls == 3
        assert sleeps == [60, 60, 60]

    @pytest.mark.asyncio
    async def test_returning_false_stops_the_loop(self, service: HABossService) -> None:
        sleeps: list[float] = []

        async def run_once() -> bool:
            return False

        with patch("asyncio.sleep", new=self._stop_after(service, 10, sleeps)):
            await service._run_periodic("test", 60, run_once)

        assert sleeps == [60]
        assert not service._shutdown_event.is_set()

    @pytest.mark.asyncio
    async def test_cancellation_during_sleep_ends_quietly(self, service: HABossService) -> None:
        async def run_once() -> None:
            raise AssertionError("must not run")

        async def cancelled_sleep(_delay: float) -> None:
            raise asyncio.CancelledError

        with patch("asyncio.sleep", new=cancelled_sleep):
            await service._run_periodic("test", 60, run_once)

    @pytest.mark.asyncio
    async def test_cancellation_during_run_ends_quietly(self, service: HABossService) -> None:
        """E.g. the watchdog is cancelled mid-probe: the helper returns, no retry."""
        calls = 0
        sleeps: list[float] = []

        async def run_once() -> None:
            nonlocal calls
            calls += 1
            raise asyncio.CancelledError

        with patch("asyncio.sleep", new=self._stop_after(service, 10, sleeps)):
            await service._run_periodic("test", 60, run_once, run_first=True)

        assert calls == 1
        assert sleeps == []

    @pytest.mark.asyncio
    async def test_failure_is_logged_with_loop_name(
        self, service: HABossService, caplog: pytest.LogCaptureFixture
    ) -> None:
        sleeps: list[float] = []

        async def run_once() -> None:
            raise RuntimeError("boom")

        with patch("asyncio.sleep", new=self._stop_after(service, 1, sleeps)):
            await service._run_periodic("test loop", 60, run_once, run_first=True)

        assert "test loop failed: boom" in caplog.text

    @pytest.mark.asyncio
    async def test_snapshot_validation_does_not_spin_when_ha_is_down(
        self, service: HABossService
    ) -> None:
        """Regression: a failing get_states() used to retry with no sleep at all."""
        service.config.monitoring.snapshot_interval_seconds = 300
        ha_client = AsyncMock()

        async def get_states_guard() -> None:
            if ha_client.get_states.await_count >= 5:
                service._shutdown_event.set()
            raise ConnectionError("HA unreachable")

        ha_client.get_states.side_effect = get_states_guard
        service.ha_client = ha_client
        service.state_tracker = MagicMock()
        sleeps: list[float] = []

        with patch("asyncio.sleep", new=self._stop_after(service, 2, sleeps)):
            await service._periodic_snapshot_validation()

        assert ha_client.get_states.await_count == 2
        assert sleeps == [300, 300]


class TestSnapshotValidationKeepsCache:
    """Regression: the periodic REST snapshot used to evict every monitored entity.

    It passed bare REST states to StateTracker.update_state(), which reads a missing
    'new_state' as "entity deleted from HA" — so each snapshot emptied the cache and
    stale / already-unavailable entities were never checked.
    """

    @pytest.mark.asyncio
    async def test_snapshot_refreshes_instead_of_evicting(self, service: HABossService) -> None:
        from ha_boss.monitoring.state_tracker import StateTracker

        tracker = StateTracker()
        rest_states = [
            {
                "entity_id": "sensor.freezer",
                "state": "-18",
                "last_updated": "2026-11-30T12:00:00Z",
                "attributes": {},
            },
            {
                "entity_id": "light.porch",
                "state": "unavailable",
                "last_updated": "2026-11-30T12:00:00Z",
                "attributes": {},
            },
        ]
        later = [dict(rest_states[0], state="-17"), rest_states[1]]

        ha_client = AsyncMock()
        ha_client.get_states.return_value = later
        service.ha_client = ha_client
        service.state_tracker = tracker
        service.config.monitoring.snapshot_interval_seconds = 300

        async def stop_after_first_sleep(_delay: float) -> None:
            service._shutdown_event.set()

        await tracker.initialize(rest_states)
        with patch("asyncio.sleep", new=stop_after_first_sleep):
            await service._periodic_snapshot_validation()

        freezer = await tracker.get_state("sensor.freezer")
        porch = await tracker.get_state("light.porch")
        assert freezer is not None and freezer.state == "-17"
        assert porch is not None and porch.state == "unavailable"


class TestDiscoveryRetryBackoff:
    """Retrying a failed startup discovery."""

    @pytest.mark.parametrize(
        ("refresh_interval", "expected"),
        [(0, (30.0, 300.0)), (3600, (30.0, 300.0)), (60, (30.0, 60.0)), (10, (10.0, 10.0))],
    )
    def test_retry_delays(
        self, service: HABossService, refresh_interval: int, expected: tuple[float, float]
    ) -> None:
        service.config.monitoring.auto_discovery.refresh_interval_seconds = refresh_interval
        assert service._discovery_retry_delays() == expected

    @pytest.mark.asyncio
    async def test_backs_off_until_success_even_with_refresh_disabled(
        self, service: HABossService
    ) -> None:
        service.config.monitoring.auto_discovery.refresh_interval_seconds = 0
        discovery = MagicMock()
        discovery.discover_and_refresh = AsyncMock(
            side_effect=[RuntimeError("down")] * 5 + [{"entities_discovered": 3}]
        )
        service.entity_discovery = discovery
        service._discovery_failing_since = 0.0
        sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        with patch("asyncio.sleep", new=fake_sleep):
            await service._retry_initial_discovery()

        assert sleeps == [30, 60, 120, 240, 300, 300]
        assert discovery.discover_and_refresh.await_count == 6

    @pytest.mark.asyncio
    async def test_stops_when_another_refresh_already_succeeded(
        self, service: HABossService
    ) -> None:
        discovery = MagicMock()
        discovery.discover_and_refresh = AsyncMock()
        service.entity_discovery = discovery
        # not pending: e.g. a reload-triggered refresh succeeded first

        async def fake_sleep(_delay: float) -> None:
            return None

        with patch("asyncio.sleep", new=fake_sleep):
            await service._retry_initial_discovery()

        discovery.discover_and_refresh.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_cancelled_on_stop(self, service: HABossService) -> None:
        discovery = MagicMock()
        discovery.discover_and_refresh = AsyncMock(side_effect=RuntimeError("down"))
        service.entity_discovery = discovery
        service._discovery_failing_since = 0.0

        task = asyncio.create_task(service._retry_initial_discovery())
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

        assert task.done() and not task.cancelled()  # ended quietly
        discovery.discover_and_refresh.assert_not_awaited()


AUTOMATION_STATE = {
    "entity_id": "automation.porch",
    "state": "on",
    "attributes": {"id": "porch", "friendly_name": "Porch"},
}


def _rest(entity_id: str, state: str) -> dict[str, Any]:
    return {
        "entity_id": entity_id,
        "state": state,
        "last_updated": datetime.now(UTC).isoformat(),
        "attributes": {"friendly_name": entity_id},
    }


def _automation(*entity_ids: str) -> dict[str, Any]:
    return {
        "id": "porch",
        "triggers": [{"trigger": "state", "entity_id": eid} for eid in entity_ids],
        "actions": [],
    }


class TestDiscoveryRefreshReconcile:
    """Discovery refreshes reach the tracker and health monitor (real components)."""

    @pytest.fixture
    async def wired(self, service: HABossService, tmp_path: Any) -> Any:
        """Real discovery + tracker + health monitor on a temp DB, wired as in start()."""
        from ha_boss.core.database import init_database
        from ha_boss.discovery.entity_discovery import EntityDiscoveryService
        from ha_boss.monitoring.health_monitor import HealthMonitor
        from ha_boss.monitoring.state_tracker import StateTracker

        db = await init_database(tmp_path / "test.db")
        ha_client = MagicMock()
        ha_client.get_config = AsyncMock(return_value={"state": "RUNNING"})
        ha_client.get_entity_registry = AsyncMock(return_value=[])
        ha_client.get_script_config = AsyncMock()

        async def on_refreshed(states: list[dict[str, Any]]) -> None:
            await service._on_discovery_refreshed(states)

        discovery = EntityDiscoveryService(ha_client, db, service.config, on_refreshed=on_refreshed)

        async def on_state_updated(new: EntityState, old: EntityState | None) -> None:
            await service._on_state_updated(new, old)

        tracker = StateTracker(entity_discovery=discovery, on_state_updated=on_state_updated)
        issues = AsyncMock()
        monitor = HealthMonitor(
            config=service.config, database=db, state_tracker=tracker, on_issue_detected=issues
        )
        escalator = AsyncMock()
        service.entity_discovery = discovery
        service.state_tracker = tracker
        service.health_monitor = monitor
        service.escalation_manager = escalator
        try:
            yield {
                "ha": ha_client,
                "discovery": discovery,
                "tracker": tracker,
                "monitor": monitor,
                "issues": issues,
                "escalator": escalator,
            }
        finally:
            await db.close()

    @staticmethod
    def _serve(ha: MagicMock, states: list[dict[str, Any]], *refs: str) -> None:
        ha.get_states = AsyncMock(return_value=[AUTOMATION_STATE, *states])
        ha.get_automation_config = AsyncMock(return_value=_automation(*refs))

    @staticmethod
    def _age_past_grace(monitor: Any, entity_id: str) -> None:
        issue_type, _ = monitor._issue_tracker[entity_id]
        monitor._issue_tracker[entity_id] = (issue_type, datetime(2000, 1, 1, tzinfo=UTC))

    @pytest.mark.asyncio
    async def test_newly_referenced_unavailable_entity_is_detected(self, wired: Any) -> None:
        ha, tracker, monitor, issues = (
            wired["ha"],
            wired["tracker"],
            wired["monitor"],
            wired["issues"],
        )
        self._serve(ha, [_rest("light.porch", "on")], "light.porch")
        await wired["discovery"].discover_and_refresh(trigger_type="startup")
        await tracker.update_state(
            {"entity_id": "light.porch", "new_state": _rest("light.porch", "on")}
        )

        # The automation now also references a sensor that is ALREADY unavailable:
        # no state_changed event will ever arrive for it.
        self._serve(
            ha,
            [_rest("light.porch", "on"), _rest("sensor.porch_motion", "unavailable")],
            "light.porch",
            "sensor.porch_motion",
        )
        await wired["discovery"].discover_and_refresh(trigger_type="event")

        assert await tracker.is_entity_monitored("sensor.porch_motion")
        # Grace started, nothing reported yet
        assert "sensor.porch_motion" in monitor._issue_tracker
        issues.assert_not_awaited()

        self._age_past_grace(monitor, "sensor.porch_motion")
        await monitor._check_all_entities()

        issues.assert_awaited_once()
        issue = issues.await_args.args[0]
        assert (issue.entity_id, issue.issue_type) == ("sensor.porch_motion", "unavailable")

    @pytest.mark.asyncio
    async def test_evicted_entity_with_pending_grace_never_alerts(self, wired: Any) -> None:
        ha, tracker, monitor, issues = (
            wired["ha"],
            wired["tracker"],
            wired["monitor"],
            wired["issues"],
        )
        states = [_rest("light.porch", "on"), _rest("sensor.old", "unavailable")]
        self._serve(ha, states, "light.porch", "sensor.old")
        await wired["discovery"].discover_and_refresh(trigger_type="startup")
        for s in states:
            await tracker.update_state({"entity_id": s["entity_id"], "new_state": s})
        assert "sensor.old" in monitor._issue_tracker
        self._age_past_grace(monitor, "sensor.old")  # would alert on the next check

        # The automation no longer references sensor.old
        self._serve(ha, states, "light.porch")
        await wired["discovery"].discover_and_refresh(trigger_type="event")

        assert not await tracker.is_entity_monitored("sensor.old")
        assert "sensor.old" not in monitor._issue_tracker
        await monitor._check_all_entities()
        await tracker.update_state(
            {"entity_id": "sensor.old", "new_state": _rest("sensor.old", "unavailable")}
        )
        issues.assert_not_awaited()
        # It never alerted, so there is nothing to dismiss
        wired["escalator"].dismiss_issue_detected.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_evicted_entity_that_alerted_has_its_alert_dismissed(self, wired: Any) -> None:
        ha, tracker, monitor = wired["ha"], wired["tracker"], wired["monitor"]
        states = [_rest("light.porch", "on"), _rest("sensor.old", "unavailable")]
        self._serve(ha, states, "light.porch", "sensor.old")
        await wired["discovery"].discover_and_refresh(trigger_type="startup")
        for s in states:
            await tracker.update_state({"entity_id": s["entity_id"], "new_state": s})
        self._age_past_grace(monitor, "sensor.old")
        await monitor._check_all_entities()
        wired["issues"].assert_awaited_once()

        self._serve(ha, states, "light.porch")
        await wired["discovery"].discover_and_refresh(trigger_type="periodic")

        assert "sensor.old" not in monitor._reported_issues
        wired["escalator"].dismiss_issue_detected.assert_awaited_once_with("sensor.old")
        # No recovery event: the entity didn't recover, it left scope
        assert wired["issues"].await_count == 1

    @pytest.mark.asyncio
    async def test_startup_failure_then_retry_populates_tracker(
        self, service: HABossService, wired: Any
    ) -> None:
        ha, tracker, monitor = wired["ha"], wired["tracker"], wired["monitor"]
        states = [_rest("light.porch", "on"), _rest("sensor.porch_motion", "unavailable")]
        self._serve(ha, states, "light.porch", "sensor.porch_motion")
        ha_up = False

        async def get_states() -> list[dict[str, Any]]:
            if not ha_up:
                raise RuntimeError("HA still starting")
            return [AUTOMATION_STATE, *states]

        ha.get_states = AsyncMock(side_effect=get_states)

        with pytest.raises(RuntimeError):
            await wired["discovery"].discover_and_refresh(trigger_type="startup")
        service._discovery_failing_since = 0.0
        # The startup snapshot is filtered by the (empty) monitored set
        for s in states:
            await tracker.update_state({"entity_id": s["entity_id"], "new_state": s})
        assert await tracker.get_all_states() == {}

        sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            nonlocal ha_up
            sleeps.append(delay)
            ha_up = len(sleeps) >= 2  # first retry fails, second succeeds

        with patch("asyncio.sleep", new=fake_sleep):
            await service._retry_initial_discovery()

        assert sleeps == [30, 60]
        assert set(await tracker.get_all_states()) == {"light.porch", "sensor.porch_motion"}
        assert service._discovery_failing_since is None
        # The already-unavailable entity entered the normal grace pipeline
        assert "sensor.porch_motion" in monitor._issue_tracker


class TestDiscoveryFailureNotification:
    """The user hears about a blind instance, and the alert clears on recovery."""

    @staticmethod
    def _manager(service: HABossService) -> tuple[Any, AsyncMock]:
        from ha_boss.notifications.manager import NotificationManager

        ha = AsyncMock()
        manager = NotificationManager(config=service.config, ha_client=ha)
        service.notification_manager = manager
        return manager, ha

    @pytest.mark.asyncio
    async def test_raised_once_and_dismissed_when_discovery_succeeds(
        self, service: HABossService
    ) -> None:
        _manager, ha = self._manager(service)

        service._discovery_failing_since = 0.0
        await service._notify_discovery_failure(RuntimeError("timeout"))
        await service._notify_discovery_failure(RuntimeError("timeout"))

        ha.create_persistent_notification.assert_awaited_once()
        kwargs = ha.create_persistent_notification.await_args.kwargs
        assert kwargs["notification_id"] == "haboss_self_check_entity_discovery"
        assert "monitoring NO" in kwargs["message"]

        # First successful refresh (no tracker needed for the dismissal)
        await service._on_discovery_refreshed([])

        assert service._discovery_failing_since is None
        ha.call_service.assert_awaited_once_with(
            "persistent_notification",
            "dismiss",
            {"notification_id": "haboss_self_check_entity_discovery"},
        )

    @staticmethod
    async def _retry(
        service: HABossService, outcomes: list[Any], failing_for: float = 3600.0
    ) -> None:
        import time

        discovery = MagicMock()
        discovery.discover_and_refresh = AsyncMock(side_effect=outcomes)
        service.entity_discovery = discovery
        service._discovery_failing_since = time.monotonic() - failing_for

        async def fake_sleep(_delay: float) -> None:
            return None

        with patch("asyncio.sleep", new=fake_sleep):
            await service._retry_initial_discovery()

    @pytest.mark.asyncio
    async def test_quiet_when_first_retry_succeeds(self, service: HABossService) -> None:
        """A host reboot where HA was still starting: the first retry works, no alert."""
        _manager, ha = self._manager(service)

        await self._retry(service, [{"entities_discovered": 2}])

        ha.create_persistent_notification.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_quiet_while_failing_for_less_than_threshold(
        self, service: HABossService
    ) -> None:
        """HA still STARTING for a minute or two on reboot: failed retries stay quiet."""
        _manager, ha = self._manager(service)

        await self._retry(
            service,
            [RuntimeError("starting"), RuntimeError("starting"), {"entities_discovered": 2}],
            failing_for=60,
        )

        ha.create_persistent_notification.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_dismissed_if_concurrent_refresh_succeeds_while_sending(
        self, service: HABossService
    ) -> None:
        manager = MagicMock()
        manager.notification_id_for = MagicMock(return_value="haboss_self_check_entity_discovery")
        manager.dismiss = AsyncMock()

        async def notify_while_refresh_succeeds(*_args: Any, **_kwargs: Any) -> None:
            service._discovery_failing_since = None

        manager.notify = AsyncMock(side_effect=notify_while_refresh_succeeds)
        service.notification_manager = manager

        await self._retry(service, [RuntimeError("down")])

        manager.notify.assert_awaited_once()
        manager.dismiss.assert_awaited_once_with("haboss_self_check_entity_discovery")

    @pytest.mark.asyncio
    async def test_raised_once_when_retries_keep_failing(self, service: HABossService) -> None:
        _manager, ha = self._manager(service)

        await self._retry(
            service, [RuntimeError("down"), RuntimeError("down"), {"entities_discovered": 2}]
        )

        ha.create_persistent_notification.assert_awaited_once()
        assert (
            ha.create_persistent_notification.await_args.kwargs["notification_id"]
            == "haboss_self_check_entity_discovery"
        )

    @pytest.mark.asyncio
    async def test_later_refreshes_do_not_dismiss(self, service: HABossService) -> None:
        _manager, ha = self._manager(service)

        await service._on_discovery_refreshed([])

        ha.call_service.assert_not_awaited()


class TestAlertRacingEviction:
    """An alert sent while a refresh evicts its entity is cleared afterwards."""

    @pytest.mark.asyncio
    async def test_alert_for_entity_evicted_mid_send_is_dismissed(
        self, service: HABossService
    ) -> None:
        tracker = MagicMock()
        tracker.is_entity_monitored = AsyncMock(return_value=False)
        service.state_tracker = tracker
        escalator = AsyncMock()
        service.escalation_manager = escalator
        issue = HealthIssue(
            entity_id="sensor.gone", issue_type="unavailable", detected_at=datetime.now(UTC)
        )

        await service._on_health_issue(issue)

        escalator.notify_issue_detected.assert_awaited_once_with(issue)
        escalator.dismiss_issue_detected.assert_awaited_once_with("sensor.gone")

    @pytest.mark.asyncio
    async def test_alert_for_monitored_entity_is_kept(self, service: HABossService) -> None:
        tracker = MagicMock()
        tracker.is_entity_monitored = AsyncMock(return_value=True)
        service.state_tracker = tracker
        escalator = AsyncMock()
        service.escalation_manager = escalator
        issue = HealthIssue(
            entity_id="sensor.here", issue_type="unavailable", detected_at=datetime.now(UTC)
        )

        await service._on_health_issue(issue)

        escalator.dismiss_issue_detected.assert_not_awaited()


class TestConfigEntryAlerts:
    """Wiring between the ConfigEntryMonitor callbacks and the escalator."""

    @staticmethod
    def _problem() -> ConfigEntryProblem:
        return ConfigEntryProblem(
            entry_id="01ABC",
            domain="hue",
            title="Hue",
            kind="reauth",
            reason=None,
            since=datetime.now(UTC),
        )

    @pytest.mark.asyncio
    async def test_problem_and_recovery_reach_the_escalator(self, service: HABossService) -> None:
        service.config.notifications.on_issue_detected = True
        escalator = AsyncMock()
        service.escalation_manager = escalator
        problem = self._problem()

        escalator.notify_config_entry_problem.return_value = True

        assert await service._on_config_entry_problem(problem, None) is True
        escalator.notify_config_entry_problem.assert_awaited_with(problem, replace=False)
        await service._on_config_entry_problem(problem, problem)
        escalator.notify_config_entry_problem.assert_awaited_with(problem, replace=True)

        await service._on_config_entry_resolved(problem)
        escalator.dismiss_config_entry_problem.assert_awaited_once_with(problem)

    @pytest.mark.asyncio
    async def test_connect_opens_the_monitors_settling_window(self, service: HABossService) -> None:
        service.config.monitoring.reconnect_settle_seconds = 120
        service.config_entry_monitor = MagicMock()
        await service._on_websocket_connected("2026.12.2")
        service.config_entry_monitor.begin_settling_period.assert_called_once_with(120)

    @pytest.mark.asyncio
    async def test_periodic_check_skips_while_disconnected(self, service: HABossService) -> None:
        monitor = AsyncMock()
        service.config_entry_monitor = monitor
        service.websocket_client = MagicMock()
        service.websocket_client.is_connected.return_value = False
        sleeps = 0

        async def fake_sleep(_seconds: float) -> None:
            nonlocal sleeps
            sleeps += 1
            if sleeps == 2:
                service.websocket_client.is_connected.return_value = True
            if sleeps == 3:
                service._shutdown_event.set()

        with patch("ha_boss.service.main.asyncio.sleep", new=fake_sleep):
            await asyncio.wait_for(service._periodic_config_entry_check(), timeout=5)

        monitor.check.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_periodic_check_stops_without_a_monitor(self, service: HABossService) -> None:
        service.config_entry_monitor = None
        with patch("ha_boss.service.main.asyncio.sleep", new=AsyncMock()):
            await asyncio.wait_for(service._periodic_config_entry_check(), timeout=5)


class TestIssueAlertFlush:
    """Queued entity alerts are sent by a periodic flush (grouped)."""

    @pytest.mark.asyncio
    async def test_periodic_flush_sends_queued_alerts(self, service: HABossService) -> None:
        service.escalation_manager = AsyncMock()
        sleeps = 0

        async def fake_sleep(_seconds: float) -> None:
            nonlocal sleeps
            sleeps += 1
            if sleeps == 2:
                service._shutdown_event.set()

        with patch("ha_boss.service.main.asyncio.sleep", new=fake_sleep):
            await asyncio.wait_for(service._periodic_issue_alert_flush(), timeout=5)

        service.escalation_manager.flush_issue_alerts.assert_awaited()

    @pytest.mark.asyncio
    async def test_periodic_flush_stops_without_an_escalator(self, service: HABossService) -> None:
        service.escalation_manager = None
        with patch("ha_boss.service.main.asyncio.sleep", new=AsyncMock()):
            await asyncio.wait_for(service._periodic_issue_alert_flush(), timeout=5)


class TestShutdownFlush:
    """Shutdown sends the entity alerts still queued."""

    @pytest.mark.asyncio
    async def test_stop_flushes_queued_alerts_before_closing_the_client(
        self, service: HABossService
    ) -> None:
        calls: list[str] = []
        service.escalation_manager = AsyncMock()
        service.escalation_manager.flush_issue_alerts.side_effect = lambda **kw: calls.append(
            f"flush force={kw.get('force')}"
        )
        service.ha_client = AsyncMock()
        service.ha_client.close.side_effect = lambda: calls.append("close")
        await service._stop_components()
        assert calls == ["flush force=True", "close"]

    @pytest.mark.asyncio
    async def test_failed_final_flush_does_not_stop_shutdown(self, service: HABossService) -> None:
        service.escalation_manager = AsyncMock()
        service.escalation_manager.flush_issue_alerts.side_effect = RuntimeError("HA down")
        service.ha_client = AsyncMock()
        await service._stop_components()
        service.ha_client.close.assert_awaited_once()


class TestConfigEntriesUnavailable:
    """Losing integration monitoring resets it and releases held entity-alert pushes."""

    def test_resets_the_monitor_and_releases_held_pushes(self, service: HABossService) -> None:
        service.config_entry_monitor = MagicMock()
        service.escalation_manager = MagicMock()
        service._on_config_entries_unavailable()
        service.config_entry_monitor.reset.assert_called_once()
        service.escalation_manager.forget_integration_problems.assert_called_once()

    def test_without_components(self, service: HABossService) -> None:
        service.config_entry_monitor = None
        service.escalation_manager = None
        service._on_config_entries_unavailable()


class TestRepairsAlerts:
    """Wiring between the RepairsMonitor callbacks and the escalator."""

    @pytest.mark.asyncio
    async def test_issue_and_clearing_reach_the_escalator(self, service: HABossService) -> None:
        from ha_boss.core.types import RepairIssue

        service.config.notifications.on_issue_detected = True
        escalator = AsyncMock()
        escalator.notify_repair_issue.return_value = False
        service.escalation_manager = escalator
        issue = RepairIssue(domain="hue", issue_id="x", severity="error", title="X")

        assert await service._on_repair_issue(issue) is False
        escalator.notify_repair_issue.assert_awaited_once_with(issue)
        await service._on_repair_resolved(issue)
        escalator.dismiss_repair_issue.assert_awaited_once_with(issue)

        service.config.notifications.on_issue_detected = False
        await service._on_repair_resolved(issue)
        escalator.dismiss_repair_issue.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_connect_opens_the_monitors_settling_window(self, service: HABossService) -> None:
        service.config.monitoring.reconnect_settle_seconds = 120
        service.repairs_monitor = MagicMock()
        await service._on_websocket_connected("2026.12.3")
        service.repairs_monitor.begin_settling_period.assert_called_once_with(120)

    @pytest.mark.asyncio
    async def test_periodic_check_skips_while_disconnected(self, service: HABossService) -> None:
        monitor = AsyncMock()
        service.repairs_monitor = monitor
        service.websocket_client = MagicMock()
        service.websocket_client.is_connected.return_value = False
        sleeps = 0

        async def fake_sleep(_seconds: float) -> None:
            nonlocal sleeps
            sleeps += 1
            if sleeps == 2:
                service.websocket_client.is_connected.return_value = True
            if sleeps == 3:
                service._shutdown_event.set()

        with patch("ha_boss.service.main.asyncio.sleep", new=fake_sleep):
            await asyncio.wait_for(service._periodic_repairs_check(), timeout=5)

        monitor.check.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_periodic_check_stops_without_a_monitor(self, service: HABossService) -> None:
        service.repairs_monitor = None
        with patch("ha_boss.service.main.asyncio.sleep", new=AsyncMock()):
            await asyncio.wait_for(service._periodic_repairs_check(), timeout=5)
