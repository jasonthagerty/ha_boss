"""Tests for grouping entity alerts by device and integration."""

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

from ha_boss.core.config import Config, HomeAssistantConfig, NotificationsConfig
from ha_boss.core.types import HealthIssue
from ha_boss.notifications.alert_groups import QUIET_PERIOD, REPUSH_AFTER, AlertGrouper
from ha_boss.notifications.manager import NotificationManager

T0 = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
MQTT = "/config/integrations/integration/mqtt?config_entry=mqtt1"


def _issue(
    entity_id: str,
    device: str | None = None,
    entry: str | None = None,
    *,
    cloud: bool = False,
    issue_type: str = "unavailable",
) -> HealthIssue:
    return HealthIssue(
        entity_id=entity_id,
        issue_type=issue_type,
        detected_at=T0,
        is_cloud=cloud,
        integration_url=MQTT if entry == "mqtt1" else None,
        device_id=device,
        device_name=device.title() if device else None,
        config_entry_id=entry,
        integration_title="core-mosquitto" if entry == "mqtt1" else entry,
    )


@pytest.fixture
def config() -> Config:
    return Config(
        home_assistant=HomeAssistantConfig(url="http://ha:8123", token="t"),
        notifications=NotificationsConfig(mobile_push_services=["notify.mobile_app_phone"]),
        mode="production",
    )


@pytest.fixture
def ha_client() -> AsyncMock:
    client = AsyncMock()
    client.create_persistent_notification = AsyncMock()
    client.call_service = AsyncMock()
    return client


@pytest.fixture
def manager(config: Config, ha_client: AsyncMock) -> NotificationManager:
    return NotificationManager(config, ha_client)


@pytest.fixture
def grouper(config: Config, manager: NotificationManager) -> AlertGrouper:
    return AlertGrouper(config, manager)


def _created(ha_client: AsyncMock) -> list[dict[str, Any]]:
    return [c.kwargs for c in ha_client.create_persistent_notification.await_args_list]


def _pushes(ha_client: AsyncMock) -> list[dict[str, Any]]:
    return [c.args[2] for c in ha_client.call_service.await_args_list if c.args[0] == "notify"]


def _dismissed(ha_client: AsyncMock) -> list[str]:
    return [
        c.args[2]["notification_id"]
        for c in ha_client.call_service.await_args_list
        if c.args[:2] == ("persistent_notification", "dismiss")
    ]


async def _flush(grouper: AlertGrouper, at: datetime = T0) -> None:
    await grouper.flush(at, force=True)


@pytest.mark.asyncio
async def test_entity_without_device_alerts_alone_like_before(grouper, ha_client) -> None:
    grouper.add(_issue("sensor.freezer"))
    await _flush(grouper)

    [created] = _created(ha_client)
    assert created["notification_id"] == "haboss_issue_detected_sensor_freezer"
    assert created["title"] == "⚠️ Freezer is unavailable"
    assert len(_pushes(ha_client)) == 1


@pytest.mark.asyncio
async def test_a_devices_entities_share_one_alert(grouper, ha_client) -> None:
    for n in range(3):
        grouper.add(_issue(f"light.hexa_{n}", device="glide hexa", entry="mqtt1"))
    await _flush(grouper)

    [created] = _created(ha_client)
    assert created["notification_id"] == "haboss_issue_detected_device_glide hexa"
    assert created["title"] == "⚠️ Glide Hexa: 3 entities unavailable"
    assert "light.hexa_2" in created["message"]
    assert "/config/devices/device/glide%20hexa" in created["message"]
    [push] = _pushes(ha_client)
    assert push["data"]["url"] == "/config/devices/device/glide%20hexa"
    assert "Tap to open the device in Home Assistant." in push["message"]


@pytest.mark.asyncio
async def test_one_entity_of_a_device_reads_like_a_single_alert(grouper, ha_client) -> None:
    grouper.add(_issue("light.hexa_0", device="glide hexa", entry="mqtt1"))
    await _flush(grouper)
    [created] = _created(ha_client)
    assert created["notification_id"] == "haboss_issue_detected_device_glide hexa"
    assert created["title"] == "⚠️ Hexa 0 is unavailable"


