"""Tests for RepairsMonitor (alerts for Home Assistant repair issues)."""

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

from ha_boss.core.config import Config, HomeAssistantConfig
from ha_boss.core.types import RepairIssue
from ha_boss.monitoring.repairs_monitor import FULL_REFRESH, RESOLVE_HOLD, RepairsMonitor

T0 = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
GRACE = timedelta(seconds=300)

TITLES = {
    "component.zwave_js.issues.device_config_file_changed.title": (
        "Device configuration file changed: {device_name}"
    ),
    "component.zwave_js.issues.device_config_file_changed.description": "Long text",
}


def _item(
    issue_id: str = "device_config_file_changed.n12",
    *,
    domain: str = "zwave_js",
    severity: str = "error",
    ignored: bool = False,
    key: str | None = "device_config_file_changed",
    placeholders: dict[str, str] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "domain": domain,
        "issue_id": issue_id,
        "severity": severity,
        "ignored": ignored,
        "dismissed_version": "2026.12.3" if ignored else None,
        "is_fixable": True,
        "translation_key": key,
        "translation_placeholders": (
            {"device_name": "Front Door Lock"} if placeholders is None else placeholders
        ),
        "learn_more_url": None,
        "breaks_in_ha_version": None,
        "created": "2026-12-21T11:58:00+00:00",
        **extra,
    }


@pytest.fixture
def config() -> Config:
    return Config(home_assistant=HomeAssistantConfig(url="http://ha:8123", token="t"))


@pytest.fixture
def ha_client() -> AsyncMock:
    client = AsyncMock()
    client.get_repair_issues = AsyncMock(return_value=[])
    client.get_translations = AsyncMock(return_value=TITLES)
    return client


@pytest.fixture
def callbacks() -> tuple[AsyncMock, AsyncMock]:
    return AsyncMock(return_value=True), AsyncMock()


@pytest.fixture
def monitor(config, ha_client, callbacks) -> RepairsMonitor:
    on_issue, on_resolved = callbacks
    return RepairsMonitor(config, ha_client, on_issue=on_issue, on_resolved=on_resolved)


def _alerted(callbacks) -> list[RepairIssue]:
    return [c.args[0] for c in callbacks[0].await_args_list]


def _resolved(callbacks) -> list[RepairIssue]:
    return [c.args[0] for c in callbacks[1].await_args_list]


@pytest.mark.asyncio
async def test_issue_alerts_once_after_the_grace_period(monitor, ha_client, callbacks) -> None:
    ha_client.get_repair_issues.return_value = [_item()]
    await monitor.check(T0)
    assert _alerted(callbacks) == []

    await monitor.check(T0 + GRACE)
    [issue] = _alerted(callbacks)
    assert issue == RepairIssue(
        domain="zwave_js",
        issue_id="device_config_file_changed.n12",
        severity="error",
        title="Device configuration file changed: Front Door Lock",
        created=datetime(2026, 12, 21, 11, 58, tzinfo=UTC),
        is_fixable=True,
    )

    await monitor.check(T0 + GRACE + timedelta(minutes=1))
    assert len(_alerted(callbacks)) == 1


@pytest.mark.asyncio
async def test_removed_issue_clears_its_alert_after_the_hold(monitor, ha_client, callbacks) -> None:
    ha_client.get_repair_issues.return_value = [_item()]
    await monitor.check(T0)
    await monitor.check(T0 + GRACE)
    ha_client.get_repair_issues.return_value = []
    monitor.request_refresh()
    gone = T0 + GRACE + timedelta(seconds=30)
    await monitor.check(gone)
    assert _resolved(callbacks) == []
    await monitor.check(gone + RESOLVE_HOLD)
    assert _resolved(callbacks) == _alerted(callbacks)


@pytest.mark.asyncio
async def test_issue_back_within_the_hold_is_neither_cleared_nor_pushed_again(
    monitor, ha_client, callbacks
) -> None:
    """E.g. a Home Assistant restart, until the integration raises the issue again."""
    ha_client.get_repair_issues.return_value = [_item()]
    await monitor.check(T0)
    await monitor.check(T0 + GRACE)
    ha_client.get_repair_issues.return_value = []
    monitor.request_refresh()
    await monitor.check(T0 + GRACE + timedelta(seconds=30))
    ha_client.get_repair_issues.return_value = [_item()]
    monitor.request_refresh()
    await monitor.check(T0 + GRACE + RESOLVE_HOLD)
    ha_client.get_repair_issues.return_value = []
    monitor.request_refresh()
    await monitor.check(T0 + GRACE + RESOLVE_HOLD + timedelta(seconds=30))
    assert _resolved(callbacks) == []  # its missing time restarted
    assert len(_alerted(callbacks)) == 1


