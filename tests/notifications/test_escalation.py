"""Tests for notification escalation."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from ha_boss.core.config import Config, HomeAssistantConfig, NotificationsConfig
from ha_boss.core.ha_client import HomeAssistantClient
from ha_boss.core.types import HealthIssue
from ha_boss.notifications.escalation import NotificationEscalator, create_notification_escalator
from ha_boss.notifications.manager import NotificationManager


@pytest.fixture
def mock_config():
    """Create mock configuration."""
    return Config(
        home_assistant=HomeAssistantConfig(
            url="http://homeassistant.local:8123",
            token="test_token",
        ),
        mode="production",
    )


@pytest.fixture
def mock_ha_client():
    """Create mock HA client."""
    client = AsyncMock(spec=HomeAssistantClient)
    client.create_persistent_notification = AsyncMock()
    client.call_service = AsyncMock()
    return client


@pytest.fixture
def notification_manager(mock_config, mock_ha_client):
    """Shared NotificationManager (mirrors production wiring)."""
    return NotificationManager(mock_config, mock_ha_client)


@pytest.fixture
def escalator(mock_config, notification_manager):
    """Create NotificationEscalator backed by the shared manager."""
    return NotificationEscalator(mock_config, notification_manager)


@pytest.fixture
def sample_health_issue():
    """Create sample health issue."""
    return HealthIssue(
        entity_id="sensor.test_sensor",
        issue_type="unavailable",
        detected_at=datetime.now(UTC) - timedelta(minutes=5),
        details={"state": "unavailable"},
    )


@pytest.fixture
def issue_detect_config():
    """Create config with monitor-and-notify (on_issue_detected) enabled."""
    return Config(
        home_assistant=HomeAssistantConfig(
            url="http://homeassistant.local:8123",
            token="test_token",
        ),
        notifications=NotificationsConfig(on_issue_detected=True),
        mode="production",
    )


@pytest.mark.asyncio
async def test_notify_issue_detected_cloud_suppresses_mobile(issue_detect_config, mock_ha_client):
    """A cloud entity's issue notification omits the MOBILE channel."""
    from ha_boss.notifications import NotificationChannel

    nm = NotificationManager(issue_detect_config, mock_ha_client)
    escalator = NotificationEscalator(issue_detect_config, nm)
    escalator.notification_manager.notify = AsyncMock(return_value=set())

    issue = HealthIssue(
        entity_id="media_player.lg_webos_tv",
        issue_type="unavailable",
        detected_at=datetime.now(UTC),
        is_cloud=True,
    )
    await escalator.notify_issue_detected(issue)
    await escalator.flush_issue_alerts(force=True)

    channels = escalator.notification_manager.notify.call_args.kwargs.get("channels")
    assert NotificationChannel.MOBILE not in channels
    assert NotificationChannel.HOME_ASSISTANT in channels


@pytest.mark.asyncio
async def test_notify_issue_detected_passes_integration_url(issue_detect_config, mock_ha_client):
    """The issue's integration URL reaches the notification context; absent → no extra."""
    nm = NotificationManager(issue_detect_config, mock_ha_client)
    escalator = NotificationEscalator(issue_detect_config, nm)
    escalator.notification_manager.notify = AsyncMock(return_value=set())
    url = "/config/integrations/integration/hue?config_entry=abc"

    await escalator.notify_issue_detected(
        HealthIssue(
            entity_id="light.kitchen",
            issue_type="unavailable",
            detected_at=datetime.now(UTC),
            integration_url=url,
        )
    )
    await escalator.flush_issue_alerts(force=True)
    assert escalator.notification_manager.notify.call_args.args[0].extra == {"integration_url": url}

    await escalator.notify_issue_detected(
        HealthIssue(
            entity_id="light.other", issue_type="unavailable", detected_at=datetime.now(UTC)
        )
    )
    await escalator.flush_issue_alerts(force=True)
    assert escalator.notification_manager.notify.call_args.args[0].extra is None