@pytest.mark.asyncio
async def test_flush_waits_for_alerts_to_stop_changing(grouper, ha_client) -> None:
    grouper.add(_issue("sensor.freezer"))
    added = datetime.now(UTC)
    await grouper.flush(added + QUIET_PERIOD - timedelta(seconds=1))
    ha_client.create_persistent_notification.assert_not_awaited()
    await grouper.flush(added + QUIET_PERIOD + timedelta(seconds=1))
    ha_client.create_persistent_notification.assert_awaited_once()


@pytest.mark.asyncio
async def test_added_and_removed_before_a_flush_sends_nothing(grouper, ha_client) -> None:
    grouper.add(_issue("sensor.freezer"))
    grouper.remove("sensor.freezer")
    await _flush(grouper)
    ha_client.create_persistent_notification.assert_not_awaited()
    ha_client.call_service.assert_not_awaited()


@pytest.mark.asyncio
async def test_joining_entities_update_the_alert_and_push_only_after_a_quiet_spell(
    grouper, ha_client
) -> None:
    grouper.add(_issue("light.hexa_0", device="hexa"))
    grouper.add(_issue("light.hexa_1", device="hexa"))
    await _flush(grouper)

    grouper.add(_issue("light.hexa_2", device="hexa"))
    await _flush(grouper, T0 + timedelta(minutes=5))
    assert [c["title"] for c in _created(ha_client)] == [
        "⚠️ Hexa: 2 entities unavailable",
        "⚠️ Hexa: 3 entities unavailable",
    ]
    assert len(_pushes(ha_client)) == 1  # the update went to HA only

    grouper.add(_issue("light.hexa_3", device="hexa"))
    await _flush(grouper, T0 + REPUSH_AFTER + timedelta(minutes=1))
    assert len(_pushes(ha_client)) == 2


@pytest.mark.asyncio
async def test_recoveries_update_then_dismiss_without_pushing(grouper, ha_client) -> None:
    for n in range(3):
        grouper.add(_issue(f"light.hexa_{n}", device="hexa"))
    await _flush(grouper)

    grouper.remove("light.hexa_0")
    await _flush(grouper, T0 + timedelta(minutes=1))
    assert _created(ha_client)[-1]["title"] == "⚠️ Hexa: 2 entities unavailable"

    grouper.remove("light.hexa_1")
    grouper.remove("light.hexa_2")
    await _flush(grouper, T0 + timedelta(minutes=2))
    assert _dismissed(ha_client) == ["haboss_issue_detected_device_hexa"]
    assert len(_pushes(ha_client)) == 1


@pytest.mark.asyncio
async def test_acknowledged_alert_is_not_brought_back_by_a_recovery(
    grouper, manager, ha_client
) -> None:
    for n in range(3):
        grouper.add(_issue(f"light.hexa_{n}", device="hexa"))
    await _flush(grouper)
    await manager.handle_notification_action("HABOSS_ACK::haboss_issue_detected_device_hexa")

    grouper.remove("light.hexa_0")
    await _flush(grouper, T0 + timedelta(minutes=1))
    assert len(_created(ha_client)) == 1

    # A new problem in the group does bring it back
    grouper.add(_issue("light.hexa_9", device="hexa"))
    await _flush(grouper, T0 + timedelta(minutes=2))
    assert len(_created(ha_client)) == 2


@pytest.mark.asyncio
async def test_several_devices_of_an_integration_roll_up_into_one_alert(grouper, ha_client) -> None:
    grouper.add(_issue("sensor.door", device="door", entry="mqtt1"))
    grouper.add(_issue("light.hexa_0", device="hexa", entry="mqtt1"))
    grouper.add(_issue("light.hexa_1", device="hexa", entry="mqtt1"))
    grouper.add(_issue("sensor.loose", entry="mqtt1"))  # device-less: counts as one
    await _flush(grouper)

    [created] = _created(ha_client)
    assert created["notification_id"] == "haboss_issue_detected_entry_mqtt1"
    assert created["title"] == "⚠️ core-mosquitto: 3 devices unavailable"
    assert "Hexa — **Hexa 1**" in created["message"]
    assert MQTT in created["message"]
    assert len(_pushes(ha_client)) == 1


