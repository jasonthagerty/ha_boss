"""Tests for the config entry (integration failure / reauth) monitor."""

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

from ha_boss.core.config import Config, HomeAssistantConfig
from ha_boss.core.types import ConfigEntryProblem
from ha_boss.monitoring.config_entry_monitor import KIND_CHANGE_HOLD, ConfigEntryMonitor

GRACE = timedelta(seconds=300)
CLOUD_GRACE = timedelta(seconds=900)


def _entry(
    entry_id: str = "e1",
    state: str = "loaded",
    domain: str = "hue",
    title: str = "Hue Bridge",
    reason: str | None = None,
    disabled_by: str | None = None,
    source: str = "user",
) -> dict[str, Any]:
    return {
        "entry_id": entry_id,
        "state": state,
        "domain": domain,
        "title": title,
        "reason": reason,
        "disabled_by": disabled_by,
        "source": source,
    }


def _snapshot(*entries: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"type": None, "entry": e} for e in entries]


def _updated(entry: dict[str, Any], change: str = "updated") -> list[dict[str, Any]]:
    return [{"type": change, "entry": entry}]


def _reauth_flow(
    flow_id: str = "f1", entry_id: str = "e1", handler: str = "hue", change: str | None = "added"
) -> list[dict[str, Any]]:
    flow = {
        "flow_id": flow_id,
        "handler": handler,
        "step_id": "reauth_confirm",
        "context": {"source": "reauth", "entry_id": entry_id},
    }
    return [{"type": change, "flow_id": flow_id, "flow": flow}]


@pytest.fixture
def config() -> Config:
    return Config(home_assistant=HomeAssistantConfig(url="http://ha:8123", token="t"))


@pytest.fixture
def callbacks() -> tuple[AsyncMock, AsyncMock]:
    return AsyncMock(return_value=True), AsyncMock()


@pytest.fixture
def monitor(config: Config, callbacks: tuple[AsyncMock, AsyncMock]) -> ConfigEntryMonitor:
    on_problem, on_resolved = callbacks
    return ConfigEntryMonitor(config, on_problem=on_problem, on_resolved=on_resolved)


def _later(delta: timedelta) -> datetime:
    """A check time ``delta`` after now (events stamp problems with the real clock)."""
    return datetime.now(UTC) + delta


def _reported(on_problem: AsyncMock) -> list[ConfigEntryProblem]:
    return [c.args[0] for c in on_problem.await_args_list]


@pytest.mark.asyncio
async def test_failed_entry_alerts_once_after_grace(monitor, callbacks) -> None:
    on_problem, _ = callbacks
    monitor.handle_entries_event(_snapshot(_entry(state="setup_error", reason="Bridge offline")))

    await monitor.check(_later(GRACE - timedelta(seconds=5)))
    on_problem.assert_not_awaited()

    await monitor.check(_later(GRACE + timedelta(seconds=1)))
    await monitor.check(_later(GRACE + timedelta(seconds=60)))

    [problem] = _reported(on_problem)
    assert (problem.entry_id, problem.domain, problem.title) == ("e1", "hue", "Hue Bridge")
    assert (problem.kind, problem.reason, problem.is_cloud) == (
        "setup_error",
        "Bridge offline",
        False,
    )


@pytest.mark.parametrize(
    "state", ["setup_error", "setup_retry", "migration_error", "failed_unload"]
)
@pytest.mark.asyncio
async def test_each_failed_state_is_a_problem(monitor, callbacks, state: str) -> None:
    on_problem, _ = callbacks
    monitor.handle_entries_event(_snapshot(_entry(state=state)))
    await monitor.check(_later(GRACE + timedelta(seconds=1)))
    assert [p.kind for p in _reported(on_problem)] == [state]


@pytest.mark.parametrize(
    "entry",
    [
        _entry(state="loaded"),
        _entry(state="not_loaded"),
        _entry(state="setup_in_progress"),
        _entry(state="unload_in_progress"),
        _entry(state="setup_error", disabled_by="user"),
        _entry(state="setup_error", source="ignore"),
    ],
    ids=["loaded", "not_loaded", "setup_in_progress", "unload_in_progress", "disabled", "ignored"],
)
@pytest.mark.asyncio
async def test_healthy_disabled_and_ignored_entries_never_alert(
    monitor, callbacks, entry: dict[str, Any]
) -> None:
    on_problem, _ = callbacks
    monitor.handle_entries_event(_snapshot(entry))
    await monitor.check(_later(timedelta(days=1)))
    on_problem.assert_not_awaited()


