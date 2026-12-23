"""Tests for health_monitor module."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ha_boss.core.config import Config, HomeAssistantConfig, MonitoringConfig
from ha_boss.core.database import Database
from ha_boss.core.exceptions import DatabaseError
from ha_boss.core.types import EntityUser
from ha_boss.discovery.integration_classifier import IntegrationClassifier
from ha_boss.monitoring.health_monitor import (
    HealthIssue,
    HealthMonitor,
    create_health_monitor,
)
from ha_boss.monitoring.state_tracker import EntityState, StateTracker
from ha_boss.service.main import HABossService


@pytest.fixture
def mock_config() -> Config:
    """Create a mock configuration."""
    config = MagicMock(spec=Config)
    config.monitoring = MonitoringConfig(
        include=[],
        exclude=["sensor.time*", "sensor.date*"],
        grace_period_seconds=300,  # 5 minutes
        stale_threshold_seconds=3600,  # 1 hour
    )
    config.home_assistant = MagicMock(spec=HomeAssistantConfig)
    return config


@pytest.fixture
async def mock_database() -> Database:
    """Create a mock database."""
    db = MagicMock(spec=Database)
    db.async_session = MagicMock()
    return db


@pytest.fixture
async def mock_state_tracker() -> StateTracker:
    """Create a mock state tracker."""
    tracker = MagicMock(spec=StateTracker)
    tracker.entity_discovery = None  # discovery off unless a test opts in
    tracker.get_all_states = AsyncMock(return_value={})
    tracker.get_state = AsyncMock(return_value=None)
    return tracker


@pytest.fixture
async def health_monitor(
    mock_config: Config, mock_database: Database, mock_state_tracker: StateTracker
) -> HealthMonitor:
    """Create a health monitor instance."""
    return HealthMonitor(mock_config, mock_database, mock_state_tracker)


class TestHealthIssue:
    """Tests for HealthIssue class."""

    def test_health_issue_initialization(self) -> None:
        """Test HealthIssue initialization."""
        now = datetime.now(UTC)
        issue = HealthIssue(
            entity_id="sensor.test",
            issue_type="unavailable",
            detected_at=now,
            details={"state": "unavailable"},
        )

        assert issue.entity_id == "sensor.test"
        assert issue.issue_type == "unavailable"
        assert issue.detected_at == now
        assert issue.details == {"state": "unavailable"}

    def test_health_issue_repr(self) -> None:
        """Test HealthIssue string representation."""
        now = datetime.now(UTC)
        issue = HealthIssue(
            entity_id="sensor.test",
            issue_type="unavailable",
            detected_at=now,
        )

        repr_str = repr(issue)
        assert "sensor.test" in repr_str
        assert "unavailable" in repr_str


class TestHealthMonitorDetection:
    """Tests for issue detection logic."""

    def test_detect_unavailable(self, health_monitor: HealthMonitor) -> None:
        """Test detection of unavailable entity."""
        entity_state = EntityState(
            entity_id="sensor.test",
            state="unavailable",
            last_updated=datetime.now(UTC),
        )

        issue_type = health_monitor._detect_issue_type(entity_state)
        assert issue_type == "unavailable"

    def test_detect_unknown(self, health_monitor: HealthMonitor) -> None:
        """Test detection of unknown entity."""
        entity_state = EntityState(
            entity_id="sensor.test",
            state="unknown",
            last_updated=datetime.now(UTC),
        )

        issue_type = health_monitor._detect_issue_type(entity_state)
        assert issue_type == "unknown"

    def test_detect_stale(self, health_monitor: HealthMonitor) -> None:
        """An opted-in entity with no state change past the threshold is stale."""
        health_monitor.config.monitoring.stale_entities = ["sensor.test"]
        # Entity not updated for 2 hours (threshold is 1 hour)
        old_time = datetime.now(UTC) - timedelta(hours=2)
        entity_state = EntityState(
            entity_id="sensor.test",
            state="active",
            last_updated=old_time,
        )

        issue_type = health_monitor._detect_issue_type(entity_state)
        assert issue_type == "stale"

    def test_stale_check_is_opt_in(self, health_monitor: HealthMonitor) -> None:
        """Without a stale_entities match, an old last_updated is not an issue.

        HA only bumps last_updated on a state change, so a light left on for hours
        is healthy, not stale.
        """
        health_monitor.config.monitoring.stale_entities = []
        entity_state = EntityState(
            entity_id="light.porch",
            state="on",
            last_updated=datetime.now(UTC) - timedelta(days=3),
        )

        assert health_monitor._detect_issue_type(entity_state) is None

    def test_stale_entities_patterns(self, health_monitor: HealthMonitor) -> None:
        health_monitor.config.monitoring.stale_entities = ["sensor.ups_*"]
        old = datetime.now(UTC) - timedelta(hours=2)

        ups = EntityState(entity_id="sensor.ups_status", state="online", last_updated=old)
        other = EntityState(entity_id="sensor.battery", state="100", last_updated=old)

        assert health_monitor._detect_issue_type(ups) == "stale"
        assert health_monitor._detect_issue_type(other) is None

    def test_unavailable_and_unknown_do_not_need_opt_in(
        self, health_monitor: HealthMonitor
    ) -> None:
        health_monitor.config.monitoring.stale_entities = []
        now = datetime.now(UTC)

        unavailable = EntityState(entity_id="light.a", state="unavailable", last_updated=now)
        unknown = EntityState(entity_id="sensor.b", state="unknown", last_updated=now)

        assert health_monitor._detect_issue_type(unavailable) == "unavailable"
        assert health_monitor._detect_issue_type(unknown) == "unknown"

    def test_detect_healthy(self, health_monitor: HealthMonitor) -> None:
        """Test detection when entity is healthy."""
        entity_state = EntityState(
            entity_id="sensor.test",
            state="active",
            last_updated=datetime.now(UTC),
        )

        issue_type = health_monitor._detect_issue_type(entity_state)
        assert issue_type is None

    def test_unavailable_ok_suppresses_unavailable(self, health_monitor: HealthMonitor) -> None:
        """An entity in unavailable_ok is healthy when unavailable (e.g. TV off)."""
        health_monitor.config.monitoring.unavailable_ok = ["media_player.lg_webos_tv_oled65c8pua"]
        entity_state = EntityState(
            entity_id="media_player.lg_webos_tv_oled65c8pua",
            state="unavailable",
            last_updated=datetime.now(UTC),
        )

        assert health_monitor._detect_issue_type(entity_state) is None

    def test_unavailable_ok_also_suppresses_stale(self, health_monitor: HealthMonitor) -> None:
        """A powered-off unavailable_ok entity stops updating; it must not be flagged stale."""
        health_monitor.config.monitoring.unavailable_ok = ["media_player.*"]
        old_time = datetime.now(UTC) - timedelta(hours=2)
        entity_state = EntityState(
            entity_id="media_player.lg_webos_tv_oled65c8pua",
            state="unavailable",
            last_updated=old_time,
        )

        assert health_monitor._detect_issue_type(entity_state) is None

    def test_unavailable_ok_does_not_affect_other_entities(
        self, health_monitor: HealthMonitor
    ) -> None:
        """unavailable_ok must not suppress unavailable for non-matching entities."""
        health_monitor.config.monitoring.unavailable_ok = ["media_player.lg_webos_tv_oled65c8pua"]
        entity_state = EntityState(
            entity_id="light.back_patio",
            state="unavailable",
            last_updated=datetime.now(UTC),
        )

        assert health_monitor._detect_issue_type(entity_state) == "unavailable"

    def test_unavailable_ok_also_suppresses_unknown(self, health_monitor: HealthMonitor) -> None:
        """A device whose 'unavailable' is expected must not alert just for reporting unknown."""
        health_monitor.config.monitoring.unavailable_ok = ["media_player.*"]
        now = datetime.now(UTC)
        tv = EntityState(entity_id="media_player.tv", state="unknown", last_updated=now)
        other = EntityState(entity_id="sensor.b", state="unknown", last_updated=now)

        assert health_monitor._detect_issue_type(tv) is None
        assert health_monitor._detect_issue_type(other) == "unknown"

    @pytest.mark.parametrize("entity_id", ["button.restart_router", "scene.movie_night"])
    def test_unknown_ok_domains_suppress_unknown(
        self, health_monitor: HealthMonitor, entity_id: str
    ) -> None:
        """Stateless domains stay 'unknown' until first used; that is not an issue."""
        state = EntityState(entity_id=entity_id, state="unknown", last_updated=datetime.now(UTC))
        assert health_monitor._detect_issue_type(state) is None

    def test_unknown_ok_domains_do_not_suppress_unavailable(
        self, health_monitor: HealthMonitor
    ) -> None:
        """A button that goes unavailable is still a real problem."""
        state = EntityState(
            entity_id="button.restart_router", state="unavailable", last_updated=datetime.now(UTC)
        )
        assert health_monitor._detect_issue_type(state) == "unavailable"

    def test_unknown_ok_domains_override(self, health_monitor: HealthMonitor) -> None:
        """A user-set unknown_ok_domains replaces the default list."""
        health_monitor.config.monitoring.unknown_ok_domains = ["sensor"]
        now = datetime.now(UTC)
        sensor = EntityState(entity_id="sensor.x", state="unknown", last_updated=now)
        button = EntityState(entity_id="button.x", state="unknown", last_updated=now)

        assert health_monitor._detect_issue_type(sensor) is None
        assert health_monitor._detect_issue_type(button) == "unknown"


class TestHealthMonitorGracePeriod:
    """Tests for grace period handling."""

    @pytest.mark.asyncio
    async def test_grace_period_not_elapsed(self, health_monitor: HealthMonitor) -> None:
        """Test that issue is not reported during grace period."""
        entity_state = EntityState(
            entity_id="sensor.test",
            state="unavailable",
            last_updated=datetime.now(UTC),
        )

        callback = AsyncMock()
        health_monitor.on_issue_detected = callback

        with patch.object(health_monitor, "_persist_health_event", new_callable=AsyncMock):
            # First check - starts tracking
            await health_monitor._handle_detected_issue(entity_state, "unavailable")
            callback.assert_not_called()

            # Second check - still in grace period
            await health_monitor._handle_detected_issue(entity_state, "unavailable")
            callback.assert_not_called()

    @pytest.mark.asyncio
    async def test_grace_period_elapsed(self, health_monitor: HealthMonitor) -> None:
        """Test that issue is reported after grace period."""
        entity_state = EntityState(
            entity_id="sensor.test",
            state="unavailable",
            last_updated=datetime.now(UTC),
        )

        callback = AsyncMock()
        health_monitor.on_issue_detected = callback

        # Simulate issue detected 10 minutes ago (grace period is 5 minutes)
        past_time = datetime.now(UTC) - timedelta(minutes=10)
        health_monitor._issue_tracker["sensor.test"] = ("unavailable", past_time)

        with patch.object(health_monitor, "_persist_health_event", new_callable=AsyncMock):
            await health_monitor._handle_detected_issue(entity_state, "unavailable")

            # Should report issue now
            callback.assert_called_once()
            assert "sensor.test" in health_monitor._reported_issues

    @pytest.mark.asyncio
    async def test_grace_period_reset_on_type_change(self, health_monitor: HealthMonitor) -> None:
        """Grace period resets when the issue changes kind (unavailable -> stale)."""
        entity_state = EntityState(
            entity_id="sensor.test",
            state="on",
            last_updated=datetime.now(UTC) - timedelta(hours=2),
        )

        # Start tracking unavailable
        past_time = datetime.now(UTC) - timedelta(minutes=10)
        health_monitor._issue_tracker["sensor.test"] = ("unavailable", past_time)

        callback = AsyncMock()
        health_monitor.on_issue_detected = callback

        with patch.object(health_monitor, "_persist_health_event", new_callable=AsyncMock):
            # Now detect stale (different kind of issue)
            await health_monitor._handle_detected_issue(entity_state, "stale")

            # Should NOT report because grace period reset
            callback.assert_not_called()

            # Should be tracking new issue type with current time
            tracked_type, first_detected = health_monitor._issue_tracker["sensor.test"]
            assert tracked_type == "stale"
            assert first_detected > past_time

    @pytest.mark.asyncio
    async def test_unknown_unavailable_flip_keeps_grace_clock(
        self, health_monitor: HealthMonitor
    ) -> None:
        """unavailable <-> unknown is one episode: flapping must not restart grace."""
        past_time = datetime.now(UTC) - timedelta(minutes=10)
        health_monitor._issue_tracker["sensor.test"] = ("unavailable", past_time)

        callback = AsyncMock()
        health_monitor.on_issue_detected = callback

        unknown = EntityState(
            entity_id="sensor.test", state="unknown", last_updated=datetime.now(UTC)
        )
        with patch.object(health_monitor, "_persist_health_event", new_callable=AsyncMock):
            await health_monitor._handle_detected_issue(unknown, "unknown")

        # Grace (300s) counted from the first unavailable, so this reports now
        callback.assert_awaited_once()
        issue = callback.await_args.args[0]
        assert issue.issue_type == "unknown"
        assert issue.detected_at == past_time
        assert health_monitor._issue_tracker["sensor.test"] == ("unknown", past_time)

    @pytest.mark.asyncio
    async def test_flapping_inside_grace_does_not_reset_clock(
        self, health_monitor: HealthMonitor
    ) -> None:
        """Flips before grace elapses keep the original first-detected time."""
        start = datetime.now(UTC) - timedelta(seconds=100)
        health_monitor._issue_tracker["sensor.test"] = ("unknown", start)
        callback = AsyncMock()
        health_monitor.on_issue_detected = callback

        with patch.object(health_monitor, "_persist_health_event", new_callable=AsyncMock):
            for state in ("unavailable", "unknown", "unavailable"):
                await health_monitor.check_entity_state(
                    EntityState(entity_id="sensor.test", state=state, last_updated=start)
                )

        callback.assert_not_called()  # still inside the 300s grace
        assert health_monitor._issue_tracker["sensor.test"] == ("unavailable", start)


class TestHealthMonitorCloud:
    """Tests for cloud (internet-dependent) entity handling."""

    def _cloud_monitor(
        self,
        mock_config: Config,
        mock_database: Database,
        mock_state_tracker: StateTracker,
        cloud_ids: set[str],
    ) -> HealthMonitor:
        classifier = MagicMock(spec=IntegrationClassifier)
        classifier.is_cloud.side_effect = lambda eid: eid in cloud_ids
        classifier.integration_url_for.return_value = None
        classifier.device_for.return_value = None
        classifier.config_entry_for.return_value = None
        return HealthMonitor(
            mock_config,
            mock_database,
            mock_state_tracker,
            integration_classifier=classifier,
        )

    def test_is_cloud_without_classifier_is_false(self, health_monitor: HealthMonitor) -> None:
        """No classifier wired → nothing is treated as cloud."""
        assert health_monitor._is_cloud("media_player.tv") is False

    def test_is_cloud_delegates_to_classifier(
        self, mock_config, mock_database, mock_state_tracker
    ) -> None:
        monitor = self._cloud_monitor(
            mock_config, mock_database, mock_state_tracker, {"media_player.tv"}
        )
        assert monitor._is_cloud("media_player.tv") is True
        assert monitor._is_cloud("light.kitchen") is False

    @pytest.mark.asyncio
    async def test_check_entity_now_stamps_is_cloud(
        self, mock_config, mock_database, mock_state_tracker
    ) -> None:
        mock_state_tracker.get_state = AsyncMock(
            return_value=EntityState(
                entity_id="media_player.tv", state="unavailable", last_updated=datetime.now(UTC)
            )
        )
        monitor = self._cloud_monitor(
            mock_config, mock_database, mock_state_tracker, {"media_player.tv"}
        )
        issue = await monitor.check_entity_now("media_player.tv")
        assert issue is not None
        assert issue.is_cloud is True

    @pytest.mark.asyncio
    async def test_cloud_entity_not_reported_before_cloud_grace(
        self, mock_config, mock_database, mock_state_tracker
    ) -> None:
        """A cloud entity uses the longer cloud grace (900s), not the 300s default."""
        monitor = self._cloud_monitor(
            mock_config, mock_database, mock_state_tracker, {"media_player.tv"}
        )
        entity_state = EntityState(
            entity_id="media_player.tv", state="unavailable", last_updated=datetime.now(UTC)
        )
        callback = AsyncMock()
        monitor.on_issue_detected = callback

        # Detected 8 minutes ago: past the 300s default grace, but within the 900s cloud grace.
        monitor._issue_tracker["media_player.tv"] = (
            "unavailable",
            datetime.now(UTC) - timedelta(minutes=8),
        )
        with patch.object(monitor, "_persist_health_event", new_callable=AsyncMock):
            await monitor._handle_detected_issue(entity_state, "unavailable")
            callback.assert_not_called()  # still within cloud grace

    @pytest.mark.asyncio
    async def test_cloud_entity_reported_after_cloud_grace(
        self, mock_config, mock_database, mock_state_tracker
    ) -> None:
        monitor = self._cloud_monitor(
            mock_config, mock_database, mock_state_tracker, {"media_player.tv"}
        )
        entity_state = EntityState(
            entity_id="media_player.tv", state="unavailable", last_updated=datetime.now(UTC)
        )
        callback = AsyncMock()
        monitor.on_issue_detected = callback

        # Detected 20 minutes ago: past the 900s cloud grace.
        monitor._issue_tracker["media_player.tv"] = (
            "unavailable",
            datetime.now(UTC) - timedelta(minutes=20),
        )
        with patch.object(monitor, "_persist_health_event", new_callable=AsyncMock):
            await monitor._handle_detected_issue(entity_state, "unavailable")
            callback.assert_called_once()
            issue = callback.call_args.args[0]
            assert issue.is_cloud is True


class TestHealthMonitorIntegrationUrl:
    """Tests for stamping the integration link onto health issues."""

    _URL = "/config/integrations/integration/hue?config_entry=abc"

    def _monitor(
        self, mock_config: Config, mock_database: Database, mock_state_tracker: StateTracker
    ) -> HealthMonitor:
        classifier = MagicMock(spec=IntegrationClassifier)
        classifier.is_cloud.return_value = False
        classifier.device_for.return_value = None
        classifier.config_entry_for.return_value = None
        classifier.integration_url_for.side_effect = lambda eid: (
            self._URL if eid == "light.kitchen" else None
        )
        return HealthMonitor(
            mock_config, mock_database, mock_state_tracker, integration_classifier=classifier
        )

    def test_integration_url_without_classifier_is_none(
        self, health_monitor: HealthMonitor
    ) -> None:
        assert health_monitor._integration_url("light.kitchen") is None

    @pytest.mark.asyncio
    async def test_reported_issue_carries_integration_url(
        self, mock_config, mock_database, mock_state_tracker
    ) -> None:
        monitor = self._monitor(mock_config, mock_database, mock_state_tracker)
        callback = AsyncMock()
        monitor.on_issue_detected = callback
        entity_state = EntityState(
            entity_id="light.kitchen", state="unavailable", last_updated=datetime.now(UTC)
        )
        monitor._issue_tracker["light.kitchen"] = (
            "unavailable",
            datetime.now(UTC) - timedelta(minutes=20),
        )
        with patch.object(monitor, "_persist_health_event", new_callable=AsyncMock):
            await monitor._handle_detected_issue(entity_state, "unavailable")
        callback.assert_called_once()
        assert callback.call_args.args[0].integration_url == self._URL

    @pytest.mark.asyncio
    async def test_check_entity_now_unknown_integration_url_is_none(
        self, mock_config, mock_database, mock_state_tracker
    ) -> None:
        mock_state_tracker.get_state = AsyncMock(
            return_value=EntityState(
                entity_id="sensor.other", state="unavailable", last_updated=datetime.now(UTC)
            )
        )
        monitor = self._monitor(mock_config, mock_database, mock_state_tracker)
        issue = await monitor.check_entity_now("sensor.other")
        assert issue is not None
        assert issue.integration_url is None


class TestHealthMonitorRecovery:
    """Tests for entity recovery handling."""

    @pytest.mark.asyncio
    async def test_recovery_during_grace_period(self, health_monitor: HealthMonitor) -> None:
        """Test recovery during grace period (no report)."""
        entity_state = EntityState(
            entity_id="sensor.test",
            state="active",
            last_updated=datetime.now(UTC),
        )

        # Track issue that hasn't been reported yet
        health_monitor._issue_tracker["sensor.test"] = ("unavailable", datetime.now(UTC))

        with patch.object(
            health_monitor, "_persist_health_event", new_callable=AsyncMock
        ) as mock_persist:
            await health_monitor._handle_recovery(entity_state)

            # Should remove from tracking
            assert "sensor.test" not in health_monitor._issue_tracker

            # Should NOT persist recovery event
            mock_persist.assert_not_called()

    @pytest.mark.asyncio
    async def test_recovery_after_reporting(self, health_monitor: HealthMonitor) -> None:
        """Test recovery after issue was reported."""
        entity_state = EntityState(
            entity_id="sensor.test",
            state="active",
            last_updated=datetime.now(UTC),
        )

        # Track reported issue
        past_time = datetime.now(UTC) - timedelta(minutes=10)
        health_monitor._issue_tracker["sensor.test"] = ("unavailable", past_time)
        health_monitor._reported_issues.add("sensor.test")

        with patch.object(
            health_monitor, "_persist_health_event", new_callable=AsyncMock
        ) as mock_persist:
            await health_monitor._handle_recovery(entity_state)

            # Should remove from both trackers
            assert "sensor.test" not in health_monitor._issue_tracker
            assert "sensor.test" not in health_monitor._reported_issues

            # Should persist recovery event
            mock_persist.assert_called_once()
            issue = mock_persist.call_args[0][0]
            assert issue.issue_type == "recovered"
            assert issue.entity_id == "sensor.test"


class TestHealthMonitorFiltering:
    """Tests for entity include/exclude filtering."""

    def test_should_monitor_no_patterns(self, health_monitor: HealthMonitor) -> None:
        """Test monitoring with no include/exclude patterns."""
        health_monitor.config.monitoring.include = []
        health_monitor.config.monitoring.exclude = []

        assert health_monitor._should_monitor_entity("sensor.temperature") is True
        assert health_monitor._should_monitor_entity("binary_sensor.door") is True

    def test_should_monitor_exclude_pattern(self, health_monitor: HealthMonitor) -> None:
        """Test exclude patterns."""
        health_monitor.config.monitoring.include = []
        health_monitor.config.monitoring.exclude = ["sensor.time*", "sensor.date*"]

        assert health_monitor._should_monitor_entity("sensor.temperature") is True
        assert health_monitor._should_monitor_entity("sensor.time") is False
        assert health_monitor._should_monitor_entity("sensor.date_today") is False

    def test_should_monitor_include_pattern(self, health_monitor: HealthMonitor) -> None:
        """Without discovery, a non-empty include limits monitoring (unchanged behaviour)."""
        health_monitor.config.monitoring.include = ["sensor.*", "binary_sensor.*"]
        health_monitor.config.monitoring.exclude = []

        assert health_monitor._should_monitor_entity("sensor.temperature") is True
        assert health_monitor._should_monitor_entity("binary_sensor.door") is True
        assert health_monitor._should_monitor_entity("light.bedroom") is False

    def test_should_monitor_include_and_exclude(self, health_monitor: HealthMonitor) -> None:
        """Test include and exclude patterns together."""
        health_monitor.config.monitoring.include = ["sensor.*"]
        health_monitor.config.monitoring.exclude = ["sensor.time*"]

        assert health_monitor._should_monitor_entity("sensor.temperature") is True
        assert health_monitor._should_monitor_entity("sensor.time") is False
        assert health_monitor._should_monitor_entity("light.bedroom") is False

    def test_include_does_not_narrow_discovery_scoped_tracker(
        self, health_monitor: HealthMonitor
    ) -> None:
        """With discovery on, include already ADDED its matches; it is not an allowlist.

        A discovered entity that matches no include pattern must still be monitored.
        """
        health_monitor.state_tracker.entity_discovery = MagicMock()
        health_monitor.config.monitoring.include = ["input_boolean.*"]
        health_monitor.config.monitoring.exclude = ["sensor.time*"]

        assert health_monitor._should_monitor_entity("light.bedroom") is True
        assert health_monitor._should_monitor_entity("input_boolean.guest") is True
        # exclude still applies everywhere
        assert health_monitor._should_monitor_entity("sensor.time") is False


class TestHealthMonitorPersistence:
    """Tests for database persistence."""

    @pytest.mark.asyncio
    async def test_persist_health_event(
        self, health_monitor: HealthMonitor, mock_database: Database
    ) -> None:
        """Test persisting health event to database."""
        # Mock session
        mock_session = MagicMock()
        mock_session.add = MagicMock()
        mock_session.commit = AsyncMock()
        mock_database.async_session.return_value.__aenter__.return_value = mock_session

        issue = HealthIssue(
            entity_id="sensor.test",
            issue_type="unavailable",
            detected_at=datetime.now(UTC),
        )

        await health_monitor._persist_health_event(issue)

        mock_session.add.assert_called_once()
        mock_session.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_persist_health_event_database_error(
        self, health_monitor: HealthMonitor, mock_database: Database
    ) -> None:
        """Test handling database error during persist."""
        # Mock session to raise error
        mock_session = MagicMock()
        mock_session.add = MagicMock(side_effect=Exception("Database error"))
        mock_database.async_session.return_value.__aenter__.return_value = mock_session

        issue = HealthIssue(
            entity_id="sensor.test",
            issue_type="unavailable",
            detected_at=datetime.now(UTC),
        )

        with pytest.raises(DatabaseError):
            await health_monitor._persist_health_event(issue)


class TestHealthMonitorLifecycle:
    """Tests for monitor start/stop lifecycle."""

    @pytest.mark.asyncio
    async def test_start_monitor(self, health_monitor: HealthMonitor) -> None:
        """Test starting health monitor."""
        with patch.object(health_monitor, "_monitor_loop", new_callable=AsyncMock):
            await health_monitor.start()

            assert health_monitor._running is True
            assert health_monitor._monitor_task is not None

    @pytest.mark.asyncio
    async def test_start_logs_stale_detection_off(
        self, health_monitor: HealthMonitor, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Startup says when stale detection is off, so the opt-in change is noticed."""
        health_monitor.config.monitoring.stale_entities = []
        with (
            caplog.at_level("INFO", logger="ha_boss.monitoring.health_monitor"),
            patch.object(health_monitor, "_monitor_loop", new_callable=AsyncMock),
        ):
            await health_monitor.start()
            await health_monitor.stop()

        assert "Stale detection off (monitoring.stale_entities is empty)" in caplog.text

    @pytest.mark.asyncio
    async def test_start_logs_stale_detection_patterns(
        self, health_monitor: HealthMonitor, caplog: pytest.LogCaptureFixture
    ) -> None:
        health_monitor.config.monitoring.stale_entities = ["sensor.ups_*"]
        health_monitor.config.monitoring.stale_threshold_seconds = 3600
        with (
            caplog.at_level("INFO", logger="ha_boss.monitoring.health_monitor"),
            patch.object(health_monitor, "_monitor_loop", new_callable=AsyncMock),
        ):
            await health_monitor.start()
            await health_monitor.stop()

        assert "Stale detection on for 1 pattern(s)" in caplog.text
        assert "sensor.ups_*" in caplog.text

    @pytest.mark.asyncio
    async def test_stop_monitor(self, health_monitor: HealthMonitor) -> None:
        """Test stopping health monitor."""
        # Start monitor first
        with patch.object(health_monitor, "_monitor_loop", new_callable=AsyncMock):
            await health_monitor.start()

        # Now stop it
        await health_monitor.stop()

        assert health_monitor._running is False

    @pytest.mark.asyncio
    async def test_check_entity_now(
        self, health_monitor: HealthMonitor, mock_state_tracker: StateTracker
    ) -> None:
        """Test manual entity health check."""
        # Mock an unavailable entity
        entity_state = EntityState(
            entity_id="sensor.test",
            state="unavailable",
            last_updated=datetime.now(UTC),
        )
        mock_state_tracker.get_state = AsyncMock(return_value=entity_state)

        issue = await health_monitor.check_entity_now("sensor.test")

        assert issue is not None
        assert issue.entity_id == "sensor.test"
        assert issue.issue_type == "unavailable"

    @pytest.mark.asyncio
    async def test_check_entity_now_healthy(
        self, health_monitor: HealthMonitor, mock_state_tracker: StateTracker
    ) -> None:
        """Test manual check of healthy entity."""
        # Mock a healthy entity
        entity_state = EntityState(
            entity_id="sensor.test",
            state="active",
            last_updated=datetime.now(UTC),
        )
        mock_state_tracker.get_state = AsyncMock(return_value=entity_state)

        issue = await health_monitor.check_entity_now("sensor.test")

        assert issue is None

    @pytest.mark.asyncio
    async def test_check_entity_now_nonexistent(
        self, health_monitor: HealthMonitor, mock_state_tracker: StateTracker
    ) -> None:
        """Test manual check of non-existent entity."""
        mock_state_tracker.get_state = AsyncMock(return_value=None)

        issue = await health_monitor.check_entity_now("sensor.nonexistent")

        assert issue is None