@pytest.mark.asyncio
async def test_issue_raised_again_after_clearing_alerts_again(
    monitor, ha_client, callbacks
) -> None:
    ha_client.get_repair_issues.return_value = [_item()]
    await monitor.check(T0)
    await monitor.check(T0 + GRACE)
    ha_client.get_repair_issues.return_value = [_item(ignored=True)]
    monitor.request_refresh()
    await monitor.check(T0 + GRACE + timedelta(seconds=30))
    ha_client.get_repair_issues.return_value = [_item()]
    monitor.request_refresh()
    later = T0 + GRACE + timedelta(minutes=1)
    await monitor.check(later)
    await monitor.check(later + GRACE)
    assert len(_alerted(callbacks)) == 2


@pytest.mark.asyncio
async def test_undelivered_alert_is_still_cleared(monitor, ha_client, callbacks) -> None:
    callbacks[0].return_value = False
    ha_client.get_repair_issues.return_value = [_item()]
    await monitor.check(T0)
    await monitor.check(T0 + GRACE)
    ha_client.get_repair_issues.return_value = [_item(ignored=True)]
    monitor.request_refresh()
    await monitor.check(T0 + GRACE + timedelta(seconds=30))
    assert len(_resolved(callbacks)) == 1


@pytest.mark.asyncio
async def test_alerting_resumes_after_the_settling_period(monitor, ha_client, callbacks) -> None:
    ha_client.get_repair_issues.return_value = [_item()]
    monitor.begin_settling_period(60)
    start = datetime.now(UTC)
    await monitor.check(start)
    await monitor.check(start + GRACE)
    assert len(_alerted(callbacks)) == 1


@pytest.mark.asyncio
async def test_ignore_matches_the_integration_an_issue_is_about(
    config, monitor, ha_client, callbacks
) -> None:
    config.monitoring.repairs.ignore = ["huesyncbox"]
    ha_client.get_repair_issues.return_value = [
        _item("orphan", domain="homeassistant", issue_domain="huesyncbox")
    ]
    await monitor.check(T0)
    await monitor.check(T0 + GRACE)
    assert _alerted(callbacks) == []


@pytest.mark.asyncio
async def test_title_by_issue_id_without_a_translation_key(monitor, ha_client, callbacks) -> None:
    ha_client.get_translations.return_value = {
        "component.zwave_js.issues.no_key_issue.title": "Translated by issue ID"
    }
    ha_client.get_repair_issues.return_value = [_item("no_key_issue", key=None)]
    await monitor.check(T0)
    await monitor.check(T0 + GRACE)
    assert _alerted(callbacks)[0].title == "Translated by issue ID"


@pytest.mark.asyncio
async def test_issue_ignored_in_home_assistant_clears_its_alert(
    monitor, ha_client, callbacks
) -> None:
    ha_client.get_repair_issues.return_value = [_item()]
    await monitor.check(T0)
    await monitor.check(T0 + GRACE)
    ha_client.get_repair_issues.return_value = [_item(ignored=True)]
    monitor.request_refresh()
    await monitor.check(T0 + GRACE + timedelta(seconds=30))
    assert len(_resolved(callbacks)) == 1


@pytest.mark.asyncio
async def test_issue_gone_within_the_grace_period_never_alerts(
    monitor, ha_client, callbacks
) -> None:
    ha_client.get_repair_issues.return_value = [_item()]
    await monitor.check(T0)
    ha_client.get_repair_issues.return_value = []
    monitor.request_refresh()
    await monitor.check(T0 + timedelta(minutes=1))
    ha_client.get_repair_issues.return_value = [_item()]
    monitor.request_refresh()
    await monitor.check(T0 + GRACE)
    assert _alerted(callbacks) == []  # its grace restarted when it came back
    assert _resolved(callbacks) == []


@pytest.mark.asyncio
async def test_filters_by_severity_ignored_and_ignore_list(
    config, monitor, ha_client, callbacks
) -> None:
    config.monitoring.repairs.ignore = ["hacs", "deprecated_*"]
    ha_client.get_repair_issues.return_value = [
        _item("warn", severity="warning"),
        _item("ignored", ignored=True),
        _item("from_hacs", domain="hacs"),
        _item("deprecated_yaml", domain="homeassistant"),
        _item("unknown_severity", severity="bogus"),
        _item("crit", severity="critical"),
        _item("err"),
    ]
    await monitor.check(T0)
    await monitor.check(T0 + GRACE)
    assert sorted(i.issue_id for i in _alerted(callbacks)) == ["crit", "err"]