@pytest.mark.asyncio
async def test_notify_issue_detected_noncloud_pushes(issue_detect_config, mock_ha_client):
    """A non-cloud entity's alert goes to every channel, mobile included."""
    from ha_boss.notifications import NotificationChannel

    nm = NotificationManager(issue_detect_config, mock_ha_client)
    escalator = NotificationEscalator(issue_detect_config, nm)
    escalator.notification_manager.notify = AsyncMock(return_value=set())

    issue = HealthIssue(
        entity_id="binary_sensor.back_patio_motion",
        issue_type="unavailable",
        detected_at=datetime.now(UTC),
        is_cloud=False,
    )
    await escalator.notify_issue_detected(issue)
    await escalator.flush_issue_alerts(force=True)

    channels = escalator.notification_manager.notify.call_args.kwargs.get("channels")
    assert NotificationChannel.MOBILE in channels


@pytest.mark.asyncio
async def test_notify_issue_detected_cloud_keeps_mobile_when_not_suppressed(
    issue_detect_config, mock_ha_client
):
    """If suppress_mobile_push is off, cloud entities push like any other."""
    from ha_boss.notifications import NotificationChannel

    issue_detect_config.monitoring.cloud_handling.suppress_mobile_push = False
    nm = NotificationManager(issue_detect_config, mock_ha_client)
    escalator = NotificationEscalator(issue_detect_config, nm)
    escalator.notification_manager.notify = AsyncMock(return_value=set())

    issue = HealthIssue(
        entity_id="media_player.lg_webos_tv",
        issue_type="unavailable",
        detected_at=datetime.now(UTC),
        is_cloud=True,
    )
    await escalator.notify_issue_detected(issue)
    await escalator.flush_issue_alerts(force=True)

    channels = escalator.notification_manager.notify.call_args.kwargs.get("channels")
    assert NotificationChannel.MOBILE in channels


@pytest.mark.asyncio
async def test_escalator_creation(mock_config, mock_ha_client):
    """Test creating notification escalator via factory function."""
    nm = NotificationManager(mock_config, mock_ha_client)
    escalator = await create_notification_escalator(mock_config, nm)
    assert escalator is not None
    assert isinstance(escalator, NotificationEscalator)
    assert escalator.notification_manager is nm


@pytest.mark.asyncio
async def test_uses_shared_notification_manager(mock_config, mock_ha_client):
    """Escalator uses the notification_manager passed in, not a private copy."""
    nm = NotificationManager(mock_config, mock_ha_client)
    escalator = NotificationEscalator(mock_config, nm)
    assert escalator.notification_manager is nm


@pytest.mark.asyncio
async def test_notify_issue_detected_enabled(
    issue_detect_config, sample_health_issue, mock_ha_client
):
    """The alert is queued, then sent by the next flush."""
    nm = NotificationManager(issue_detect_config, mock_ha_client)
    escalator = NotificationEscalator(issue_detect_config, nm)

    await escalator.notify_issue_detected(sample_health_issue)
    mock_ha_client.create_persistent_notification.assert_not_called()
    await escalator.flush_issue_alerts(force=True)

    mock_ha_client.create_persistent_notification.assert_called_once()
    call_args = mock_ha_client.create_persistent_notification.call_args
    assert call_args.kwargs["notification_id"] == "haboss_issue_detected_sensor_test_sensor"
    assert "unavailable" in call_args.kwargs["title"]
    assert "sensor.test_sensor" in call_args.kwargs["message"]
    assert "unavailable" in call_args.kwargs["message"]