class TestCreateHealthMonitor:
    """Tests for create_health_monitor factory function."""

    @pytest.mark.asyncio
    async def test_create_health_monitor(
        self,
        mock_config: Config,
        mock_database: Database,
        mock_state_tracker: StateTracker,
    ) -> None:
        """Test creating and starting health monitor."""
        with patch.object(HealthMonitor, "_monitor_loop", new_callable=AsyncMock):
            monitor = await create_health_monitor(mock_config, mock_database, mock_state_tracker)

            assert isinstance(monitor, HealthMonitor)
            assert monitor._running is True

    @pytest.mark.asyncio
    async def test_create_health_monitor_with_callback(
        self,
        mock_config: Config,
        mock_database: Database,
        mock_state_tracker: StateTracker,
    ) -> None:
        """Test creating health monitor with callback."""
        callback = AsyncMock()

        with patch.object(HealthMonitor, "_monitor_loop", new_callable=AsyncMock):
            monitor = await create_health_monitor(
                mock_config, mock_database, mock_state_tracker, on_issue_detected=callback
            )

            assert monitor.on_issue_detected == callback


def _unavailable(entity_id: str = "sensor.test") -> EntityState:
    """An entity in an unhealthy state, updated just now."""
    return EntityState(
        entity_id=entity_id,
        state="unavailable",
        last_updated=datetime.now(UTC),
    )