@pytest.mark.asyncio
async def test_min_severity_warning_includes_warnings(
    config, monitor, ha_client, callbacks
) -> None:
    config.monitoring.repairs.min_severity = "warning"
    ha_client.get_repair_issues.return_value = [_item("warn", severity="warning")]
    await monitor.check(T0)
    await monitor.check(T0 + GRACE)
    assert [i.issue_id for i in _alerted(callbacks)] == ["warn"]


@pytest.mark.asyncio
async def test_undelivered_alert_is_retried_until_delivered(monitor, ha_client, callbacks) -> None:
    on_issue = callbacks[0]
    on_issue.side_effect = [False, RuntimeError("boom"), True]
    ha_client.get_repair_issues.return_value = [_item()]
    await monitor.check(T0)
    for n in range(4):
        await monitor.check(T0 + GRACE + timedelta(seconds=30 * n))
    assert on_issue.await_count == 3


@pytest.mark.asyncio
async def test_lists_again_only_when_due(monitor, ha_client) -> None:
    await monitor.check(T0)
    await monitor.check(T0 + timedelta(seconds=30))
    assert ha_client.get_repair_issues.await_count == 1
    monitor.request_refresh()
    await monitor.check(T0 + timedelta(seconds=60))
    assert ha_client.get_repair_issues.await_count == 2
    await monitor.check(T0 + timedelta(seconds=60) + FULL_REFRESH)
    assert ha_client.get_repair_issues.await_count == 3


@pytest.mark.asyncio
async def test_failed_listing_keeps_the_last_one_and_retries(
    monitor, ha_client, callbacks, caplog
) -> None:
    ha_client.get_repair_issues.return_value = [_item()]
    await monitor.check(T0)
    await monitor.check(T0 + GRACE)
    ha_client.get_repair_issues.side_effect = RuntimeError("HA down")
    monitor.request_refresh()
    await monitor.check(T0 + GRACE + timedelta(seconds=30))
    await monitor.check(T0 + GRACE + timedelta(seconds=60))
    assert _resolved(callbacks) == []  # not taken as the issue going away
    assert ha_client.get_repair_issues.await_count == 4  # retried every check
    assert caplog.text.count("Could not list Home Assistant repair issues") == 1


@pytest.mark.asyncio
async def test_event_during_a_listing_is_not_lost(monitor, ha_client) -> None:
    async def list_issues() -> list[dict[str, Any]]:
        monitor.request_refresh()  # Home Assistant reports a change meanwhile
        return []

    ha_client.get_repair_issues.side_effect = list_issues
    await monitor.check(T0)
    await monitor.check(T0 + timedelta(seconds=30))
    assert ha_client.get_repair_issues.await_count == 2


@pytest.mark.asyncio
async def test_settling_period_holds_alerts_and_clears(monitor, ha_client, callbacks) -> None:
    ha_client.get_repair_issues.return_value = [_item()]
    await monitor.check(T0)
    await monitor.check(T0 + GRACE)
    ha_client.get_repair_issues.return_value = [_item("other")]
    listings = ha_client.get_repair_issues.await_count
    monitor.begin_settling_period(3600)
    await monitor.check(T0 + GRACE + timedelta(seconds=30))
    assert len(_alerted(callbacks)) == 1
    assert _resolved(callbacks) == []
    assert ha_client.get_repair_issues.await_count == listings + 1  # but it listed them


@pytest.mark.asyncio
async def test_titles_fall_back_and_are_fetched_once_per_domain(
    config, monitor, ha_client, callbacks
) -> None:
    config.monitoring.repairs.grace_period_seconds = 0
    ha_client.get_translations.side_effect = [RuntimeError("no"), TITLES]
    ha_client.get_repair_issues.return_value = [_item()]
    await monitor.check(T0)
    assert _alerted(callbacks)[0].title == "Device config file changed"

    ha_client.get_repair_issues.return_value = [_item(), _item("device_config_file_changed.n9")]
    for n in range(1, 3):
        monitor.request_refresh()
        await monitor.check(T0 + GRACE + timedelta(seconds=30 * n))
    assert ha_client.get_translations.await_count == 2  # retried once, then cached
    titles = {i.issue_id: i.title for i in monitor._open.values()}
    assert titles["device_config_file_changed.n12"].endswith("Front Door Lock")