@pytest.mark.parametrize("pattern", ["hue", "h*", "e1"])
@pytest.mark.asyncio
async def test_ignore_list_matches_domain_or_entry_id(config, callbacks, pattern: str) -> None:
    on_problem, on_resolved = callbacks
    config.monitoring.config_entries.ignore = [pattern]
    monitor = ConfigEntryMonitor(config, on_problem=on_problem, on_resolved=on_resolved)
    monitor.handle_entries_event(_snapshot(_entry(state="setup_error")))
    monitor.handle_flows_event(_reauth_flow())
    await monitor.check(_later(timedelta(days=1)))
    on_problem.assert_not_awaited()


@pytest.mark.asyncio
async def test_recovery_after_alert_resolves(monitor, callbacks) -> None:
    on_problem, on_resolved = callbacks
    monitor.handle_entries_event(_snapshot(_entry(state="setup_retry")))
    await monitor.check(_later(GRACE + timedelta(seconds=1)))

    monitor.handle_entries_event(_updated(_entry(state="loaded")))
    await monitor.check(_later(GRACE + timedelta(seconds=31)))
    await monitor.check(_later(GRACE + timedelta(seconds=61)))

    [resolved] = [c.args[0] for c in on_resolved.await_args_list]
    assert resolved == _reported(on_problem)[0]


@pytest.mark.asyncio
async def test_recovery_within_grace_is_silent(monitor, callbacks) -> None:
    on_problem, on_resolved = callbacks
    monitor.handle_entries_event(_snapshot(_entry(state="setup_retry")))
    await monitor.check(_later(timedelta(seconds=30)))
    monitor.handle_entries_event(_updated(_entry(state="loaded")))
    await monitor.check(_later(GRACE * 2))
    on_problem.assert_not_awaited()
    on_resolved.assert_not_awaited()


@pytest.mark.asyncio
async def test_removed_entry_resolves(monitor, callbacks) -> None:
    _, on_resolved = callbacks
    failed = _entry(state="setup_error")
    monitor.handle_entries_event(_snapshot(failed))
    await monitor.check(_later(GRACE + timedelta(seconds=1)))

    monitor.handle_entries_event(_updated(failed, change="removed"))
    await monitor.check(_later(GRACE + timedelta(seconds=31)))
    on_resolved.assert_awaited_once()


@pytest.mark.asyncio
async def test_reauth_flow_on_loaded_entry_alerts(monitor, callbacks) -> None:
    """Auth failing while running leaves the entry loaded; only the flow shows it."""
    on_problem, on_resolved = callbacks
    monitor.handle_entries_event(_snapshot(_entry(state="loaded")))
    monitor.handle_flows_event(_reauth_flow())
    await monitor.check(_later(GRACE + timedelta(seconds=1)))

    [problem] = _reported(on_problem)
    assert (problem.kind, problem.title, problem.domain) == ("reauth", "Hue Bridge", "hue")

    # The user re-authenticates: HA removes the flow (the event carries only its id)
    monitor.handle_flows_event([{"type": "removed", "flow_id": "f1"}])
    await monitor.check(_later(GRACE + timedelta(seconds=31)))
    on_resolved.assert_awaited_once()


@pytest.mark.asyncio
async def test_reauth_for_unknown_entry_uses_flow_handler(monitor, callbacks) -> None:
    on_problem, _ = callbacks
    monitor.handle_flows_event(_reauth_flow(entry_id="e9", handler="spotify"))
    await monitor.check(_later(GRACE + timedelta(seconds=1)))
    [problem] = _reported(on_problem)
    assert (problem.entry_id, problem.domain, problem.title) == ("e9", "spotify", "spotify")


@pytest.mark.asyncio
async def test_non_reauth_flows_are_ignored(monitor, callbacks) -> None:
    on_problem, _ = callbacks
    discovery = {
        "flow_id": "f2",
        "handler": "hue",
        "context": {"source": "zeroconf", "unique_id": "abc"},
    }
    monitor.handle_flows_event([{"type": "added", "flow_id": "f2", "flow": discovery}])
    await monitor.check(_later(timedelta(days=1)))
    on_problem.assert_not_awaited()