@pytest.mark.asyncio
async def test_notify_issue_detected_disabled(mock_ha_client, sample_health_issue):
    """Test issue-detected notification is suppressed when flag is explicitly off."""
    config = Config(
        home_assistant=HomeAssistantConfig(
            url="http://homeassistant.local:8123",
            token="test_token",
        ),
        notifications=NotificationsConfig(on_issue_detected=False),
        mode="production",
    )
    nm = NotificationManager(config, mock_ha_client)
    escalator = NotificationEscalator(config, nm)
    await escalator.notify_issue_detected(sample_health_issue)

    mock_ha_client.create_persistent_notification.assert_not_called()


@pytest.mark.asyncio
async def test_dismiss_issue_detected_clears_without_recovery_notification(
    issue_detect_config, sample_health_issue, mock_ha_client
):
    """dismiss_issue_detected clears the issue-detected alert but sends NO recovery notification."""
    escalator = NotificationEscalator(
        issue_detect_config, NotificationManager(issue_detect_config, mock_ha_client)
    )
    await escalator.notify_issue_detected(sample_health_issue)
    await escalator.flush_issue_alerts(force=True)
    mock_ha_client.create_persistent_notification.reset_mock()

    await escalator.dismiss_issue_detected("sensor.test_sensor")
    await escalator.flush_issue_alerts(force=True)

    dismissed_ids = [
        call.args[2]["notification_id"]
        for call in mock_ha_client.call_service.call_args_list
        if call.args[:2] == ("persistent_notification", "dismiss")
    ]
    assert dismissed_ids == ["haboss_issue_detected_sensor_test_sensor"]
    mock_ha_client.create_persistent_notification.assert_not_called()


@pytest.mark.asyncio
async def test_ack_clears_shared_manager_dedup(mock_config, mock_ha_client):
    """Acknowledging a mobile push via the shared manager re-arms the escalator's dedup.

    This is the P4 regression test: if escalator and service action-handler use
    different NotificationManager instances, the escalator won't re-push after an Ack.
    """
    nm = NotificationManager(mock_config, mock_ha_client)
    notification_id = "haboss_issue_detected_sensor_test_sensor"

    # Simulate mobile dedup state being set (as if we just sent the push)
    nm._sent_mobile_notifications[notification_id] = object()  # type: ignore[assignment]

    # Service action-handler calls dismiss() on the SAME manager when Ack arrives
    await nm.dismiss(notification_id)

    # Dedup entry must be cleared so the escalator can re-push on the next cycle
    assert notification_id not in nm._sent_mobile_notifications


@pytest.mark.asyncio
async def test_notify_connection_error_sends_ha_notification(escalator, mock_ha_client):
    """notify_connection_error sends a persistent notification to HA."""
    await escalator.notify_connection_error("Lost connection after 30 minutes")

    mock_ha_client.create_persistent_notification.assert_called_once()
    call_kwargs = mock_ha_client.create_persistent_notification.call_args
    title = call_kwargs.kwargs.get("title") or call_kwargs.args[1]
    assert "Connection" in title or "connection" in title


@pytest.mark.asyncio
async def test_notify_connection_error_no_error_message(escalator, mock_ha_client):
    """notify_connection_error works without an explicit error string."""
    await escalator.notify_connection_error()

    mock_ha_client.create_persistent_notification.assert_called_once()


def _entry_problem(**overrides):
    from ha_boss.core.types import ConfigEntryProblem

    fields = {
        "entry_id": "01ABC",
        "domain": "hue",
        "title": "Hue Bridge",
        "kind": "reauth",
        "reason": None,
        "since": datetime.now(UTC) - timedelta(minutes=6),
        "is_cloud": False,
    }
    fields.update(overrides)
    return ConfigEntryProblem(**fields)


