"""Tests for notification manager."""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ha_boss.core.config import Config
from ha_boss.notifications.manager import (
    NotificationChannel,
    NotificationManager,
    create_notification_manager,
)
from ha_boss.notifications.templates import (
    NotificationContext,
    NotificationSeverity,
    NotificationType,
)


@pytest.fixture
def mock_config() -> Config:
    """Create mock configuration."""
    config = MagicMock(spec=Config)
    config.is_dry_run = False
    config.notifications = MagicMock()
    config.notifications.on_issue_detected = True
    config.notifications.mobile_push_services = []
    return config


@pytest.fixture
def mock_ha_client() -> AsyncMock:
    """Create mock Home Assistant client."""
    client = AsyncMock()
    client.create_persistent_notification = AsyncMock()
    client.call_service = AsyncMock()
    return client


@pytest.fixture
def notification_manager(mock_config: Config, mock_ha_client: AsyncMock) -> NotificationManager:
    """Create notification manager with mocks."""
    return NotificationManager(mock_config, mock_ha_client)


class TestNotificationManager:
    """Tests for NotificationManager."""

    def test_init_with_ha_client(self, mock_config: Config, mock_ha_client: AsyncMock) -> None:
        """Test initialization with HA client."""
        manager = NotificationManager(mock_config, mock_ha_client)

        assert manager.config == mock_config
        assert manager.ha_client == mock_ha_client
        assert manager._channels[NotificationChannel.HOME_ASSISTANT] is True
        assert manager._channels[NotificationChannel.CLI] is True

    def test_init_without_ha_client(self, mock_config: Config) -> None:
        """Test initialization without HA client."""
        manager = NotificationManager(mock_config, None)

        assert manager.ha_client is None
        assert manager._channels[NotificationChannel.HOME_ASSISTANT] is False
        assert manager._channels[NotificationChannel.CLI] is True

    def test_enable_channel(self, notification_manager: NotificationManager) -> None:
        """Test enabling a notification channel."""
        notification_manager.disable_channel(NotificationChannel.CLI)
        assert notification_manager._channels[NotificationChannel.CLI] is False

        notification_manager.enable_channel(NotificationChannel.CLI)
        assert notification_manager._channels[NotificationChannel.CLI] is True

    def test_enable_ha_channel_without_client(self, mock_config: Config) -> None:
        """Test enabling HA channel without client logs warning."""
        manager = NotificationManager(mock_config, None)

        with patch("ha_boss.notifications.manager.logger") as mock_logger:
            manager.enable_channel(NotificationChannel.HOME_ASSISTANT)
            mock_logger.warning.assert_called_once()

        assert manager._channels[NotificationChannel.HOME_ASSISTANT] is False

    def test_disable_channel(self, notification_manager: NotificationManager) -> None:
        """Test disabling a notification channel."""
        assert notification_manager._channels[NotificationChannel.CLI] is True

        notification_manager.disable_channel(NotificationChannel.CLI)
        assert notification_manager._channels[NotificationChannel.CLI] is False

    @pytest.mark.asyncio
    async def test_notify_to_home_assistant(
        self, notification_manager: NotificationManager, mock_ha_client: AsyncMock
    ) -> None:
        """Test sending notification to Home Assistant."""
        context = NotificationContext(
            notification_type=NotificationType.ISSUE_DETECTED,
            severity=NotificationSeverity.WARNING,
            entity_id="sensor.test",
            issue_type="unavailable",
        )

        await notification_manager.notify(context, channels=[NotificationChannel.HOME_ASSISTANT])

        mock_ha_client.create_persistent_notification.assert_called_once()
        call_args = mock_ha_client.create_persistent_notification.call_args
        assert "sensor.test" in call_args.kwargs["message"]
        assert "unavailable" in call_args.kwargs["title"]

    @pytest.mark.asyncio
    async def test_notify_to_cli(
        self, notification_manager: NotificationManager, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Test sending notification to CLI."""
        context = NotificationContext(
            notification_type=NotificationType.ISSUE_DETECTED,
            severity=NotificationSeverity.WARNING,
            entity_id="sensor.test",
            issue_type="unavailable",
        )

        with caplog.at_level(logging.WARNING):
            await notification_manager.notify(context, channels=[NotificationChannel.CLI])

        assert "sensor.test" in caplog.text
        assert "unavailable" in caplog.text

    @pytest.mark.asyncio
    async def test_notify_severity_routing(
        self, notification_manager: NotificationManager, mock_ha_client: AsyncMock
    ) -> None:
        """Test automatic channel routing based on severity."""
        # ERROR should go to both HA and CLI
        context = NotificationContext(
            notification_type=NotificationType.CONNECTION_ERROR,
            severity=NotificationSeverity.ERROR,
            entity_id="sensor.test",
        )

        await notification_manager.notify(context)  # No channels specified

        # Should send to HA
        mock_ha_client.create_persistent_notification.assert_called_once()

    @pytest.mark.asyncio
    async def test_notify_info_severity_routing(
        self, notification_manager: NotificationManager, mock_ha_client: AsyncMock
    ) -> None:
        """Test that INFO severity only goes to CLI by default."""
        context = NotificationContext(
            notification_type=NotificationType.ISSUE_DETECTED,
            severity=NotificationSeverity.INFO,
            entity_id="sensor.test",
        )

        await notification_manager.notify(context)  # No channels specified

        # Should NOT send to HA (INFO only goes to CLI by default)
        mock_ha_client.create_persistent_notification.assert_not_called()

    @pytest.mark.asyncio
    async def test_notify_deduplication(
        self, notification_manager: NotificationManager, mock_ha_client: AsyncMock
    ) -> None:
        """Test that duplicate notifications are not sent."""
        context = NotificationContext(
            notification_type=NotificationType.CONNECTION_ERROR,
            severity=NotificationSeverity.ERROR,
            entity_id="sensor.test",
        )

        # Send first notification
        await notification_manager.notify(context, channels=[NotificationChannel.HOME_ASSISTANT])
        assert mock_ha_client.create_persistent_notification.call_count == 1

        # Send same notification again
        await notification_manager.notify(context, channels=[NotificationChannel.HOME_ASSISTANT])
        # Should still be 1 (no duplicate sent)
        assert mock_ha_client.create_persistent_notification.call_count == 1

    @pytest.mark.asyncio
    async def test_notify_dry_run(
        self, mock_config: Config, mock_ha_client: AsyncMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Test notification in dry-run mode."""
        mock_config.is_dry_run = True
        manager = NotificationManager(mock_config, mock_ha_client)

        context = NotificationContext(
            notification_type=NotificationType.CONNECTION_ERROR,
            severity=NotificationSeverity.ERROR,
            entity_id="sensor.test",
        )

        with caplog.at_level(logging.INFO):
            await manager.notify(context, channels=[NotificationChannel.HOME_ASSISTANT])

        # Should not actually send
        mock_ha_client.create_persistent_notification.assert_not_called()
        # Should log dry-run message
        assert "[DRY RUN]" in caplog.text

    @pytest.mark.asyncio
    async def test_notify_disabled_channel_skipped(
        self, notification_manager: NotificationManager, mock_ha_client: AsyncMock
    ) -> None:
        """Test that disabled channels are skipped."""
        notification_manager.disable_channel(NotificationChannel.HOME_ASSISTANT)

        context = NotificationContext(
            notification_type=NotificationType.CONNECTION_ERROR,
            severity=NotificationSeverity.ERROR,
            entity_id="sensor.test",
        )

        await notification_manager.notify(context, channels=[NotificationChannel.HOME_ASSISTANT])

        # Should not send to disabled channel
        mock_ha_client.create_persistent_notification.assert_not_called()

    @pytest.mark.asyncio
    async def test_notify_template_error_handled(
        self, notification_manager: NotificationManager, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Test that template rendering errors are handled gracefully."""
        # Create invalid context that will cause template error
        context = NotificationContext(
            notification_type=NotificationType.CONNECTION_ERROR,
            severity=NotificationSeverity.ERROR,
        )

        with patch("ha_boss.notifications.manager.TemplateRegistry.render") as mock_render:
            mock_render.side_effect = ValueError("Template error")

            with caplog.at_level(logging.ERROR):
                await notification_manager.notify(
                    context, channels=[NotificationChannel.HOME_ASSISTANT]
                )

            assert "Failed to render" in caplog.text

    @pytest.mark.asyncio
    async def test_notify_channel_error_handled(
        self, notification_manager: NotificationManager, mock_ha_client: AsyncMock
    ) -> None:
        """Test that channel send errors are handled gracefully."""
        mock_ha_client.create_persistent_notification.side_effect = Exception("Send error")

        context = NotificationContext(
            notification_type=NotificationType.CONNECTION_ERROR,
            severity=NotificationSeverity.ERROR,
            entity_id="sensor.test",
        )

        # Should not raise exception
        await notification_manager.notify(context, channels=[NotificationChannel.HOME_ASSISTANT])

    @pytest.mark.asyncio
    async def test_dismiss(
        self, notification_manager: NotificationManager, mock_ha_client: AsyncMock
    ) -> None:
        """Test dismissing a notification."""
        notification_id = "test_notification_123"

        await notification_manager.dismiss(notification_id)

        mock_ha_client.call_service.assert_called_once_with(
            "persistent_notification",
            "dismiss",
            {"notification_id": notification_id},
        )

    @pytest.mark.asyncio
    async def test_dismiss_without_ha_client(self, mock_config: Config) -> None:
        """Test dismissing notification without HA client logs warning."""
        manager = NotificationManager(mock_config, None)

        with patch("ha_boss.notifications.manager.logger") as mock_logger:
            await manager.dismiss("test_id")
            mock_logger.warning.assert_called_once()

    @pytest.mark.asyncio
    async def test_dismiss_dry_run(
        self, mock_config: Config, mock_ha_client: AsyncMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Test dismiss in dry-run mode."""
        mock_config.is_dry_run = True
        manager = NotificationManager(mock_config, mock_ha_client)

        with caplog.at_level(logging.INFO):
            await manager.dismiss("test_id")

        mock_ha_client.call_service.assert_not_called()
        assert "[DRY RUN]" in caplog.text

    @pytest.mark.asyncio
    async def test_dismiss_removes_from_tracking(
        self, notification_manager: NotificationManager, mock_ha_client: AsyncMock
    ) -> None:
        """Test that dismissing removes notification from tracking."""
        # Send a notification first
        context = NotificationContext(
            notification_type=NotificationType.CONNECTION_ERROR,
            severity=NotificationSeverity.ERROR,
            entity_id="sensor.test",
        )
        await notification_manager.notify(context, channels=[NotificationChannel.HOME_ASSISTANT])

        notification_id = "haboss_connection_error_sensor_test"
        assert notification_id in notification_manager._sent_notifications

        # Dismiss it
        await notification_manager.dismiss(notification_id)

        assert notification_id not in notification_manager._sent_notifications

    @pytest.mark.asyncio
    async def test_dismiss_error_handled(
        self, notification_manager: NotificationManager, mock_ha_client: AsyncMock
    ) -> None:
        """Test that dismiss errors are handled gracefully."""
        mock_ha_client.call_service.side_effect = Exception("Dismiss error")

        # Should not raise exception
        await notification_manager.dismiss("test_id")

    @pytest.mark.asyncio
    async def test_dismiss_cli_channel_not_supported(
        self, notification_manager: NotificationManager
    ) -> None:
        """Test that dismissing from CLI channel is not supported."""
        with patch("ha_boss.notifications.manager.logger") as mock_logger:
            await notification_manager.dismiss("test_id", channel=NotificationChannel.CLI)
            mock_logger.debug.assert_called()

    def test_generate_notification_id_with_entity(
        self, notification_manager: NotificationManager
    ) -> None:
        """Test notification ID generation with entity ID."""
        context = NotificationContext(
            notification_type=NotificationType.CONNECTION_ERROR,
            severity=NotificationSeverity.ERROR,
            entity_id="sensor.temperature",
        )

        notification_id = notification_manager._generate_notification_id(context)

        assert notification_id == "haboss_connection_error_sensor_temperature"

    def test_generate_notification_id_with_integration_id(
        self, notification_manager: NotificationManager
    ) -> None:
        """Test notification ID generation with integration ID."""
        context = NotificationContext(
            notification_type=NotificationType.CONNECTION_ERROR,
            severity=NotificationSeverity.WARNING,
            integration_id="abc-123-def",
        )

        notification_id = notification_manager._generate_notification_id(context)

        assert notification_id == "haboss_connection_error_abc_123_def"

    def test_generate_notification_id_with_integration_name(
        self, notification_manager: NotificationManager
    ) -> None:
        """Test notification ID generation with integration name."""
        context = NotificationContext(
            notification_type=NotificationType.CONNECTION_ERROR,
            severity=NotificationSeverity.WARNING,
            integration_name="Z-Wave JS",
        )

        notification_id = notification_manager._generate_notification_id(context)

        assert notification_id == "haboss_connection_error_z-wave_js"

    def test_get_channels_for_severity_info(
        self, notification_manager: NotificationManager
    ) -> None:
        """Test channel routing for INFO severity."""
        channels = notification_manager._get_channels_for_severity(NotificationSeverity.INFO)

        assert NotificationChannel.CLI in channels
        assert NotificationChannel.HOME_ASSISTANT not in channels

    def test_get_channels_for_severity_warning(
        self, notification_manager: NotificationManager
    ) -> None:
        """Test channel routing for WARNING severity."""
        channels = notification_manager._get_channels_for_severity(NotificationSeverity.WARNING)

        assert NotificationChannel.CLI in channels
        assert NotificationChannel.HOME_ASSISTANT in channels

    def test_get_channels_for_severity_error(
        self, notification_manager: NotificationManager
    ) -> None:
        """Test channel routing for ERROR severity."""
        channels = notification_manager._get_channels_for_severity(NotificationSeverity.ERROR)

        assert NotificationChannel.CLI in channels
        assert NotificationChannel.HOME_ASSISTANT in channels

    def test_get_channels_for_severity_critical(
        self, notification_manager: NotificationManager
    ) -> None:
        """Test channel routing for CRITICAL severity."""
        channels = notification_manager._get_channels_for_severity(NotificationSeverity.CRITICAL)

        assert NotificationChannel.CLI in channels
        assert NotificationChannel.HOME_ASSISTANT in channels

    def test_get_log_level_for_severity(self, notification_manager: NotificationManager) -> None:
        """Test log level mapping for severities."""
        assert (
            notification_manager._get_log_level_for_severity(NotificationSeverity.INFO)
            == logging.INFO
        )
        assert (
            notification_manager._get_log_level_for_severity(NotificationSeverity.WARNING)
            == logging.WARNING
        )
        assert (
            notification_manager._get_log_level_for_severity(NotificationSeverity.ERROR)
            == logging.ERROR
        )
        assert (
            notification_manager._get_log_level_for_severity(NotificationSeverity.CRITICAL)
            == logging.CRITICAL
        )

    def test_get_sent_notifications(self, notification_manager: NotificationManager) -> None:
        """Test getting sent notifications."""
        context = NotificationContext(
            notification_type=NotificationType.CONNECTION_ERROR,
            severity=NotificationSeverity.ERROR,
            entity_id="sensor.test",
        )
        notification_manager._sent_notifications["test_id"] = context

        sent = notification_manager.get_sent_notifications()

        assert "test_id" in sent
        assert sent["test_id"] == context
        # Ensure it's a copy
        assert sent is not notification_manager._sent_notifications

    def test_clear_sent_notifications(self, notification_manager: NotificationManager) -> None:
        """Test clearing sent notifications."""
        context = NotificationContext(
            notification_type=NotificationType.CONNECTION_ERROR,
            severity=NotificationSeverity.ERROR,
            entity_id="sensor.test",
        )
        notification_manager._sent_notifications["test_id"] = context

        notification_manager.clear_sent_notifications()

        assert len(notification_manager._sent_notifications) == 0


@pytest.mark.asyncio
async def test_create_notification_manager(mock_config: Config, mock_ha_client: AsyncMock) -> None:
    """Test notification manager factory function."""
    manager = await create_notification_manager(mock_config, mock_ha_client)

    assert isinstance(manager, NotificationManager)
    assert manager.config == mock_config
    assert manager.ha_client == mock_ha_client


@pytest.mark.asyncio
async def test_create_notification_manager_without_client(mock_config: Config) -> None:
    """Test notification manager factory without HA client."""
    manager = await create_notification_manager(mock_config, None)

    assert isinstance(manager, NotificationManager)
    assert manager.ha_client is None


def _mobile_config(services: list[str]) -> Config:
    """Build a mock config with mobile push services configured."""
    config = MagicMock(spec=Config)
    config.is_dry_run = False
    config.notifications = MagicMock()
    config.notifications.mobile_push_services = services
    return config


class TestMobilePush:
    """Tests for the mobile push channel."""

    def test_mobile_channel_enabled_when_configured(self, mock_ha_client: AsyncMock) -> None:
        """Mobile channel is enabled only when services are configured."""
        manager = NotificationManager(_mobile_config(["notify.jason_s_iphone"]), mock_ha_client)
        assert manager._channels[NotificationChannel.MOBILE] is True

    def test_mobile_channel_disabled_when_empty(self, mock_ha_client: AsyncMock) -> None:
        """Mobile channel stays disabled with no services configured."""
        manager = NotificationManager(_mobile_config([]), mock_ha_client)
        assert manager._channels[NotificationChannel.MOBILE] is False

    @staticmethod
    def _mobile_pushes(mock_ha_client: AsyncMock) -> list:
        """Mobile push send calls (notify.<service> with an actions payload)."""
        return [
            c
            for c in mock_ha_client.call_service.call_args_list
            if c.args[0] == "notify" and "actions" in (c.args[2].get("data") or {})
        ]

    @pytest.mark.asyncio
    async def test_warning_pushes_to_each_service(self, mock_ha_client: AsyncMock) -> None:
        """A WARNING notification pushes to every configured mobile-app service."""
        manager = NotificationManager(
            _mobile_config(["notify.mobile_app_jason", "notify.mobile_app_mel"]), mock_ha_client
        )
        context = NotificationContext(
            notification_type=NotificationType.ISSUE_DETECTED,
            severity=NotificationSeverity.WARNING,
            entity_id="binary_sensor.back_patio_motion",
            issue_type="unavailable",
        )

        await manager.notify(context)

        pushes = self._mobile_pushes(mock_ha_client)
        assert len(pushes) == 2
        # The "notify." prefix is stripped to call the legacy service.
        assert {c.args[1] for c in pushes} == {"mobile_app_jason", "mobile_app_mel"}
        assert all("back_patio_motion" in c.args[2]["message"] for c in pushes)
        # Actionable: an Acknowledge action + a tag are attached.
        for c in pushes:
            data = c.args[2]["data"]
            assert data["tag"]
            assert data["actions"][0]["title"] == "Acknowledge"
            assert data["actions"][0]["action"].startswith("HABOSS_ACK::")

    @pytest.mark.asyncio
    async def test_mobile_push_links_integration(self, mock_ha_client: AsyncMock) -> None:
        """With an integration URL, tapping the push opens it; the body stays plain text."""
        url = "/config/integrations/integration/hue?config_entry=abc"
        manager = NotificationManager(_mobile_config(["notify.mobile_app_jason"]), mock_ha_client)
        context = NotificationContext(
            notification_type=NotificationType.ISSUE_DETECTED,
            severity=NotificationSeverity.WARNING,
            entity_id="light.kitchen",
            issue_type="unavailable",
            extra={"integration_url": url},
        )

        await manager.notify(context)

        pushes = self._mobile_pushes(mock_ha_client)
        assert len(pushes) == 1
        data = pushes[0].args[2]["data"]
        assert data["url"] == url
        assert data["clickAction"] == url
        assert data["tag"]
        assert data["actions"][0]["title"] == "Acknowledge"
        body = pushes[0].args[2]["message"]
        assert "Tap to open the integration in Home Assistant." in body
        assert "Open integration in Home Assistant" not in body
        assert "Health" not in body
        assert "](" not in body and url not in body

    @pytest.mark.asyncio
    async def test_markdown_in_names_shows_as_written(self, mock_ha_client: AsyncMock) -> None:
        """Escaped in the HA notification; plain in the push, where a name isn't a link."""
        manager = NotificationManager(_mobile_config(["notify.mobile_app_jason"]), mock_ha_client)
        context = NotificationContext(
            notification_type=NotificationType.ISSUE_DETECTED,
            severity=NotificationSeverity.WARNING,
            entity_id="light.porch",
            friendly_name="Porch *dusk* [x](y) a_b",
            issue_type="unavailable",
            extra={"integration_url": "/config/integrations/integration/hue"},
        )

        await manager.notify(context)

        created = mock_ha_client.create_persistent_notification.await_args.kwargs["message"]
        assert r"**Porch \*dusk\* \[x\](y) a\_b** (`light.porch`)" in created
        [push] = self._mobile_pushes(mock_ha_client)
        body = push.args[2]["message"]
        assert "Porch *dusk* [x](y) a_b (light.porch)" in body.splitlines()
        assert "Tap to open the integration in Home Assistant." in body
        assert "\\" not in body

    @pytest.mark.asyncio
    async def test_mobile_push_without_integration_url(self, mock_ha_client: AsyncMock) -> None:
        manager = NotificationManager(_mobile_config(["notify.mobile_app_jason"]), mock_ha_client)
        context = NotificationContext(
            notification_type=NotificationType.ISSUE_DETECTED,
            severity=NotificationSeverity.WARNING,
            entity_id="light.kitchen",
            issue_type="unavailable",
        )

        await manager.notify(context)

        data = self._mobile_pushes(mock_ha_client)[0].args[2]["data"]
        assert "url" not in data
        assert "clickAction" not in data

    @pytest.mark.asyncio
    async def test_mobile_push_deduplicated(self, mock_ha_client: AsyncMock) -> None:
        """Repeated detections of the same issue push only once."""
        manager = NotificationManager(_mobile_config(["notify.mobile_app_jason"]), mock_ha_client)
        context = NotificationContext(
            notification_type=NotificationType.ISSUE_DETECTED,
            severity=NotificationSeverity.WARNING,
            entity_id="binary_sensor.back_patio_motion",
            issue_type="unavailable",
        )

        await manager.notify(context)
        mock_ha_client.call_service.reset_mock()
        await manager.notify(context)

        assert not self._mobile_pushes(mock_ha_client)

    @pytest.mark.asyncio
    async def test_info_severity_does_not_push(self, mock_ha_client: AsyncMock) -> None:
        """INFO-level notifications (e.g. recovery) do not push to mobile."""
        manager = NotificationManager(_mobile_config(["notify.mobile_app_jason"]), mock_ha_client)
        context = NotificationContext(
            notification_type=NotificationType.ISSUE_DETECTED,
            severity=NotificationSeverity.INFO,
            entity_id="binary_sensor.back_patio_motion",
        )

        await manager.notify(context)

        assert not self._mobile_pushes(mock_ha_client)

    @pytest.mark.asyncio
    async def test_acknowledge_action_dismisses_and_clears(self, mock_ha_client: AsyncMock) -> None:
        """Handling an Acknowledge action dismisses the HA notif and clears the push."""
        manager = NotificationManager(_mobile_config(["notify.mobile_app_jason"]), mock_ha_client)
        context = NotificationContext(
            notification_type=NotificationType.ISSUE_DETECTED,
            severity=NotificationSeverity.WARNING,
            entity_id="binary_sensor.back_patio_motion",
            issue_type="unavailable",
        )
        await manager.notify(context)
        notification_id = manager.notification_id_for(context)
        mock_ha_client.call_service.reset_mock()
        mock_ha_client.call_service.return_value = None

        await manager.handle_notification_action(f"HABOSS_ACK::{notification_id}")

        # Dismissed the HA persistent notification
        dismisses = [
            c
            for c in mock_ha_client.call_service.call_args_list
            if c.args[:2] == ("persistent_notification", "dismiss")
        ]
        assert dismisses and dismisses[0].args[2]["notification_id"] == notification_id
        # Cleared the mobile push by tag
        clears = [
            c
            for c in mock_ha_client.call_service.call_args_list
            if c.args[0] == "notify" and c.args[2].get("message") == "clear_notification"
        ]
        assert clears and clears[0].args[2]["data"]["tag"] == notification_id

    @pytest.mark.asyncio
    async def test_unknown_action_ignored(self, mock_ha_client: AsyncMock) -> None:
        """A non-HA-Boss action string is ignored."""
        manager = NotificationManager(_mobile_config(["notify.mobile_app_jason"]), mock_ha_client)
        await manager.handle_notification_action("SOME_OTHER_APP_ACTION")
        mock_ha_client.call_service.assert_not_called()


def test_persisted_notification_ids_are_unchanged(
    notification_manager: NotificationManager,
) -> None:
    """IDs of notifications left in Home Assistant must not change between releases.

    An alert raised before an upgrade is dismissed after it by the same id; these are
    the ids the single (formerly "default") instance has always produced.
    """
    from ha_boss.monitoring import deep_selftest, self_check
    from ha_boss.service.main import HABossService

    def notification_id(notification_type: NotificationType, **kwargs: str) -> str:
        return notification_manager.notification_id_for(
            NotificationContext(notification_type, NotificationSeverity.WARNING, **kwargs)
        )

    assert (
        notification_id(
            notification_type=NotificationType.ISSUE_DETECTED, entity_id="sensor.kitchen_temp"
        )
        == "haboss_issue_detected_sensor_kitchen_temp"
    )
    assert (
        notification_id(
            notification_type=NotificationType.ACTION_VERIFICATION_FAILED,
            entity_id="light.porch",
        )
        == "haboss_action_verification_failed_light_porch"
    )
    assert (
        notification_id(
            notification_type=NotificationType.SELF_CHECK,
            integration_name=self_check._SELF_CHECK_CONTEXT_NAME,
        )
        == "haboss_self_check_config"
    )
    assert (
        notification_id(
            notification_type=NotificationType.SELF_CHECK,
            integration_name=deep_selftest._SELFTEST_CONTEXT_NAME,
        )
        == "haboss_self_check_selftest"
    )
    assert (
        notification_manager.notification_id_for(HABossService._discovery_failure_context())
        == "haboss_self_check_entity_discovery"
    )


class TestGroupingSupport:
    """Manager helpers used by the alert grouper."""

    def _context(self, **extra: object) -> NotificationContext:
        return NotificationContext(
            notification_type=NotificationType.ISSUE_DETECTED,
            severity=NotificationSeverity.WARNING,
            entity_id="light.hexa",
            issue_type="unavailable",
            extra={"integration_url": "/config/devices/device/d1", **extra},
            notification_id="haboss_issue_detected_device_d1",
        )

    def test_notification_id_override(self, notification_manager: NotificationManager) -> None:
        assert (
            notification_manager.notification_id_for(self._context())
            == "haboss_issue_detected_device_d1"
        )

    @pytest.mark.asyncio
    async def test_forget_re_arms_dedup_and_is_showing_tracks_it(
        self, notification_manager: NotificationManager, mock_ha_client: AsyncMock
    ) -> None:
        context = self._context()
        await notification_manager.notify(context, channels=[NotificationChannel.HOME_ASSISTANT])
        assert notification_manager.is_showing("haboss_issue_detected_device_d1")
        await notification_manager.notify(context, channels=[NotificationChannel.HOME_ASSISTANT])
        assert mock_ha_client.create_persistent_notification.await_count == 1  # deduped

        notification_manager.forget("haboss_issue_detected_device_d1")
        assert not notification_manager.is_showing("haboss_issue_detected_device_d1")
        await notification_manager.notify(context, channels=[NotificationChannel.HOME_ASSISTANT])
        assert mock_ha_client.create_persistent_notification.await_count == 2

    def test_is_showing_in_dry_run(self, mock_config: Config, mock_ha_client: AsyncMock) -> None:
        mock_config.is_dry_run = True
        assert NotificationManager(mock_config, mock_ha_client).is_showing("anything")

    @pytest.mark.asyncio
    async def test_push_uses_the_contexts_tap_hint(self, mock_ha_client: AsyncMock) -> None:
        manager = NotificationManager(_mobile_config(["notify.mobile_app_phone"]), mock_ha_client)
        await manager.notify(
            self._context(tap_hint="Tap to open the device in Home Assistant."),
            channels=[NotificationChannel.MOBILE],
        )
        push = mock_ha_client.call_service.await_args.args[2]
        assert "Tap to open the device in Home Assistant." in push["message"]
        assert push["data"]["tag"] == "haboss_issue_detected_device_d1"

    @pytest.mark.asyncio
    async def test_clear_mobile_never_raises(self, mock_ha_client: AsyncMock) -> None:
        mock_ha_client.call_service.side_effect = RuntimeError("boom")
        manager = NotificationManager(_mobile_config(["notify.mobile_app_phone"]), mock_ha_client)
        await manager.clear_mobile("haboss_issue_detected_device_d1")
        assert mock_ha_client.call_service.await_args.args[2] == {
            "message": "clear_notification",
            "data": {"tag": "haboss_issue_detected_device_d1"},
        }


@pytest.mark.asyncio
async def test_dismiss_reports_whether_home_assistant_accepted_it(
    notification_manager: NotificationManager, mock_ha_client: AsyncMock
) -> None:
    assert await notification_manager.dismiss("haboss_x") is True
    mock_ha_client.call_service.side_effect = RuntimeError("HA down")
    assert await notification_manager.dismiss("haboss_x") is False


@pytest.mark.asyncio
async def test_was_pushed_tracks_successful_pushes_only(mock_ha_client: AsyncMock) -> None:
    manager = NotificationManager(_mobile_config(["notify.mobile_app_phone"]), mock_ha_client)
    context = NotificationContext(
        notification_type=NotificationType.ISSUE_DETECTED,
        severity=NotificationSeverity.WARNING,
        entity_id="light.a",
        issue_type="unavailable",
    )
    notification_id = manager.notification_id_for(context)
    mock_ha_client.call_service.side_effect = RuntimeError("push down")
    await manager.notify(context, channels=[NotificationChannel.MOBILE])
    assert not manager.was_pushed(notification_id)
    mock_ha_client.call_service.side_effect = None
    await manager.notify(context, channels=[NotificationChannel.MOBILE])
    assert manager.was_pushed(notification_id)


def test_was_pushed_in_dry_run_follows_the_mobile_channel(mock_ha_client: AsyncMock) -> None:
    config = _mobile_config(["notify.mobile_app_phone"])
    config.is_dry_run = True
    assert NotificationManager(config, mock_ha_client).was_pushed("anything")
    empty = _mobile_config([])
    empty.is_dry_run = True
    assert not NotificationManager(empty, mock_ha_client).was_pushed("anything")


@pytest.mark.asyncio
async def test_was_pushed_needs_every_service(mock_ha_client: AsyncMock) -> None:
    """A push one phone missed doesn't count: alerts it would cover must still reach it."""
    manager = NotificationManager(
        _mobile_config(["notify.mobile_app_a", "notify.mobile_app_b"]), mock_ha_client
    )
    context = NotificationContext(
        notification_type=NotificationType.ISSUE_DETECTED,
        severity=NotificationSeverity.WARNING,
        entity_id="light.a",
        issue_type="unavailable",
    )
    notification_id = manager.notification_id_for(context)

    async def call_service(domain, service, data):
        if service == "mobile_app_b":
            raise RuntimeError("phone b down")

    mock_ha_client.call_service.side_effect = call_service
    await manager.notify(context, channels=[NotificationChannel.MOBILE])
    assert not manager.was_pushed(notification_id)

    manager.forget(notification_id)
    mock_ha_client.call_service.side_effect = None
    await manager.notify(context, channels=[NotificationChannel.MOBILE])
    assert manager.was_pushed(notification_id)
    manager.forget(notification_id)
    assert not manager.was_pushed(notification_id)