@pytest.mark.asyncio
async def test_domain_without_titles_is_asked_again(config, monitor, ha_client, callbacks) -> None:
    """E.g. right after a Home Assistant restart, before the integration's strings load."""
    config.monitoring.repairs.grace_period_seconds = 0
    ha_client.get_translations.side_effect = [{}, TITLES]
    ha_client.get_repair_issues.return_value = [_item()]
    await monitor.check(T0)
    assert _alerted(callbacks)[0].title == "Device config file changed"
    monitor.request_refresh()
    await monitor.check(T0 + timedelta(seconds=30))
    assert ha_client.get_translations.await_count == 2
    [issue] = monitor._open.values()
    assert issue.title.endswith("Front Door Lock")


@pytest.mark.asyncio
async def test_undelivered_alert_back_within_the_hold_is_retried_without_a_new_grace(
    monitor, ha_client, callbacks
) -> None:
    callbacks[0].side_effect = [False, True]
    ha_client.get_repair_issues.return_value = [_item()]
    await monitor.check(T0)
    await monitor.check(T0 + GRACE)
    ha_client.get_repair_issues.return_value = []
    monitor.request_refresh()
    await monitor.check(T0 + GRACE + timedelta(seconds=30))
    ha_client.get_repair_issues.return_value = [_item()]
    monitor.request_refresh()
    await monitor.check(T0 + GRACE + timedelta(seconds=60))
    assert callbacks[0].await_count == 2
    assert _resolved(callbacks) == []


@pytest.mark.asyncio
async def test_issue_back_after_clearing_gets_a_new_grace_period(
    monitor, ha_client, callbacks
) -> None:
    ha_client.get_repair_issues.return_value = [_item()]
    await monitor.check(T0)
    await monitor.check(T0 + GRACE)
    ha_client.get_repair_issues.return_value = []
    monitor.request_refresh()
    gone = T0 + GRACE + timedelta(seconds=30)
    await monitor.check(gone)
    await monitor.check(gone + RESOLVE_HOLD)
    assert len(_resolved(callbacks)) == 1
    ha_client.get_repair_issues.return_value = [_item()]
    monitor.request_refresh()
    back = gone + RESOLVE_HOLD + timedelta(seconds=30)
    await monitor.check(back)
    assert len(_alerted(callbacks)) == 1
    await monitor.check(back + GRACE)
    assert len(_alerted(callbacks)) == 2


@pytest.mark.asyncio
async def test_learn_more_url_must_be_http_and_times_default_to_utc(
    config, monitor, ha_client, callbacks
) -> None:
    config.monitoring.repairs.grace_period_seconds = 0
    ha_client.get_repair_issues.return_value = [
        _item("a", learn_more_url="https://www.home-assistant.io/x", created="2026-12-21T11:58:00"),
        _item("b", learn_more_url="javascript:alert(1)"),
        _item("c", learn_more_url="homeassistant://config/integrations"),
    ]
    await monitor.check(T0)
    issues = {i.issue_id: i for i in _alerted(callbacks)}
    assert issues["a"].learn_more_url == "https://www.home-assistant.io/x"
    assert issues["a"].created == datetime(2026, 12, 21, 11, 58, tzinfo=UTC)
    assert issues["b"].learn_more_url is None
    assert issues["c"].learn_more_url is None


@pytest.mark.asyncio
async def test_unknown_placeholder_is_left_as_is(monitor, ha_client, callbacks) -> None:
    ha_client.get_repair_issues.return_value = [_item(placeholders={})]
    await monitor.check(T0)
    await monitor.check(T0 + GRACE)
    assert _alerted(callbacks)[0].title == "Device configuration file changed: {device_name}"


@pytest.mark.asyncio
async def test_failed_resolve_is_logged_not_retried(monitor, ha_client, callbacks, caplog) -> None:
    callbacks[1].side_effect = RuntimeError("HA down")
    ha_client.get_repair_issues.return_value = [_item()]
    await monitor.check(T0)
    await monitor.check(T0 + GRACE)
    ha_client.get_repair_issues.return_value = [_item(ignored=True)]
    monitor.request_refresh()
    await monitor.check(T0 + GRACE + timedelta(seconds=30))
    await monitor.check(T0 + GRACE + timedelta(seconds=60))
    assert callbacks[1].await_count == 1
    assert "Failed to clear alert for repair issue" in caplog.text