@pytest.mark.asyncio
async def test_change_of_kind_realerts_without_restarting_the_episode(monitor, callbacks) -> None:
    """setup_retry -> reauth sends a new alert; the episode start is kept."""
    on_problem, on_resolved = callbacks
    monitor.handle_entries_event(_snapshot(_entry(state="setup_retry")))
    await monitor.check(_later(GRACE + timedelta(seconds=1)))

    monitor.handle_flows_event(_reauth_flow())
    # Held for KIND_CHANGE_HOLD (measured between checks), then replaces the alert
    await monitor.check(_later(GRACE + timedelta(seconds=31)))
    await monitor.check(_later(GRACE + timedelta(seconds=61)))
    assert on_problem.await_count == 1
    await monitor.check(_later(GRACE + timedelta(seconds=31) + KIND_CHANGE_HOLD))

    first, second = _reported(on_problem)
    assert (first.kind, second.kind) == ("setup_retry", "reauth")
    assert second.since == first.since
    # The monitor tells the callback which alert it replaces
    assert on_problem.await_args_list[1].args[1] == first
    assert on_problem.await_args_list[0].args[1] is None
    on_resolved.assert_not_awaited()


@pytest.mark.asyncio
async def test_reconnect_snapshot_drops_stale_flows_and_keeps_episode_start(
    monitor, callbacks
) -> None:
    on_problem, on_resolved = callbacks
    monitor.handle_entries_event(_snapshot(_entry(state="setup_retry")))
    monitor.handle_flows_event(_reauth_flow(entry_id="e2", handler="spotify"))
    await monitor.check(_later(timedelta(seconds=30)))

    # Reconnect: fresh snapshots. The reauth flow is gone; e1 still retrying.
    monitor.handle_entries_event(_snapshot(_entry(state="setup_retry")))
    monitor.handle_flows_event([])
    await monitor.check(_later(GRACE + timedelta(seconds=1)))

    # e1's grace ran from the first snapshot, so it alerts now; e2 never does.
    assert [p.entry_id for p in _reported(on_problem)] == ["e1"]
    on_resolved.assert_not_awaited()


@pytest.mark.asyncio
async def test_cloud_setup_failure_uses_cloud_grace_but_reauth_does_not(config, callbacks) -> None:
    on_problem, on_resolved = callbacks
    monitor = ConfigEntryMonitor(
        config,
        on_problem=on_problem,
        on_resolved=on_resolved,
        is_cloud_domain=lambda domain: domain == "spotify",
    )
    monitor.handle_entries_event(
        _snapshot(
            _entry("c1", state="setup_retry", domain="spotify", title="Spotify"),
            _entry("c2", state="loaded", domain="spotify", title="Spotify 2"),
        )
    )
    monitor.handle_flows_event(_reauth_flow(entry_id="c2", handler="spotify"))

    await monitor.check(_later(GRACE + timedelta(seconds=1)))
    [reauth] = _reported(on_problem)
    assert (reauth.entry_id, reauth.kind, reauth.is_cloud) == ("c2", "reauth", False)

    await monitor.check(_later(CLOUD_GRACE + timedelta(seconds=1)))
    retry = _reported(on_problem)[1]
    assert (retry.entry_id, retry.kind, retry.is_cloud) == ("c1", "setup_retry", True)


@pytest.mark.asyncio
async def test_undelivered_alert_is_retried_until_delivered(monitor, callbacks) -> None:
    """A callback raising or returning False (not delivered) leaves the alert pending."""
    on_problem, _ = callbacks
    on_problem.side_effect = [RuntimeError("boom"), False, True]
    monitor.handle_entries_event(_snapshot(_entry(state="setup_error")))

    for seconds in (1, 31, 61, 91, 121):
        await monitor.check(_later(GRACE + timedelta(seconds=seconds)))
    assert on_problem.await_count == 3
    # Every attempt is a first alert, not a replacement
    assert all(c.args[1] is None for c in on_problem.await_args_list)


def test_integration_url_highlights_the_entry() -> None:
    problem = ConfigEntryProblem(
        entry_id="01ABC",
        domain="hue",
        title="Hue",
        kind="reauth",
        reason=None,
        since=datetime.now(UTC),
    )
    assert problem.integration_url == "/config/integrations/integration/hue?config_entry=01ABC"