@pytest.mark.asyncio
async def test_notify_config_entry_problem_creates_persistent_notification(
    issue_detect_config, mock_ha_client
):
    """Replaces any earlier alert for the entry, then sends one keyed by entry id."""
    escalator = NotificationEscalator(
        issue_detect_config, NotificationManager(issue_detect_config, mock_ha_client)
    )
    assert await escalator.notify_config_entry_problem(_entry_problem(reason="Token expired"))

    mock_ha_client.call_service.assert_not_awaited()
    kwargs = mock_ha_client.create_persistent_notification.await_args.kwargs
    assert kwargs["notification_id"] == "haboss_integration_problem_01ABC"
    assert kwargs["title"] == "🛑 Hue Bridge needs re-authentication"
    assert "Token expired" in kwargs["message"]
    assert "/config/integrations/integration/hue?config_entry=01ABC" in kwargs["message"]


@pytest.mark.asyncio
async def test_notify_config_entry_problem_cloud_suppresses_mobile(
    issue_detect_config, mock_ha_client
):
    from ha_boss.notifications import NotificationChannel, NotificationSeverity

    escalator = NotificationEscalator(
        issue_detect_config, NotificationManager(issue_detect_config, mock_ha_client)
    )
    escalator.notification_manager.notify = AsyncMock()

    await escalator.notify_config_entry_problem(_entry_problem(kind="setup_retry", is_cloud=True))
    context = escalator.notification_manager.notify.call_args.args[0]
    channels = escalator.notification_manager.notify.call_args.kwargs["channels"]
    assert NotificationChannel.MOBILE not in channels
    assert context.severity == NotificationSeverity.WARNING

    await escalator.notify_config_entry_problem(_entry_problem(kind="setup_error"))
    assert escalator.notification_manager.notify.call_args.kwargs["channels"] is None


@pytest.mark.asyncio
async def test_notify_config_entry_problem_respects_on_issue_detected(mock_ha_client):
    config = Config(
        home_assistant=HomeAssistantConfig(url="http://ha:8123", token="t"),
        notifications=NotificationsConfig(on_issue_detected=False),
        mode="production",
    )
    escalator = NotificationEscalator(config, NotificationManager(config, mock_ha_client))
    await escalator.notify_config_entry_problem(_entry_problem())
    mock_ha_client.create_persistent_notification.assert_not_awaited()
    mock_ha_client.call_service.assert_not_awaited()


@pytest.mark.asyncio
async def test_dismiss_config_entry_problem(issue_detect_config, mock_ha_client):
    escalator = NotificationEscalator(
        issue_detect_config, NotificationManager(issue_detect_config, mock_ha_client)
    )
    await escalator.dismiss_config_entry_problem(_entry_problem(kind="setup_error"))
    mock_ha_client.call_service.assert_awaited_once_with(
        "persistent_notification",
        "dismiss",
        {"notification_id": "haboss_integration_problem_01ABC"},
    )


def _push_config(services=("notify.mobile_app_phone",)):
    return Config(
        home_assistant=HomeAssistantConfig(url="http://ha:8123", token="t"),
        notifications=NotificationsConfig(
            on_issue_detected=True, mobile_push_services=list(services)
        ),
        mode="production",
    )


def _pushes(mock_ha_client) -> int:
    return sum(1 for c in mock_ha_client.call_service.await_args_list if c.args[0] == "notify")


@pytest.mark.asyncio
async def test_config_entry_alert_reports_failed_delivery_and_retries_only_failed_channel(
    mock_ha_client,
):
    """HA unreachable: not delivered. The retry resends HA only; the push went once."""
    config = _push_config()
    escalator = NotificationEscalator(config, NotificationManager(config, mock_ha_client))
    mock_ha_client.create_persistent_notification.side_effect = [RuntimeError("HA down"), None]
    problem = _entry_problem(kind="setup_error")

    assert await escalator.notify_config_entry_problem(problem) is False
    assert await escalator.notify_config_entry_problem(problem) is True

    assert mock_ha_client.create_persistent_notification.await_count == 2
    assert _pushes(mock_ha_client) == 1