def _healthy(entity_id: str = "sensor.test") -> EntityState:
    """An entity in a healthy state, updated just now."""
    return EntityState(
        entity_id=entity_id,
        state="on",
        last_updated=datetime.now(UTC),
    )


class TestCheckEntityState:
    """The event-driven path must honour grace, dedup, and persistence."""

    @pytest.mark.asyncio
    async def test_does_not_report_inside_grace_period(self, health_monitor: HealthMonitor) -> None:
        """A blip must not alert.

        Regression: state updates used to run check_entity_now(), which bypasses
        the grace period — a Home Assistant restart alerted on every entity.
        """
        reported: list[HealthIssue] = []

        async def on_issue(issue: HealthIssue) -> None:
            reported.append(issue)

        health_monitor.on_issue_detected = on_issue

        with patch.object(health_monitor, "_persist_health_event", new_callable=AsyncMock):
            # Several updates in quick succession, all well inside the 300s grace
            for _ in range(5):
                await health_monitor.check_entity_state(_unavailable())

        assert reported == []

    @pytest.mark.asyncio
    async def test_reports_once_after_grace_elapses(self, health_monitor: HealthMonitor) -> None:
        """After grace, report exactly once no matter how many updates arrive."""
        reported: list[HealthIssue] = []

        async def on_issue(issue: HealthIssue) -> None:
            reported.append(issue)

        health_monitor.on_issue_detected = on_issue

        with patch.object(health_monitor, "_persist_health_event", new_callable=AsyncMock):
            await health_monitor.check_entity_state(_unavailable())
            # Backdate first detection past the grace period
            health_monitor._issue_tracker["sensor.test"] = (
                "unavailable",
                datetime.now(UTC) - timedelta(seconds=400),
            )
            for _ in range(5):
                await health_monitor.check_entity_state(_unavailable())

        assert len(reported) == 1
        assert reported[0].issue_type == "unavailable"

    @pytest.mark.asyncio
    async def test_reported_issue_is_persisted(self, health_monitor: HealthMonitor) -> None:
        """Every reported issue lands in health_events.

        Regression: the bypass path never persisted, so the table stayed empty
        and `haboss status` reported zero issues through a week of alerts.
        """
        with patch.object(
            health_monitor, "_persist_health_event", new_callable=AsyncMock
        ) as mock_persist:
            await health_monitor.check_entity_state(_unavailable())
            health_monitor._issue_tracker["sensor.test"] = (
                "unavailable",
                datetime.now(UTC) - timedelta(seconds=400),
            )
            await health_monitor.check_entity_state(_unavailable())

        mock_persist.assert_awaited_once()
        assert mock_persist.await_args.args[0].issue_type == "unavailable"

    @pytest.mark.asyncio
    async def test_skips_excluded_entities(self, health_monitor: HealthMonitor) -> None:
        """Excluded entities never enter the pipeline."""
        with patch.object(health_monitor, "_persist_health_event", new_callable=AsyncMock):
            await health_monitor.check_entity_state(_unavailable("sensor.time_utc"))

        assert health_monitor._issue_tracker == {}