@pytest.mark.asyncio
async def test_settling_window_holds_resolution_across_ha_restart(monitor, callbacks) -> None:
    """An HA restart briefly drops reauth flows; that must not clear and re-push the alert."""
    on_problem, on_resolved = callbacks
    monitor.handle_entries_event(_snapshot(_entry(state="loaded")))
    monitor.handle_flows_event(_reauth_flow())
    await monitor.check(_later(GRACE + timedelta(seconds=1)))
    assert on_problem.await_count == 1

    # Reconnect after the restart: settling starts, HA is still loading (no flows yet)
    monitor.begin_settling_period(int((GRACE + timedelta(seconds=120)).total_seconds()))
    monitor.handle_entries_event(_snapshot(_entry(state="setup_in_progress")))
    monitor.handle_flows_event([])
    await monitor.check(_later(GRACE + timedelta(seconds=30)))
    on_resolved.assert_not_awaited()

    # Setup fails auth again; the reauth flow is back before the window ends
    monitor.handle_entries_event(_updated(_entry(state="setup_error")))
    monitor.handle_flows_event(_reauth_flow(flow_id="f2"))
    await monitor.check(_later(GRACE + timedelta(seconds=121)))

    # Same kind as the alert already up: no resolve, no second push
    on_resolved.assert_not_awaited()
    assert on_problem.await_count == 1


@pytest.mark.asyncio
async def test_settling_window_still_resolves_real_recovery_afterwards(monitor, callbacks) -> None:
    _, on_resolved = callbacks
    monitor.handle_entries_event(_snapshot(_entry(state="setup_error")))
    await monitor.check(_later(GRACE + timedelta(seconds=1)))

    monitor.begin_settling_period(int((GRACE + timedelta(seconds=120)).total_seconds()))
    monitor.handle_entries_event(_snapshot(_entry(state="loaded")))
    await monitor.check(_later(GRACE + timedelta(seconds=30)))
    on_resolved.assert_not_awaited()
    await monitor.check(_later(GRACE + timedelta(seconds=121)))
    on_resolved.assert_awaited_once()


async def _retry_cycle(monitor: ConfigEntryMonitor, start: datetime, until: timedelta) -> list:
    """Replay HA's setup_retry backoff (5 s doubling, capped at 600 s; 8 s per setup).

    Returns the check times, one every 30 s, interleaved with the state changes HA
    sends: setup_in_progress at each retry, back to setup_retry when it fails.
    """
    events: list[tuple[datetime, str]] = []
    t, tries = start, 0
    while t - start < until:
        t += timedelta(seconds=min(2**tries * 5, 600))
        events += [(t, "setup_in_progress"), (t + timedelta(seconds=8), "setup_retry")]
        t += timedelta(seconds=8)
        tries += 1
    checks = [start + timedelta(seconds=s) for s in range(30, int(until.total_seconds()), 30)]
    timeline = sorted([(c, None) for c in checks] + events, key=lambda x: x[0])
    for when, state in timeline:
        if state is None:
            await monitor.check(when)
        else:
            monitor._entries["e1"] = _entry(state=state)
            monitor._update_episodes(when)
    return checks


@pytest.mark.asyncio
async def test_setup_retry_backoff_alerts_once_after_grace(monitor, callbacks) -> None:
    """Retries pass through setup_in_progress; that must not end the episode."""
    on_problem, on_resolved = callbacks
    start = datetime.now(UTC)
    monitor._entries["e1"] = _entry(state="setup_retry")
    monitor._update_episodes(start)

    await _retry_cycle(monitor, start, timedelta(hours=2))

    [problem] = _reported(on_problem)
    assert problem.kind == "setup_retry"
    assert problem.since == start
    on_resolved.assert_not_awaited()


@pytest.mark.asyncio
async def test_cloud_setup_retry_backoff_still_alerts_after_cloud_grace(config, callbacks) -> None:
    """Retry stretches never reach 900 s on their own; the episode must span them."""
    on_problem, on_resolved = callbacks
    monitor = ConfigEntryMonitor(
        config, on_problem=on_problem, on_resolved=on_resolved, is_cloud_domain=lambda d: True
    )
    start = datetime.now(UTC)
    monitor._entries["e1"] = _entry(state="setup_retry")
    monitor._update_episodes(start)

    await _retry_cycle(monitor, start, timedelta(hours=1))

    [problem] = _reported(on_problem)
    assert problem.is_cloud
    on_resolved.assert_not_awaited()


@pytest.mark.asyncio
async def test_in_progress_without_an_open_episode_is_not_a_problem(monitor, callbacks) -> None:
    on_problem, _ = callbacks
    monitor.handle_entries_event(_snapshot(_entry(state="setup_in_progress")))
    await monitor.check(_later(timedelta(days=1)))
    on_problem.assert_not_awaited()