@pytest.mark.asyncio
async def test_config_entry_alert_counts_as_delivered_when_only_push_fails(mock_ha_client):
    """Mobile push is best-effort: a broken notify service must not keep it pending."""
    config = _push_config()
    escalator = NotificationEscalator(config, NotificationManager(config, mock_ha_client))
    mock_ha_client.call_service.side_effect = RuntimeError("notify service missing")

    assert await escalator.notify_config_entry_problem(_entry_problem()) is True
    mock_ha_client.create_persistent_notification.assert_awaited_once()


@pytest.mark.asyncio
async def test_config_entry_alert_replace_dismisses_and_pushes_again(mock_ha_client):
    """A kind change (replace=True) clears the old alert so the new one shows and pushes."""
    config = _push_config()
    escalator = NotificationEscalator(config, NotificationManager(config, mock_ha_client))

    await escalator.notify_config_entry_problem(_entry_problem(kind="setup_retry"))
    await escalator.notify_config_entry_problem(_entry_problem(kind="reauth"), replace=True)

    mock_ha_client.call_service.assert_any_await(
        "persistent_notification",
        "dismiss",
        {"notification_id": "haboss_integration_problem_01ABC"},
    )
    assert mock_ha_client.create_persistent_notification.await_count == 2
    assert _pushes(mock_ha_client) == 2
    last = mock_ha_client.create_persistent_notification.await_args.kwargs
    assert last["title"] == "🛑 Hue Bridge needs re-authentication"


@pytest.mark.asyncio
async def test_kind_change_while_ha_unreachable_still_updates_the_text(mock_ha_client):
    """A failed replace must not leave the old alert's text up for the rest of the episode."""
    config = _push_config(services=())
    escalator = NotificationEscalator(config, NotificationManager(config, mock_ha_client))
    await escalator.notify_config_entry_problem(_entry_problem(kind="setup_retry"))

    mock_ha_client.call_service.side_effect = RuntimeError("HA down")
    mock_ha_client.create_persistent_notification.side_effect = RuntimeError("HA down")
    reauth = _entry_problem(kind="reauth")
    assert await escalator.notify_config_entry_problem(reauth, replace=True) is False

    mock_ha_client.call_service.side_effect = None
    mock_ha_client.create_persistent_notification.side_effect = None
    assert await escalator.notify_config_entry_problem(reauth) is True
    last = mock_ha_client.create_persistent_notification.await_args.kwargs
    assert last["title"] == "🛑 Hue Bridge needs re-authentication"


@pytest.mark.asyncio
async def test_integration_alert_lifecycle_reaches_the_grouper(issue_detect_config, mock_ha_client):
    """A delivered integration alert covers entity alerts; clearing it releases them."""
    from ha_boss.core.types import ConfigEntryProblem

    escalator = NotificationEscalator(
        issue_detect_config, NotificationManager(issue_detect_config, mock_ha_client)
    )
    escalator.alert_grouper = MagicMock()
    problem = ConfigEntryProblem(
        entry_id="e1",
        domain="mqtt",
        title="Broker",
        kind="setup_error",
        reason=None,
        since=datetime.now(UTC),
    )

    mock_ha_client.create_persistent_notification.side_effect = RuntimeError("HA down")
    assert await escalator.notify_config_entry_problem(problem) is False
    escalator.alert_grouper.integration_problem_alerted.assert_not_called()

    mock_ha_client.create_persistent_notification.side_effect = None
    assert await escalator.notify_config_entry_problem(problem) is True
    escalator.alert_grouper.integration_problem_alerted.assert_called_once_with(
        problem, pushed=False  # no mobile push configured in this fixture
    )

    await escalator.dismiss_config_entry_problem(problem)
    escalator.alert_grouper.integration_problem_resolved.assert_called_once_with("e1")

    escalator.forget_integration_problems()
    escalator.alert_grouper.forget_integration_problems.assert_called_once()