@pytest.mark.asyncio
async def test_rollup_replaces_device_alerts_and_holds_until_all_recover(
    grouper, ha_client
) -> None:
    grouper.add(_issue("sensor.door", device="door", entry="mqtt1"))
    grouper.add(_issue("sensor.window", device="window", entry="mqtt1"))
    await _flush(grouper)
    assert len(_created(ha_client)) == 2  # two device alerts

    grouper.add(_issue("sensor.garage", device="garage", entry="mqtt1"))
    await _flush(grouper, T0 + timedelta(minutes=1))
    assert sorted(_dismissed(ha_client)) == [
        "haboss_issue_detected_device_door",
        "haboss_issue_detected_device_window",
    ]
    assert _created(ha_client)[-1]["notification_id"] == "haboss_issue_detected_entry_mqtt1"

    # Down to one device: stays one integration alert, doesn't split back up
    grouper.remove("sensor.door")
    grouper.remove("sensor.window")
    await _flush(grouper, T0 + timedelta(minutes=2))
    assert _created(ha_client)[-1]["notification_id"] == "haboss_issue_detected_entry_mqtt1"

    # All recovered: dismissed, and the next failure is a device alert again
    grouper.remove("sensor.garage")
    await _flush(grouper, T0 + timedelta(minutes=3))
    assert _dismissed(ha_client)[-1] == "haboss_issue_detected_entry_mqtt1"
    grouper.add(_issue("sensor.door", device="door", entry="mqtt1"))
    await _flush(grouper, T0 + timedelta(minutes=4))
    assert _created(ha_client)[-1]["notification_id"] == "haboss_issue_detected_device_door"


@pytest.mark.asyncio
async def test_devices_of_different_integrations_do_not_roll_up(grouper, ha_client) -> None:
    grouper.add(_issue("sensor.a", device="a", entry="e1"))
    grouper.add(_issue("sensor.b", device="b", entry="e2"))
    grouper.add(_issue("sensor.c", device="c", entry="e3"))
    await _flush(grouper)
    assert len(_created(ha_client)) == 3


@pytest.mark.asyncio
async def test_grouping_disabled_alerts_per_entity(config, manager, ha_client) -> None:
    config.notifications.grouping.enabled = False
    grouper = AlertGrouper(config, manager)
    for n in range(3):
        grouper.add(_issue(f"light.hexa_{n}", device="hexa", entry="mqtt1"))
    await _flush(grouper)
    assert sorted(c["notification_id"] for c in _created(ha_client)) == [
        f"haboss_issue_detected_light_hexa_{n}" for n in range(3)
    ]


@pytest.mark.asyncio
async def test_cloud_group_does_not_push_unless_mixed(grouper, ha_client) -> None:
    grouper.add(_issue("media_player.a", device="tv", cloud=True))
    grouper.add(_issue("media_player.b", device="tv", cloud=True))
    await _flush(grouper)
    assert _pushes(ha_client) == []

    grouper.add(_issue("sensor.local", device="hub"))
    grouper.add(_issue("sensor.cloud", device="hub", cloud=True))
    await _flush(grouper, T0 + timedelta(minutes=1))
    assert len(_pushes(ha_client)) == 1


@pytest.mark.asyncio
async def test_alert_not_shown_is_retried_without_a_second_push(grouper, ha_client) -> None:
    ha_client.create_persistent_notification.side_effect = [RuntimeError("HA down"), None]
    grouper.add(_issue("sensor.freezer"))
    await _flush(grouper)
    await _flush(grouper, T0 + timedelta(seconds=10))
    await _flush(grouper, T0 + timedelta(seconds=20))

    assert ha_client.create_persistent_notification.await_count == 2
    assert len(_pushes(ha_client)) == 1