@pytest.mark.asyncio
async def test_completing_reauth_does_not_push_a_spurious_setup_error(monitor, callbacks) -> None:
    """After the user re-authenticates, HA removes the flow, then reloads the entry."""
    on_problem, on_resolved = callbacks
    monitor.handle_entries_event(_snapshot(_entry(state="setup_error")))
    monitor.handle_flows_event(_reauth_flow())
    await monitor.check(_later(GRACE + timedelta(seconds=1)))
    assert [p.kind for p in _reported(on_problem)] == ["reauth"]

    monitor.handle_flows_event([{"type": "removed", "flow_id": "f1"}])  # -> setup_error
    await monitor.check(_later(GRACE + timedelta(seconds=31)))
    monitor.handle_entries_event(_updated(_entry(state="setup_in_progress")))
    await monitor.check(_later(GRACE + timedelta(seconds=41)))
    monitor.handle_entries_event(_updated(_entry(state="loaded")))
    await monitor.check(_later(GRACE + timedelta(seconds=71)))

    assert on_problem.await_count == 1
    on_resolved.assert_awaited_once()


@pytest.mark.asyncio
async def test_empty_snapshot_clears_state(monitor, callbacks) -> None:
    """What the WebSocket client sends when a re-subscribe is refused."""
    _, on_resolved = callbacks
    monitor.handle_entries_event(_snapshot(_entry(state="setup_error")))
    monitor.handle_flows_event(_reauth_flow(entry_id="e2", handler="spotify"))
    await monitor.check(_later(GRACE + timedelta(seconds=1)))

    monitor.handle_entries_event([])
    monitor.handle_flows_event([])
    await monitor.check(_later(GRACE + timedelta(seconds=31)))
    assert on_resolved.await_count == 2


@pytest.mark.asyncio
async def test_reset_forgets_everything_without_resolving(monitor, callbacks) -> None:
    """Refused subscriptions: HA Boss can't see entries, which isn't recovery."""
    on_problem, on_resolved = callbacks
    monitor.handle_entries_event(_snapshot(_entry(state="setup_error")))
    await monitor.check(_later(GRACE + timedelta(seconds=1)))

    monitor.reset()
    await monitor.check(_later(GRACE + timedelta(seconds=31)))
    on_resolved.assert_not_awaited()
    assert on_problem.await_count == 1


@pytest.mark.asyncio
async def test_not_loaded_keeps_an_open_episode_through_a_slow_ha_startup(
    monitor, callbacks
) -> None:
    on_problem, on_resolved = callbacks
    monitor.handle_entries_event(_snapshot(_entry(state="setup_error")))
    await monitor.check(_later(GRACE + timedelta(seconds=1)))

    # HA restarted; the entry waits in not_loaded well past the settling window
    monitor.handle_entries_event(_snapshot(_entry(state="not_loaded")))
    await monitor.check(_later(GRACE + timedelta(seconds=400)))
    monitor.handle_entries_event(_updated(_entry(state="setup_error")))
    await monitor.check(_later(GRACE + timedelta(seconds=430)))

    assert on_problem.await_count == 1
    on_resolved.assert_not_awaited()


@pytest.mark.asyncio
async def test_undelivered_kind_change_dismisses_the_old_alert_only_once(
    monitor, callbacks
) -> None:
    on_problem, _ = callbacks
    on_problem.side_effect = [True, False, False, True]
    monitor.handle_entries_event(_snapshot(_entry(state="setup_retry")))
    await monitor.check(_later(GRACE + timedelta(seconds=1)))
    monitor.handle_flows_event(_reauth_flow())

    t = GRACE + timedelta(seconds=31)
    for _ in range(6):
        await monitor.check(_later(t))
        t += timedelta(seconds=30)

    replaced = [c.args[1] for c in on_problem.await_args_list[1:]]
    assert [p.kind if p else None for p in replaced] == ["setup_retry", None, None]