class TestRecoveryNotifiesService:
    """Recovery has to reach the service or the alert never clears."""

    @pytest.mark.asyncio
    async def test_recovery_invokes_callback(self, health_monitor: HealthMonitor) -> None:
        """Regression: recovery only persisted, so notifications stayed up forever."""
        reported: list[HealthIssue] = []

        async def on_issue(issue: HealthIssue) -> None:
            reported.append(issue)

        health_monitor.on_issue_detected = on_issue
        health_monitor._issue_tracker["sensor.test"] = (
            "unavailable",
            datetime.now(UTC) - timedelta(seconds=400),
        )
        health_monitor._reported_issues.add("sensor.test")

        with patch.object(health_monitor, "_persist_health_event", new_callable=AsyncMock):
            await health_monitor.check_entity_state(_healthy())

        assert [i.issue_type for i in reported] == ["recovered"]
        assert "sensor.test" not in health_monitor._reported_issues

    @pytest.mark.asyncio
    async def test_unknown_reported_after_grace_then_recovers(
        self, health_monitor: HealthMonitor
    ) -> None:
        """'unknown' runs the same grace → report → recovery lifecycle as 'unavailable'."""
        reported: list[HealthIssue] = []

        async def on_issue(issue: HealthIssue) -> None:
            reported.append(issue)

        health_monitor.on_issue_detected = on_issue
        unknown = EntityState(
            entity_id="sensor.test", state="unknown", last_updated=datetime.now(UTC)
        )

        with patch.object(health_monitor, "_persist_health_event", new_callable=AsyncMock):
            await health_monitor.check_entity_state(unknown)
            assert reported == []  # inside grace
            health_monitor._issue_tracker["sensor.test"] = (
                "unknown",
                datetime.now(UTC) - timedelta(seconds=400),
            )
            await health_monitor.check_entity_state(unknown)
            await health_monitor.check_entity_state(unknown)  # deduped
            await health_monitor.check_entity_state(_healthy())

        assert [i.issue_type for i in reported] == ["unknown", "recovered"]
        assert reported[1].details["previous_issue"] == "unknown"

    @pytest.mark.asyncio
    async def test_unknown_then_unavailable_alerts_once_and_dismisses_once(
        self, health_monitor: HealthMonitor
    ) -> None:
        """Reported as unknown, then unavailable: one alert, then one dismissal.

        Drives the monitor's real callback into the service handler so the
        escalator calls are what a user would actually see.
        """
        service = HABossService(
            Config(home_assistant={"url": "http://localhost:8123", "token": "test_token"})
        )
        escalation = AsyncMock()
        service.escalation_manager = escalation

        async def on_issue(issue: HealthIssue) -> None:
            await service._on_health_issue(issue)

        health_monitor.on_issue_detected = on_issue

        def state(value: str) -> EntityState:
            return EntityState(entity_id="sensor.test", state=value, last_updated=datetime.now(UTC))

        with patch.object(health_monitor, "_persist_health_event", new_callable=AsyncMock):
            await health_monitor.check_entity_state(state("unknown"))
            health_monitor._issue_tracker["sensor.test"] = (
                "unknown",
                datetime.now(UTC) - timedelta(seconds=400),
            )
            await health_monitor.check_entity_state(state("unknown"))  # alert
            for _ in range(3):
                await health_monitor.check_entity_state(state("unavailable"))
            await health_monitor.check_entity_state(state("on"))  # recovery

        escalation.notify_issue_detected.assert_awaited_once()
        assert escalation.notify_issue_detected.await_args.args[0].issue_type == "unknown"
        escalation.dismiss_issue_detected.assert_awaited_once_with("sensor.test")

    @pytest.mark.asyncio
    async def test_recovery_inside_grace_stays_silent(self, health_monitor: HealthMonitor) -> None:
        """An entity that never alerted has nothing to clear."""
        reported: list[HealthIssue] = []

        async def on_issue(issue: HealthIssue) -> None:
            reported.append(issue)

        health_monitor.on_issue_detected = on_issue
        health_monitor._issue_tracker["sensor.test"] = ("unavailable", datetime.now(UTC))

        with patch.object(health_monitor, "_persist_health_event", new_callable=AsyncMock):
            await health_monitor.check_entity_state(_healthy())

        assert reported == []

    @pytest.mark.asyncio
    async def test_recovery_callback_error_is_contained(
        self, health_monitor: HealthMonitor
    ) -> None:
        """A failing consumer must not break the monitor loop."""

        async def on_issue(issue: HealthIssue) -> None:
            raise ValueError("consumer exploded")

        health_monitor.on_issue_detected = on_issue
        health_monitor._issue_tracker["sensor.test"] = ("unavailable", datetime.now(UTC))
        health_monitor._reported_issues.add("sensor.test")

        with patch.object(health_monitor, "_persist_health_event", new_callable=AsyncMock):
            await health_monitor.check_entity_state(_healthy())  # must not raise