@pytest.mark.asyncio
async def test_integration_alert_holds_entity_pushes_only_if_it_pushed(mock_ha_client):
    """The grouper learns whether the integration alert's mobile push went out."""
    from ha_boss.core.config import HomeAssistantConfig, NotificationsConfig
    from ha_boss.core.types import ConfigEntryProblem

    config = Config(
        home_assistant=HomeAssistantConfig(url="http://ha:8123", token="t"),
        notifications=NotificationsConfig(mobile_push_services=["notify.mobile_app_phone"]),
        mode="production",
    )
    escalator = NotificationEscalator(config, NotificationManager(config, mock_ha_client))
    escalator.alert_grouper = MagicMock()

    def problem(kind: str) -> ConfigEntryProblem:
        return ConfigEntryProblem(
            entry_id="e1",
            domain="mqtt",
            title="Broker",
            kind=kind,
            reason=None,
            since=datetime.now(UTC),
        )

    async def call_service(domain, service, data):
        if domain == "notify":
            raise RuntimeError("push service down")

    mock_ha_client.call_service.side_effect = call_service
    await escalator.notify_config_entry_problem(problem("setup_retry"))
    assert escalator.alert_grouper.integration_problem_alerted.call_args.kwargs == {"pushed": False}

    mock_ha_client.call_service.side_effect = None
    replacement = problem("reauth")
    await escalator.notify_config_entry_problem(replacement, replace=True)
    escalator.alert_grouper.integration_problem_alerted.assert_called_with(replacement, pushed=True)


@pytest.mark.asyncio
async def test_failed_replace_still_updates_the_grouper(issue_detect_config, mock_ha_client):
    from ha_boss.core.types import ConfigEntryProblem

    escalator = NotificationEscalator(
        issue_detect_config, NotificationManager(issue_detect_config, mock_ha_client)
    )
    escalator.alert_grouper = MagicMock()
    mock_ha_client.create_persistent_notification.side_effect = RuntimeError("HA down")
    replacement = ConfigEntryProblem(
        entry_id="e1",
        domain="mqtt",
        title="Broker",
        kind="reauth",
        reason=None,
        since=datetime.now(UTC),
    )
    escalator.alert_grouper.integration_alert_pushed.return_value = True
    assert await escalator.notify_config_entry_problem(replacement, replace=True) is False
    # The earlier alert's push counts: the replace's own push attempt didn't happen
    escalator.alert_grouper.integration_problem_alerted.assert_called_once_with(
        replacement, pushed=True
    )
    escalator.alert_grouper.integration_alert_pushed.assert_called_once_with("e1")


@pytest.mark.asyncio
async def test_integration_alerts_disabled_never_reach_the_grouper(
    issue_detect_config, mock_ha_client
):
    from ha_boss.core.types import ConfigEntryProblem

    issue_detect_config.notifications.on_issue_detected = False
    escalator = NotificationEscalator(
        issue_detect_config, NotificationManager(issue_detect_config, mock_ha_client)
    )
    escalator.alert_grouper = MagicMock()
    await escalator.notify_config_entry_problem(
        ConfigEntryProblem(
            entry_id="e1",
            domain="mqtt",
            title="Broker",
            kind="reauth",
            reason=None,
            since=datetime.now(UTC),
        )
    )
    escalator.alert_grouper.integration_problem_alerted.assert_not_called()