@pytest.mark.asyncio
async def test_broken_push_service_does_not_loop_and_recovery_clears(config) -> None:
    """Real escalator + manager: the HA notification is the alert of record."""
    from ha_boss.notifications.escalation import NotificationEscalator
    from ha_boss.notifications.manager import NotificationManager

    config.mode = "production"
    config.notifications.mobile_push_services = ["notify.mobile_app_gone"]
    ha_client = AsyncMock()

    async def call_service(domain: str, service: str, data: dict) -> None:
        if domain == "notify":
            raise RuntimeError("service not found")

    ha_client.call_service = AsyncMock(side_effect=call_service)
    escalator = NotificationEscalator(config, NotificationManager(config, ha_client))

    async def on_problem(problem: ConfigEntryProblem, previous: ConfigEntryProblem | None) -> bool:
        return await escalator.notify_config_entry_problem(problem, replace=previous is not None)

    monitor = ConfigEntryMonitor(
        config, on_problem=on_problem, on_resolved=escalator.dismiss_config_entry_problem
    )
    monitor.handle_entries_event(_snapshot(_entry(state="setup_error")))
    for seconds in range(1, 601, 30):
        await monitor.check(_later(GRACE + timedelta(seconds=seconds)))

    assert ha_client.create_persistent_notification.await_count == 1
    pushes = [c for c in ha_client.call_service.await_args_list if c.args[0] == "notify"]
    assert len(pushes) == 1

    monitor.handle_entries_event(_updated(_entry(state="loaded")))
    await monitor.check(_later(GRACE + timedelta(seconds=631)))
    ha_client.call_service.assert_any_await(
        "persistent_notification", "dismiss", {"notification_id": "haboss_integration_problem_e1"}
    )


@pytest.mark.asyncio
async def test_entry_left_not_loaded_ends_its_episode(monitor, callbacks) -> None:
    """E.g. a failing entry unloaded by hand: the alert clears after NOT_LOADED_HOLD."""
    from ha_boss.monitoring.config_entry_monitor import NOT_LOADED_HOLD

    _, on_resolved = callbacks
    start = datetime.now(UTC)
    monitor._entries["e1"] = _entry(state="setup_error")
    monitor._update_episodes(start)
    await monitor.check(start + GRACE + timedelta(seconds=1))

    unloaded = start + GRACE + timedelta(seconds=30)
    monitor._entries["e1"] = _entry(state="not_loaded")
    monitor._update_episodes(unloaded)
    await monitor.check(unloaded + NOT_LOADED_HOLD - timedelta(seconds=30))
    on_resolved.assert_not_awaited()
    await monitor.check(unloaded + NOT_LOADED_HOLD)
    on_resolved.assert_awaited_once()


@pytest.mark.asyncio
async def test_events_arriving_while_an_alert_is_sent_are_safe(config) -> None:
    """The WebSocket listener runs event handlers while check() awaits a notification."""
    resolved: list[str] = []
    monitor: ConfigEntryMonitor

    async def on_problem(problem: ConfigEntryProblem, previous: ConfigEntryProblem | None) -> bool:
        # Mid-send: e1 recovers, e3 starts failing, e2 disappears
        monitor.handle_entries_event(
            _snapshot(_entry("e1", state="loaded"), _entry("e3", state="setup_error"))
        )
        return True

    async def on_resolved(problem: ConfigEntryProblem) -> None:
        resolved.append(problem.entry_id)

    monitor = ConfigEntryMonitor(config, on_problem=on_problem, on_resolved=on_resolved)
    monitor.handle_entries_event(
        _snapshot(_entry("e1", state="setup_error"), _entry("e2", state="setup_error"))
    )
    await monitor.check(_later(GRACE + timedelta(seconds=1)))

    # The alert sent for e1 is dismissed in the same check, since e1 recovered
    assert resolved == ["e1"]


@pytest.mark.asyncio
async def test_reset_during_a_resolve_is_safe(config) -> None:
    monitor: ConfigEntryMonitor
    resolved: list[str] = []

    async def on_resolved(problem: ConfigEntryProblem) -> None:
        resolved.append(problem.entry_id)
        monitor.reset()

    monitor = ConfigEntryMonitor(
        config, on_problem=AsyncMock(return_value=True), on_resolved=on_resolved
    )
    monitor.handle_entries_event(
        _snapshot(_entry("e1", state="setup_error"), _entry("e2", state="setup_error"))
    )
    await monitor.check(_later(GRACE + timedelta(seconds=1)))
    monitor.handle_entries_event(_snapshot())
    await monitor.check(_later(GRACE + timedelta(seconds=31)))
    assert len(resolved) == 1


def test_ignore_patterns_are_case_sensitive(config, callbacks) -> None:
    on_problem, on_resolved = callbacks
    config.monitoring.config_entries.ignore = ["HUE"]
    monitor = ConfigEntryMonitor(config, on_problem=on_problem, on_resolved=on_resolved)
    monitor.handle_entries_event(_snapshot(_entry(state="setup_error")))
    assert "e1" in monitor._open