class TestSettlingPeriod:
    """After a reconnect, let reality re-settle before judging it."""

    @pytest.mark.asyncio
    async def test_no_reports_while_settling(self, health_monitor: HealthMonitor) -> None:
        """The HA-restart storm: everything unavailable at once, right after connect."""
        reported: list[HealthIssue] = []

        async def on_issue(issue: HealthIssue) -> None:
            reported.append(issue)

        health_monitor.on_issue_detected = on_issue
        # Entity was already past grace before the restart
        health_monitor._issue_tracker["sensor.test"] = (
            "unavailable",
            datetime.now(UTC) - timedelta(seconds=400),
        )
        health_monitor.begin_settling_period(120)

        with patch.object(health_monitor, "_persist_health_event", new_callable=AsyncMock):
            await health_monitor.check_entity_state(_unavailable())

        assert reported == []

    @pytest.mark.asyncio
    async def test_settling_restarts_the_grace_clock(self, health_monitor: HealthMonitor) -> None:
        """Time spent unavailable during the settling window does not count."""
        health_monitor._issue_tracker["sensor.test"] = (
            "unavailable",
            datetime.now(UTC) - timedelta(seconds=400),
        )
        health_monitor.begin_settling_period(120)

        with patch.object(health_monitor, "_persist_health_event", new_callable=AsyncMock):
            await health_monitor.check_entity_state(_unavailable())

        _, first_detected = health_monitor._issue_tracker["sensor.test"]
        assert (datetime.now(UTC) - first_detected).total_seconds() < 5

    @pytest.mark.asyncio
    async def test_reports_resume_after_settling(self, health_monitor: HealthMonitor) -> None:
        """A genuinely dead device still alerts once the window closes."""
        reported: list[HealthIssue] = []

        async def on_issue(issue: HealthIssue) -> None:
            reported.append(issue)

        health_monitor.on_issue_detected = on_issue
        health_monitor.begin_settling_period(120)
        # Window has now closed, and the entity has been bad for longer than grace
        health_monitor._settle_until = datetime.now(UTC) - timedelta(seconds=1)
        health_monitor._issue_tracker["sensor.test"] = (
            "unavailable",
            datetime.now(UTC) - timedelta(seconds=400),
        )

        with patch.object(health_monitor, "_persist_health_event", new_callable=AsyncMock):
            await health_monitor.check_entity_state(_unavailable())

        assert [i.issue_type for i in reported] == ["unavailable"]

    def test_zero_disables_settling(self, health_monitor: HealthMonitor) -> None:
        """Opting out leaves reporting immediate."""
        health_monitor.begin_settling_period(0)
        assert health_monitor._settle_until is None
        assert not health_monitor._is_settling(datetime.now(UTC))