@pytest.mark.asyncio
async def test_failed_recovery_update_is_retried(grouper, ha_client) -> None:
    for n in range(3):
        grouper.add(_issue(f"light.hexa_{n}", device="hexa"))
    await _flush(grouper)

    ha_client.create_persistent_notification.side_effect = [RuntimeError("HA down"), None]
    grouper.remove("light.hexa_0")
    await _flush(grouper, T0 + timedelta(minutes=1))
    await _flush(grouper, T0 + timedelta(minutes=2))
    await _flush(grouper, T0 + timedelta(minutes=3))

    assert ha_client.create_persistent_notification.await_count == 3
    assert _created(ha_client)[-1]["title"] == "⚠️ Hexa: 2 entities unavailable"
    assert len(_pushes(ha_client)) == 1


@pytest.mark.asyncio
async def test_issue_type_change_updates_the_text_without_pushing(grouper, ha_client) -> None:
    grouper.add(_issue("light.hexa_0", device="hexa"))
    grouper.add(_issue("light.hexa_1", device="hexa"))
    await _flush(grouper)
    grouper.add(_issue("light.hexa_1", device="hexa", issue_type="unknown"))
    await _flush(grouper, T0 + REPUSH_AFTER + timedelta(minutes=1))

    assert _created(ha_client)[-1]["title"] == "⚠️ Hexa: 2 entities unhealthy"
    assert "(`light.hexa_1`): unknown" in _created(ha_client)[-1]["message"]
    assert len(_pushes(ha_client)) == 1


@pytest.mark.asyncio
async def test_rollup_down_to_one_entity_reads_naturally(grouper, ha_client) -> None:
    for device in ("a", "b", "c"):
        grouper.add(_issue(f"sensor.{device}", device=device, entry="mqtt1"))
    await _flush(grouper)
    grouper.remove("sensor.a")
    grouper.remove("sensor.b")
    await _flush(grouper, T0 + timedelta(minutes=1))
    assert _created(ha_client)[-1]["title"] == "⚠️ core-mosquitto: 1 entity unavailable"


@pytest.mark.asyncio
async def test_failed_update_with_a_push_does_not_push_again_on_retry(grouper, ha_client) -> None:
    grouper.add(_issue("light.hexa_0", device="hexa"))
    grouper.add(_issue("light.hexa_1", device="hexa"))
    await _flush(grouper)

    ha_client.create_persistent_notification.side_effect = [RuntimeError("HA down")] * 3 + [None]
    grouper.add(_issue("light.hexa_2", device="hexa"))
    for minute in range(4):
        await _flush(grouper, T0 + REPUSH_AFTER + timedelta(minutes=minute))

    assert _created(ha_client)[-1]["title"] == "⚠️ Hexa: 3 entities unavailable"
    assert len(_pushes(ha_client)) == 2  # the first alert + the re-push, once


@pytest.mark.asyncio
async def test_failed_new_alert_retry_is_not_logged_again(grouper, manager, ha_client) -> None:
    ha_client.create_persistent_notification.side_effect = [RuntimeError("HA down"), None]
    manager._send_to_cli = AsyncMock()
    grouper.add(_issue("media_player.tv", device="tv", cloud=True))
    await _flush(grouper)
    await _flush(grouper, T0 + timedelta(seconds=10))
    await _flush(grouper, T0 + timedelta(seconds=20))
    assert manager._send_to_cli.await_count == 1
    assert ha_client.create_persistent_notification.await_count == 2


@pytest.mark.asyncio
async def test_local_entity_joining_a_cloud_only_alert_pushes(grouper, ha_client) -> None:
    grouper.add(_issue("media_player.tv_cloud", device="tv", cloud=True))
    await _flush(grouper)
    assert _pushes(ha_client) == []

    grouper.add(_issue("media_player.tv_local", device="tv"))
    await _flush(grouper, T0 + timedelta(minutes=10))
    assert len(_pushes(ha_client)) == 1

    grouper.add(_issue("sensor.tv_other", device="tv"))
    await _flush(grouper, T0 + timedelta(minutes=12))
    assert len(_pushes(ha_client)) == 1  # pushed 2 min ago