@pytest.mark.asyncio
async def test_integration_alert_sent_across_a_monitoring_reset_is_not_recorded(
    issue_detect_config, mock_ha_client
):
    """Monitoring going away mid-send forgets integration alerts; the late one stays out."""
    from ha_boss.core.types import ConfigEntryProblem

    escalator = NotificationEscalator(
        issue_detect_config, NotificationManager(issue_detect_config, mock_ha_client)
    )
    escalator.alert_grouper = MagicMock()
    problem = ConfigEntryProblem(
        entry_id="e1",
        domain="mqtt",
        title="Broker",
        kind="setup_retry",
        reason=None,
        since=datetime.now(UTC),
    )

    async def reset_mid_send(*args, **kwargs):
        escalator.forget_integration_problems()

    mock_ha_client.create_persistent_notification.side_effect = reset_mid_send
    assert await escalator.notify_config_entry_problem(problem)
    escalator.alert_grouper.forget_integration_problems.assert_called_once()
    escalator.alert_grouper.integration_problem_alerted.assert_not_called()

    # Alerts sent after the reset count again
    mock_ha_client.create_persistent_notification.side_effect = None
    assert await escalator.notify_config_entry_problem(problem)
    escalator.alert_grouper.integration_problem_alerted.assert_called_once()


@pytest.mark.asyncio
async def test_repair_issue_alert_pushes_with_a_link_to_repairs(mock_ha_client):
    from ha_boss.core.types import RepairIssue

    config = Config(
        home_assistant=HomeAssistantConfig(url="http://ha:8123", token="t"),
        notifications=NotificationsConfig(mobile_push_services=["notify.mobile_app_phone"]),
        mode="production",
    )
    escalator = NotificationEscalator(config, NotificationManager(config, mock_ha_client))
    issue = RepairIssue(
        domain="homeassistant",
        issue_id="orphaned_ignored_entry.01KS145Y",
        severity="error",
        title="Orphaned ignored config entry for huesyncbox",
        is_fixable=True,
    )

    assert await escalator.notify_repair_issue(issue) is True
    created = mock_ha_client.create_persistent_notification.await_args.kwargs
    assert created["notification_id"].startswith(
        "haboss_repair_homeassistant_orphaned_ignored_entry_01ks145y_"
    )
    assert created["title"] == "🛑 Repair: Orphaned ignored config entry for huesyncbox"
    [push] = [c.args for c in mock_ha_client.call_service.await_args_list if c.args[0] == "notify"]
    assert push[2]["data"]["url"] == "/config/repairs"
    assert "Tap to open Repairs in Home Assistant." in push[2]["message"]

    await escalator.dismiss_repair_issue(issue)
    dismissed = mock_ha_client.call_service.await_args.args
    assert dismissed[:2] == ("persistent_notification", "dismiss")
    assert dismissed[2]["notification_id"] == created["notification_id"]


@pytest.mark.asyncio
async def test_repair_issue_alert_failure_and_disabled(issue_detect_config, mock_ha_client):
    from ha_boss.core.types import RepairIssue

    escalator = NotificationEscalator(
        issue_detect_config, NotificationManager(issue_detect_config, mock_ha_client)
    )
    issue = RepairIssue(domain="hue", issue_id="x", severity="critical", title="X")
    mock_ha_client.create_persistent_notification.side_effect = RuntimeError("HA down")
    assert await escalator.notify_repair_issue(issue) is False

    issue_detect_config.notifications.on_issue_detected = False
    mock_ha_client.create_persistent_notification.reset_mock()
    assert await escalator.notify_repair_issue(issue) is True
    mock_ha_client.create_persistent_notification.assert_not_awaited()


def test_every_repair_severity_has_a_notification_severity() -> None:
    from ha_boss.core.types import REPAIR_SEVERITIES
    from ha_boss.notifications.escalation import _REPAIR_SEVERITY

    assert set(_REPAIR_SEVERITY) == set(REPAIR_SEVERITIES)


def test_repair_notification_ids_do_not_collide() -> None:
    from ha_boss.core.types import RepairIssue

    def notification_id(domain: str, issue_id: str) -> str | None:
        issue = RepairIssue(domain=domain, issue_id=issue_id, severity="error", title="T")
        return NotificationEscalator._repair_context(issue).notification_id

    ids = {
        notification_id("zwave_js", "x"),
        notification_id("zwave", "js_x"),
        notification_id("hue", "a.b"),
        notification_id("hue", "a_b"),
    }
    assert len(ids) == 4