class TestForgetEntities:
    """Dropping issue tracking for entities evicted from monitoring."""

    def test_clears_grace_and_reported_state(self, health_monitor: HealthMonitor) -> None:
        now = datetime.now(UTC)
        health_monitor._issue_tracker = {
            "sensor.pending": ("unavailable", now),
            "sensor.reported": ("unknown", now),
            "sensor.kept": ("unavailable", now),
        }
        health_monitor._reported_issues = {"sensor.reported", "sensor.kept"}

        reported = health_monitor.forget_entities({"sensor.pending", "sensor.reported"})

        assert reported == {"sensor.reported"}
        assert set(health_monitor._issue_tracker) == {"sensor.kept"}
        assert health_monitor._reported_issues == {"sensor.kept"}

    @pytest.mark.asyncio
    async def test_periodic_check_skips_entity_evicted_mid_cycle(
        self, health_monitor: HealthMonitor, mock_state_tracker: StateTracker
    ) -> None:
        """An entity evicted after get_all_states() must not be re-tracked."""
        state = EntityState("sensor.gone", "unavailable", datetime.now(UTC))
        mock_state_tracker.get_all_states = AsyncMock(return_value={"sensor.gone": state})
        mock_state_tracker.is_entity_monitored = AsyncMock(return_value=False)

        await health_monitor._check_all_entities()

        assert "sensor.gone" not in health_monitor._issue_tracker


class TestReportRacingEviction:
    """An entity evicted while its alert is being reported is not left as reported."""

    @pytest.mark.asyncio
    async def test_evicted_during_report_is_forgotten(
        self, health_monitor: HealthMonitor, mock_state_tracker: StateTracker
    ) -> None:
        state = EntityState("sensor.gone", "unavailable", datetime.now(UTC))
        health_monitor._issue_tracker["sensor.gone"] = (
            "unavailable",
            datetime.now(UTC) - timedelta(hours=1),
        )
        mock_state_tracker.is_entity_monitored = AsyncMock(return_value=True)

        async def evict_while_sending(*_args: object) -> None:
            # The refresh evicted it while the alert was going out
            mock_state_tracker.is_entity_monitored = AsyncMock(return_value=False)
            health_monitor.forget_entities({"sensor.gone"})

        health_monitor._report_issue = AsyncMock(  # type: ignore[method-assign]
            side_effect=evict_while_sending
        )

        await health_monitor._handle_detected_issue(state, "unavailable")

        health_monitor._report_issue.assert_awaited_once()
        assert "sensor.gone" not in health_monitor._reported_issues
        assert "sensor.gone" not in health_monitor._issue_tracker

    @pytest.mark.asyncio
    async def test_evicted_and_readded_during_report_keeps_new_episode(
        self, health_monitor: HealthMonitor, mock_state_tracker: StateTracker
    ) -> None:
        """Evicted then re-added within one send: the new episode isn't marked reported.

        The reported episode ended, so its alert is cleared through a recovery report.
        """
        reported: list[HealthIssue] = []

        async def on_issue(issue: HealthIssue) -> None:
            reported.append(issue)

        health_monitor.on_issue_detected = on_issue
        health_monitor._persist_health_event = AsyncMock()  # type: ignore[method-assign]
        state = EntityState("sensor.flip", "unavailable", datetime.now(UTC))
        health_monitor._issue_tracker["sensor.flip"] = (
            "unavailable",
            datetime.now(UTC) - timedelta(hours=1),
        )
        mock_state_tracker.is_entity_monitored = AsyncMock(return_value=True)
        restarted = datetime.now(UTC)

        async def evict_and_readd(*_args: object) -> None:
            health_monitor.forget_entities({"sensor.flip"})
            health_monitor._issue_tracker["sensor.flip"] = ("unavailable", restarted)

        health_monitor._report_issue = AsyncMock(  # type: ignore[method-assign]
            side_effect=evict_and_readd
        )

        await health_monitor._handle_detected_issue(state, "unavailable")

        assert "sensor.flip" not in health_monitor._reported_issues
        assert health_monitor._issue_tracker["sensor.flip"] == ("unavailable", restarted)
        assert [(i.entity_id, i.issue_type) for i in reported] == [("sensor.flip", "recovered")]

    @pytest.mark.asyncio
    async def test_still_monitored_is_marked_reported(
        self, health_monitor: HealthMonitor, mock_state_tracker: StateTracker
    ) -> None:
        state = EntityState("sensor.here", "unavailable", datetime.now(UTC))
        health_monitor._issue_tracker["sensor.here"] = (
            "unavailable",
            datetime.now(UTC) - timedelta(hours=1),
        )
        health_monitor._report_issue = AsyncMock()  # type: ignore[method-assign]
        mock_state_tracker.is_entity_monitored = AsyncMock(return_value=True)

        await health_monitor._handle_detected_issue(state, "unavailable")

        assert "sensor.here" in health_monitor._reported_issues