@pytest.mark.asyncio
async def test_steady_churn_cannot_hold_alerts_back_forever(grouper, ha_client) -> None:
    from ha_boss.notifications.alert_groups import MAX_WAIT

    start = datetime.now(UTC)
    grouper.add(_issue("sensor.freezer"))
    grouper._changed_at = start + MAX_WAIT  # something changed a moment ago
    await grouper.flush(start + MAX_WAIT - timedelta(seconds=1))
    ha_client.create_persistent_notification.assert_not_awaited()
    await grouper.flush(start + MAX_WAIT + timedelta(seconds=1))
    ha_client.create_persistent_notification.assert_awaited_once()


@pytest.mark.asyncio
async def test_rollup_clears_the_replaced_device_pushes_from_the_phone(grouper, ha_client) -> None:
    grouper.add(_issue("sensor.door", device="door", entry="mqtt1"))
    grouper.add(_issue("sensor.window", device="window", entry="mqtt1"))
    await _flush(grouper)
    grouper.add(_issue("sensor.garage", device="garage", entry="mqtt1"))
    await _flush(grouper, T0 + timedelta(minutes=1))

    cleared = sorted(
        p["data"]["tag"] for p in _pushes(ha_client) if p["message"] == "clear_notification"
    )
    assert cleared == ["haboss_issue_detected_device_door", "haboss_issue_detected_device_window"]

    # Plain recoveries leave the push alone (as before grouping)
    for entity_id in ("sensor.door", "sensor.window", "sensor.garage"):
        grouper.remove(entity_id)
    await _flush(grouper, T0 + timedelta(minutes=2))
    assert len([p for p in _pushes(ha_client) if p["message"] == "clear_notification"]) == 2


@pytest.mark.asyncio
async def test_concurrent_add_during_flush_is_sent_by_the_next_flush(grouper, ha_client) -> None:
    async def add_while_sending(**_kwargs: Any) -> None:
        if ha_client.create_persistent_notification.await_count == 1:
            grouper.add(_issue("sensor.second"))

    ha_client.create_persistent_notification.side_effect = add_while_sending
    grouper.add(_issue("sensor.first"))
    await _flush(grouper)
    await _flush(grouper, T0 + timedelta(seconds=10))
    assert sorted(c["notification_id"] for c in _created(ha_client)) == [
        "haboss_issue_detected_sensor_first",
        "haboss_issue_detected_sensor_second",
    ]


@pytest.mark.asyncio
async def test_dry_run_still_updates_grouped_alerts(config, ha_client) -> None:
    config.mode = "dry_run"
    manager = NotificationManager(config, ha_client)
    manager.notify = AsyncMock(wraps=manager.notify)
    grouper = AlertGrouper(config, manager)
    for n in range(3):
        grouper.add(_issue(f"light.hexa_{n}", device="hexa"))
    await _flush(grouper)
    grouper.remove("light.hexa_0")
    await _flush(grouper, T0 + timedelta(minutes=1))
    assert manager.notify.await_count == 2


@pytest.mark.asyncio
async def test_alert_stays_known_when_its_dismiss_is_interrupted(grouper, ha_client) -> None:
    import asyncio

    grouper.add(_issue("sensor.freezer"))
    await _flush(grouper)
    grouper.remove("sensor.freezer")
    ha_client.call_service.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await _flush(grouper, T0 + timedelta(minutes=1))

    ha_client.call_service.side_effect = None
    await _flush(grouper, T0 + timedelta(minutes=2))  # e.g. the final flush at shutdown
    assert _dismissed(ha_client)[-1] == "haboss_issue_detected_sensor_freezer"


@pytest.mark.asyncio
async def test_failed_dismiss_is_retried(grouper, ha_client) -> None:
    grouper.add(_issue("sensor.freezer"))
    await _flush(grouper)
    grouper.remove("sensor.freezer")
    ha_client.call_service.side_effect = [RuntimeError("HA down"), None]
    await _flush(grouper, T0 + timedelta(minutes=1))
    await _flush(grouper, T0 + timedelta(minutes=2))
    await _flush(grouper, T0 + timedelta(minutes=3))  # done: nothing more to dismiss

    dismiss_calls = [c for c in ha_client.call_service.await_args_list if c.args[1] == "dismiss"]
    assert len(dismiss_calls) == 2