class TestRecoveryRacingReport:
    """An entity that recovers while its alert is being sent doesn't keep the alert.

    Each test drives the real monitor callback into the service handler, with an
    escalator whose notify runs another state check before it returns: the
    interleaving of a recovery event arriving while the HA notification and
    mobile push are still being sent.
    """

    @staticmethod
    def _wire(
        health_monitor: HealthMonitor, mock_state_tracker: StateTracker
    ) -> tuple[AsyncMock, list[str]]:
        service = HABossService(
            Config(
                home_assistant={"url": "http://localhost:8123", "token": "test_token"},
                notifications={"on_issue_detected": True},
            )
        )
        calls: list[str] = []
        escalation = AsyncMock()
        escalation.dismiss_issue_detected.side_effect = lambda entity_id: calls.append(
            f"dismiss:{entity_id}"
        )
        service.escalation_manager = escalation
        service.state_tracker = mock_state_tracker
        mock_state_tracker.is_entity_monitored = AsyncMock(return_value=True)
        health_monitor.on_issue_detected = service._on_health_issue
        health_monitor._persist_health_event = AsyncMock()  # type: ignore[method-assign]
        health_monitor._issue_tracker["sensor.test"] = (
            "unavailable",
            datetime.now(UTC) - timedelta(hours=1),
        )
        return escalation, calls

    @staticmethod
    def _state(value: str) -> EntityState:
        return EntityState(entity_id="sensor.test", state=value, last_updated=datetime.now(UTC))

    @pytest.mark.asyncio
    async def test_recovery_during_send_dismisses_after_sending(
        self, health_monitor: HealthMonitor, mock_state_tracker: StateTracker
    ) -> None:
        """Regression: the recovery found the issue not yet marked reported, took it
        for a recovery inside the grace period and cleared nothing; the alert
        created right after stayed up for good."""
        escalation, calls = self._wire(health_monitor, mock_state_tracker)

        async def notify(_issue: HealthIssue) -> None:
            calls.append("notify:start")
            await health_monitor.check_entity_state(self._state("on"))  # recovers
            calls.append("notify:end")

        escalation.notify_issue_detected.side_effect = notify

        await health_monitor.check_entity_state(self._state("unavailable"))

        assert calls == ["notify:start", "notify:end", "dismiss:sensor.test"]
        assert "sensor.test" not in health_monitor._reported_issues
        assert "sensor.test" not in health_monitor._issue_tracker

        # A later healthy update has nothing left to clear (no second dismissal)
        await health_monitor.check_entity_state(self._state("on"))
        assert calls.count("dismiss:sensor.test") == 1

    @pytest.mark.asyncio
    async def test_recovered_and_failed_again_during_send_is_dismissed(
        self, health_monitor: HealthMonitor, mock_state_tracker: StateTracker
    ) -> None:
        """The reported episode ended mid-send; a new one starts its own grace period."""
        escalation, calls = self._wire(health_monitor, mock_state_tracker)

        async def notify(_issue: HealthIssue) -> None:
            await health_monitor.check_entity_state(self._state("on"))
            await health_monitor.check_entity_state(self._state("unavailable"))

        escalation.notify_issue_detected.side_effect = notify

        await health_monitor.check_entity_state(self._state("unavailable"))

        assert calls == ["dismiss:sensor.test"]
        assert "sensor.test" not in health_monitor._reported_issues
        _, first_detected = health_monitor._issue_tracker["sensor.test"]
        assert (datetime.now(UTC) - first_detected).total_seconds() < 5

    @pytest.mark.asyncio
    async def test_check_during_send_does_not_alert_twice(
        self, health_monitor: HealthMonitor, mock_state_tracker: StateTracker
    ) -> None:
        """Another check of the still-unhealthy entity mid-send doesn't re-send."""
        escalation, calls = self._wire(health_monitor, mock_state_tracker)
        sends = 0

        async def notify(_issue: HealthIssue) -> None:
            nonlocal sends
            sends += 1
            if sends == 1:
                await health_monitor.check_entity_state(self._state("unknown"))

        escalation.notify_issue_detected.side_effect = notify

        await health_monitor.check_entity_state(self._state("unavailable"))

        assert sends == 1
        assert calls == []
        assert "sensor.test" in health_monitor._reported_issues


class TestEpisodeIdentityDuringSend:
    """Only a new unhealthy episode, not a restarted grace clock, ends a reported one."""

    @staticmethod
    def _monitor(
        health_monitor: HealthMonitor, mock_state_tracker: StateTracker
    ) -> list[HealthIssue]:
        reported: list[HealthIssue] = []
        mock_state_tracker.is_entity_monitored = AsyncMock(return_value=True)
        health_monitor._persist_health_event = AsyncMock()  # type: ignore[method-assign]
        health_monitor._issue_tracker["sensor.x"] = (
            "unavailable",
            datetime.now(UTC) - timedelta(hours=1),
        )
        return reported

    @staticmethod
    def _state(value: str) -> EntityState:
        return EntityState(entity_id="sensor.x", state=value, last_updated=datetime.now(UTC))

    @pytest.mark.asyncio
    async def test_reconnect_during_send_keeps_the_alert(
        self, health_monitor: HealthMonitor, mock_state_tracker: StateTracker
    ) -> None:
        """Regression: the settling window restarted first_detected for the still-down
        entity mid-send, which read as "episode ended": the alert was dismissed, a
        fake recovery persisted, and it re-alerted after settle + grace."""
        reported = self._monitor(health_monitor, mock_state_tracker)

        async def on_issue(issue: HealthIssue) -> None:
            reported.append(issue)
            if issue.issue_type == "unavailable":
                # HA restarts while the alert goes out; the entity is still down
                health_monitor.begin_settling_period(120)
                await health_monitor.check_entity_state(self._state("unavailable"))

        health_monitor.on_issue_detected = on_issue

        await health_monitor.check_entity_state(self._state("unavailable"))

        assert [i.issue_type for i in reported] == ["unavailable"]
        assert "sensor.x" in health_monitor._reported_issues
        health_monitor._persist_health_event.assert_awaited_once()  # no "recovered" row

    @pytest.mark.asyncio
    async def test_recovery_during_post_send_check_is_reported(
        self, health_monitor: HealthMonitor, mock_state_tracker: StateTracker
    ) -> None:
        """A recovery handled while the reporter awaits its post-send checks is not lost."""
        reported = self._monitor(health_monitor, mock_state_tracker)
        checks = 0

        async def is_monitored(_entity_id: str) -> bool:
            nonlocal checks
            checks += 1
            if checks == 1:
                await health_monitor.check_entity_state(self._state("on"))
            return True

        mock_state_tracker.is_entity_monitored = AsyncMock(side_effect=is_monitored)

        async def on_issue(issue: HealthIssue) -> None:
            reported.append(issue)

        health_monitor.on_issue_detected = on_issue

        await health_monitor.check_entity_state(self._state("unavailable"))

        assert [i.issue_type for i in reported] == ["unavailable", "recovered"]
        assert "sensor.x" not in health_monitor._reported_issues
        assert "sensor.x" not in health_monitor._issue_tracker

        # The next real episode alerts again
        health_monitor._issue_tracker["sensor.x"] = (
            "unavailable",
            datetime.now(UTC) - timedelta(hours=1),
        )
        await health_monitor.check_entity_state(self._state("unavailable"))
        assert [i.issue_type for i in reported] == ["unavailable", "recovered", "unavailable"]


class TestPersistenceFailureDoesNotBlockAlerts:
    """A database error while recording an event never blocks the alert or its clearing."""

    @staticmethod
    def _monitor(
        health_monitor: HealthMonitor, mock_state_tracker: StateTracker
    ) -> list[HealthIssue]:
        reported: list[HealthIssue] = []

        async def on_issue(issue: HealthIssue) -> None:
            reported.append(issue)

        health_monitor.on_issue_detected = on_issue
        health_monitor._persist_health_event = AsyncMock(  # type: ignore[method-assign]
            side_effect=DatabaseError("database is locked")
        )
        mock_state_tracker.is_entity_monitored = AsyncMock(return_value=True)
        return reported

    @staticmethod
    def _state(value: str) -> EntityState:
        return EntityState(entity_id="sensor.x", state=value, last_updated=datetime.now(UTC))

    @pytest.mark.asyncio
    async def test_alert_sent_and_cleared_when_persisting_fails(
        self, health_monitor: HealthMonitor, mock_state_tracker: StateTracker
    ) -> None:
        reported = self._monitor(health_monitor, mock_state_tracker)
        health_monitor._issue_tracker["sensor.x"] = (
            "unavailable",
            datetime.now(UTC) - timedelta(hours=1),
        )

        await health_monitor.check_entity_state(self._state("unavailable"))
        assert "sensor.x" in health_monitor._reported_issues
        await health_monitor.check_entity_state(self._state("on"))

        assert [i.issue_type for i in reported] == ["unavailable", "recovered"]
        assert "sensor.x" not in health_monitor._reported_issues

    @pytest.mark.asyncio
    async def test_recovery_during_send_cleared_when_persisting_fails(
        self, health_monitor: HealthMonitor, mock_state_tracker: StateTracker
    ) -> None:
        """The post-send recovery path also clears the alert despite a database error."""
        reported = self._monitor(health_monitor, mock_state_tracker)
        health_monitor._issue_tracker["sensor.x"] = (
            "unavailable",
            datetime.now(UTC) - timedelta(hours=1),
        )

        async def on_issue(issue: HealthIssue) -> None:
            reported.append(issue)
            if issue.issue_type == "unavailable":
                await health_monitor.check_entity_state(self._state("on"))

        health_monitor.on_issue_detected = on_issue

        await health_monitor.check_entity_state(self._state("unavailable"))

        assert [i.issue_type for i in reported] == ["unavailable", "recovered"]


@pytest.mark.asyncio
async def test_stop_propagates_its_own_cancellation(health_monitor: HealthMonitor) -> None:
    """stop() swallows the monitor task's CancelledError, not one aimed at its caller."""
    import asyncio

    release = asyncio.Event()

    async def slow_to_die() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await release.wait()
            raise

    health_monitor._monitor_task = asyncio.create_task(slow_to_die())
    await asyncio.sleep(0)

    stopper = asyncio.create_task(health_monitor.stop())
    await asyncio.sleep(0)
    stopper.cancel()
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(stopper, return_exceptions=True)

    assert stopper.cancelled()


class TestHealthMonitorGroupingFields:
    """The reported issue carries the device and config entry used to group alerts."""

    @pytest.mark.asyncio
    async def test_reported_issue_carries_device_and_config_entry(
        self, mock_config, mock_database, mock_state_tracker
    ) -> None:
        classifier = MagicMock(spec=IntegrationClassifier)
        classifier.is_cloud.return_value = False
        classifier.integration_url_for.return_value = None
        classifier.device_for.return_value = ("d1", "Glide Hexa")
        classifier.config_entry_for.return_value = ("e1", "core-mosquitto")
        monitor = HealthMonitor(
            mock_config, mock_database, mock_state_tracker, integration_classifier=classifier
        )
        callback = AsyncMock()
        monitor.on_issue_detected = callback
        monitor._issue_tracker["light.hexa"] = (
            "unavailable",
            datetime.now(UTC) - timedelta(minutes=20),
        )
        entity_state = EntityState(
            entity_id="light.hexa", state="unavailable", last_updated=datetime.now(UTC)
        )
        with patch.object(monitor, "_persist_health_event", new_callable=AsyncMock):
            await monitor._handle_detected_issue(entity_state, "unavailable")

        issue = callback.call_args.args[0]
        assert (issue.device_id, issue.device_name) == ("d1", "Glide Hexa")
        assert (issue.config_entry_id, issue.integration_title) == ("e1", "core-mosquitto")


class TestHealthMonitorUsedBy:
    """The reported issue names what uses the entity (from discovery)."""

    @staticmethod
    async def _report(monitor: HealthMonitor) -> HealthIssue:
        callback = AsyncMock()
        monitor.on_issue_detected = callback
        monitor._issue_tracker["light.porch"] = (
            "unavailable",
            datetime.now(UTC) - timedelta(minutes=20),
        )
        entity_state = EntityState(
            entity_id="light.porch", state="unavailable", last_updated=datetime.now(UTC)
        )
        with patch.object(monitor, "_persist_health_event", new_callable=AsyncMock):
            await monitor._handle_detected_issue(entity_state, "unavailable")
        return callback.call_args.args[0]

    @pytest.mark.asyncio
    async def test_reported_issue_carries_what_uses_the_entity(
        self, mock_config, mock_database, mock_state_tracker
    ) -> None:
        users = (EntityUser("automation", "automation.porch", "Porch at dusk"),)
        lookup = MagicMock(return_value=users)
        monitor = HealthMonitor(mock_config, mock_database, mock_state_tracker, used_by=lookup)
        issue = await self._report(monitor)
        lookup.assert_called_once_with("light.porch")
        assert issue.used_by == users

    @pytest.mark.asyncio
    async def test_failed_lookup_still_alerts(
        self, mock_config, mock_database, mock_state_tracker
    ) -> None:
        lookup = MagicMock(side_effect=RuntimeError("boom"))
        monitor = HealthMonitor(mock_config, mock_database, mock_state_tracker, used_by=lookup)
        issue = await self._report(monitor)
        assert issue.used_by == ()
