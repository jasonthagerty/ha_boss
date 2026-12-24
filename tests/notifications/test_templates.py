"""Tests for notification templates."""

from datetime import UTC, datetime, timedelta

import pytest

from ha_boss.notifications.templates import (
    ActionVerificationFailedTemplate,
    ConnectionErrorTemplate,
    IssueDetectedTemplate,
    NotificationContext,
    NotificationSeverity,
    NotificationTemplate,
    NotificationType,
    TemplateRegistry,
)


class TestNotificationTemplate:
    """Tests for NotificationTemplate base class."""

    def test_format_time_ago_just_now(self) -> None:
        """Test time ago formatting for recent times."""
        now = datetime.now(UTC)
        result = NotificationTemplate.format_time_ago(now)
        assert result == "just now"

    def test_format_time_ago_minutes(self) -> None:
        """Test time ago formatting for minutes."""
        dt = datetime.now(UTC) - timedelta(minutes=5)
        result = NotificationTemplate.format_time_ago(dt)
        assert result == "5 minutes ago"

    def test_format_time_ago_one_minute(self) -> None:
        """Test time ago formatting for one minute."""
        dt = datetime.now(UTC) - timedelta(minutes=1)
        result = NotificationTemplate.format_time_ago(dt)
        assert result == "1 minute ago"

    def test_format_time_ago_hours(self) -> None:
        """Test time ago formatting for hours."""
        dt = datetime.now(UTC) - timedelta(hours=3)
        result = NotificationTemplate.format_time_ago(dt)
        assert result == "3 hours ago"

    def test_format_time_ago_one_hour(self) -> None:
        """Test time ago formatting for one hour."""
        dt = datetime.now(UTC) - timedelta(hours=1)
        result = NotificationTemplate.format_time_ago(dt)
        assert result == "1 hour ago"

    def test_format_time_ago_days(self) -> None:
        """Test time ago formatting for days."""
        dt = datetime.now(UTC) - timedelta(days=2)
        result = NotificationTemplate.format_time_ago(dt)
        assert result == "2 days ago"

    def test_format_time_ago_one_day(self) -> None:
        """Test time ago formatting for one day."""
        dt = datetime.now(UTC) - timedelta(days=1)
        result = NotificationTemplate.format_time_ago(dt)
        assert result == "1 day ago"

    def test_format_time_ago_naive_datetime(self) -> None:
        """Test time ago formatting with naive datetime."""
        dt = datetime.now() - timedelta(minutes=5)
        result = NotificationTemplate.format_time_ago(dt)
        # Should handle naive datetime and return a reasonable time ago string
        assert result in [
            "just now",
            "5 minutes ago",
            "4 minutes ago",
            "6 minutes ago",
            "6 hours ago",
        ]

    def test_format_time_until_less_than_minute(self) -> None:
        """Test time until formatting for very soon."""
        dt = datetime.now(UTC) + timedelta(seconds=30)
        result = NotificationTemplate.format_time_until(dt)
        assert result == "less than a minute"

    def test_format_time_until_minutes(self) -> None:
        """Test time until formatting for minutes."""
        dt = datetime.now(UTC) + timedelta(minutes=10)
        result = NotificationTemplate.format_time_until(dt)
        # Allow for small timing differences due to test execution
        assert result in ["9 minutes", "10 minutes"]

    def test_format_time_until_hours(self) -> None:
        """Test time until formatting for hours."""
        dt = datetime.now(UTC) + timedelta(hours=2)
        result = NotificationTemplate.format_time_until(dt)
        # Allow for small timing differences due to test execution
        assert result in ["1 hour", "2 hours"]

    def test_format_time_until_days(self) -> None:
        """Test time until formatting for days."""
        dt = datetime.now(UTC) + timedelta(days=3)
        result = NotificationTemplate.format_time_until(dt)
        # Allow for small timing differences due to test execution
        assert result in ["2 days", "3 days"]

    def test_render_not_implemented(self) -> None:
        """Test that base class render raises NotImplementedError."""
        context = NotificationContext(
            notification_type=NotificationType.CONNECTION_ERROR,
            severity=NotificationSeverity.ERROR,
        )
        with pytest.raises(NotImplementedError):
            NotificationTemplate.render(context)


class TestIssueDetectedTemplate:
    """Tests for IssueDetectedTemplate."""

    def test_render_basic(self) -> None:
        """Test rendering an issue-detected notification."""
        context = NotificationContext(
            notification_type=NotificationType.ISSUE_DETECTED,
            severity=NotificationSeverity.WARNING,
            entity_id="binary_sensor.back_patio_motion",
            issue_type="unavailable",
            detected_at=datetime.now(UTC) - timedelta(minutes=5),
        )

        title, message = IssueDetectedTemplate.render(context)

        # Friendly derived name + state in the title
        assert "Back Patio Motion" in title
        assert "unavailable" in title
        assert "binary_sensor.back_patio_motion" in message
        assert "5 minutes ago" in message
        assert "acknowledge" in message.lower()

    def test_render_minimal(self) -> None:
        """Test rendering without optional detected_at."""
        context = NotificationContext(
            notification_type=NotificationType.ISSUE_DETECTED,
            severity=NotificationSeverity.WARNING,
            entity_id="sensor.test",
        )

        title, message = IssueDetectedTemplate.render(context)

        assert "sensor.test" in message
        # issue_type defaults to unavailable
        assert "unavailable" in title.lower()

    def test_render_with_integration_url(self) -> None:
        """A known integration URL renders as a markdown link."""
        url = "/config/integrations/integration/hue?config_entry=abc"
        context = NotificationContext(
            notification_type=NotificationType.ISSUE_DETECTED,
            severity=NotificationSeverity.WARNING,
            entity_id="light.kitchen",
            extra={"integration_url": url},
        )

        _, message = IssueDetectedTemplate.render(context)

        # Own paragraph (blank line before) so markdown doesn't run it into the status.
        assert f"\n\n[Open integration in Home Assistant]({url})" in message
        assert "Health" in message

    def test_render_without_integration_url_omits_link(self) -> None:
        context = NotificationContext(
            notification_type=NotificationType.ISSUE_DETECTED,
            severity=NotificationSeverity.WARNING,
            entity_id="light.kitchen",
        )

        _, message = IssueDetectedTemplate.render(context)

        assert "Open integration" not in message
        assert "](" not in message


class TestConnectionErrorTemplate:
    """Tests for ConnectionErrorTemplate."""

    def test_render_basic(self) -> None:
        """Test connection error rendering."""
        context = NotificationContext(
            notification_type=NotificationType.CONNECTION_ERROR,
            severity=NotificationSeverity.ERROR,
            error="Connection refused",
        )

        title, message = ConnectionErrorTemplate.render(context)

        assert title == "HA Boss: Connection Error"
        assert "Connection refused" in message
        assert "Home Assistant" in message
        assert "reconnect" in message.lower()

    def test_render_without_error(self) -> None:
        """Test connection error without error message."""
        context = NotificationContext(
            notification_type=NotificationType.CONNECTION_ERROR,
            severity=NotificationSeverity.ERROR,
        )

        title, message = ConnectionErrorTemplate.render(context)

        assert title == "HA Boss: Connection Error"
        assert "reconnect" in message.lower()


class TestTemplateRegistry:
    """Tests for TemplateRegistry."""

    def test_render_issue_detected(self) -> None:
        """Test registry renders issue detected correctly."""
        context = NotificationContext(
            notification_type=NotificationType.ISSUE_DETECTED,
            severity=NotificationSeverity.WARNING,
            entity_id="sensor.test",
            issue_type="stale",
        )

        title, message = TemplateRegistry.render(context)

        assert title  # pretty title with friendly name + state
        assert "sensor.test" in message

    def test_render_connection_error(self) -> None:
        """Test registry renders connection error correctly."""
        context = NotificationContext(
            notification_type=NotificationType.CONNECTION_ERROR,
            severity=NotificationSeverity.ERROR,
        )

        title, message = TemplateRegistry.render(context)

        assert title == "HA Boss: Connection Error"


class TestActionVerificationFailedTemplate:
    """Tests for ActionVerificationFailedTemplate."""

    def _make_context(
        self,
        entity_id: str = "light.bedroom",
        service: str = "light.turn_off",
        expected_state: str = "off",
        actual_state: str = "on",
        delay_seconds: int = 30,
    ) -> NotificationContext:
        return NotificationContext(
            notification_type=NotificationType.ACTION_VERIFICATION_FAILED,
            severity=NotificationSeverity.WARNING,
            entity_id=entity_id,
            extra={
                "service": service,
                "expected_state": expected_state,
                "actual_state": actual_state,
                "delay_seconds": delay_seconds,
            },
        )

    def test_title(self) -> None:
        """Template title carries the friendly name and a 'didn't respond' phrasing."""
        context = self._make_context()
        title, _ = ActionVerificationFailedTemplate.render(context)
        assert "Bedroom" in title
        assert "respond" in title.lower()

    def test_body_contains_entity_id(self) -> None:
        """Rendered body contains the target entity ID."""
        context = self._make_context(entity_id="switch.outlet")
        _, message = ActionVerificationFailedTemplate.render(context)
        assert "switch.outlet" in message

    def test_body_contains_service(self) -> None:
        """Rendered body contains the service that was called."""
        context = self._make_context(service="switch.turn_off")
        _, message = ActionVerificationFailedTemplate.render(context)
        assert "switch.turn_off" in message

    def test_body_contains_expected_and_actual_state(self) -> None:
        """Rendered body contains both expected and actual state."""
        context = self._make_context(expected_state="off", actual_state="on")
        _, message = ActionVerificationFailedTemplate.render(context)
        assert "off" in message
        assert "on" in message

    def test_body_contains_delay_seconds(self) -> None:
        """Rendered body contains the delay in seconds."""
        context = self._make_context(delay_seconds=45)
        _, message = ActionVerificationFailedTemplate.render(context)
        assert "45" in message

    def test_render_with_missing_extra_does_not_crash(self) -> None:
        """Rendering with no extra dict falls back to 'unknown' values gracefully."""
        context = NotificationContext(
            notification_type=NotificationType.ACTION_VERIFICATION_FAILED,
            severity=NotificationSeverity.WARNING,
            entity_id="light.bedroom",
            extra=None,
        )
        title, message = ActionVerificationFailedTemplate.render(context)
        assert "Bedroom" in title
        assert message  # Should not crash

    def test_registered_in_template_registry(self) -> None:
        """ActionVerificationFailedTemplate is registered and renders via TemplateRegistry."""
        context = NotificationContext(
            notification_type=NotificationType.ACTION_VERIFICATION_FAILED,
            severity=NotificationSeverity.WARNING,
            entity_id="light.bedroom",
            extra={
                "service": "light.turn_off",
                "expected_state": "off",
                "actual_state": "on",
                "delay_seconds": 30,
            },
        )
        title, message = TemplateRegistry.render(context)
        assert title  # pretty title
        assert "light.bedroom" in message


def test_integration_problem_template_setup_retry() -> None:
    from ha_boss.notifications.templates import (
        IntegrationProblemTemplate,
        NotificationContext,
        NotificationSeverity,
        NotificationType,
    )

    context = NotificationContext(
        notification_type=NotificationType.INTEGRATION_PROBLEM,
        severity=NotificationSeverity.WARNING,
        integration_id="01ABC",
        integration_name="Living Room TV",
        issue_type="setup_retry",
        extra={
            "domain": "webostv",
            "reason": "Connection refused",
            "integration_url": "/config/integrations/integration/webostv?config_entry=01ABC",
        },
    )
    title, message = IntegrationProblemTemplate.render(context)
    assert title == "⚠️ Living Room TV isn't ready (retrying setup)"
    assert "**Living Room TV** (`webostv` integration)" in message
    assert "Status: **setup_retry**." in message
    assert "Reason: Connection refused" in message
    assert "?config_entry=01ABC) to see details" in message
    assert "credentials" not in message


def test_integration_problem_template_reauth() -> None:
    from ha_boss.notifications.templates import (
        IntegrationProblemTemplate,
        NotificationContext,
        NotificationSeverity,
        NotificationType,
    )

    context = NotificationContext(
        notification_type=NotificationType.INTEGRATION_PROBLEM,
        severity=NotificationSeverity.ERROR,
        integration_name="Spotify",
        issue_type="reauth",
        extra={"domain": "spotify", "integration_url": "/config/integrations/integration/spotify"},
    )
    title, message = IntegrationProblemTemplate.render(context)
    assert title == "🛑 Spotify needs re-authentication"
    assert "sign in again" in message
    assert "to re-authenticate" in message
    assert "Reason:" not in message


def test_issue_group_template_lists_members_and_truncates() -> None:
    from ha_boss.notifications.templates import (
        IssueGroupTemplate,
        NotificationContext,
        NotificationSeverity,
        NotificationType,
    )

    members = [
        {"entity_id": f"light.hexa_{n:02d}", "name": f"Hexa {n:02d}", "issue_type": "unavailable"}
        for n in range(12)
    ]
    members[0]["issue_type"] = "unknown"
    context = NotificationContext(
        notification_type=NotificationType.ISSUE_GROUP,
        severity=NotificationSeverity.WARNING,
        extra={
            "group": "device",
            "name": "Glide Hexa",
            "members": members,
            "integration_url": "/config/devices/device/d1",
            "link_label": "Open device in Home Assistant",
        },
    )
    title, message = IssueGroupTemplate.render(context)
    assert title == "⚠️ Glide Hexa: 12 entities unhealthy"
    assert "- **Hexa 00** (`light.hexa_00`): unknown" in message
    assert "light.hexa_09" in message and "light.hexa_10" not in message
    assert "…and 2 more" in message
    assert "[Open device in Home Assistant](/config/devices/device/d1)" in message


def test_issue_group_template_integration_with_one_device() -> None:
    from ha_boss.notifications.templates import (
        IssueGroupTemplate,
        NotificationContext,
        NotificationSeverity,
        NotificationType,
    )

    members = [
        {"entity_id": f"light.h{n}", "name": f"H{n}", "issue_type": "stale", "device": "Hexa"}
        for n in range(2)
    ]
    context = NotificationContext(
        notification_type=NotificationType.ISSUE_GROUP,
        severity=NotificationSeverity.WARNING,
        extra={"group": "integration", "name": "core-mosquitto", "members": members},
    )
    title, message = IssueGroupTemplate.render(context)
    assert title == "⚠️ core-mosquitto: 2 entities unhealthy"
    assert "- Hexa — **H1** (`light.h1`): stale" in message
    assert "](" not in message  # no link without a URL


def test_repair_issue_template() -> None:
    from ha_boss.notifications.templates import RepairIssueTemplate

    context = NotificationContext(
        notification_type=NotificationType.REPAIR_ISSUE,
        severity=NotificationSeverity.ERROR,
        detected_at=datetime.now(UTC) - timedelta(hours=2),
        extra={
            "title": "Device configuration file changed: Front Door Lock",
            "domain": "zwave_js",
            "is_fixable": True,
            "integration_url": "/config/repairs",
            "breaks_in_ha_version": "2027.3.0",
            "learn_more_url": "https://example.org/docs",
        },
    )
    title, message = RepairIssueTemplate.render(context)
    assert title == "🛑 Repair: Device configuration file changed: Front Door Lock"
    assert "Raised by the `zwave_js` integration 2 hours ago. Severity: **error**." in message
    assert "Breaks in Home Assistant 2027.3.0." in message
    assert (
        "[Open Repairs in Home Assistant](/config/repairs) to fix it · "
        "[learn more](https://example.org/docs)"
    ) in message


def test_repair_issue_template_minimal() -> None:
    from ha_boss.notifications.templates import RepairIssueTemplate

    context = NotificationContext(
        notification_type=NotificationType.REPAIR_ISSUE,
        severity=NotificationSeverity.CRITICAL,
        extra={"title": "Database corrupt", "integration_url": "/config/repairs"},
    )
    title, message = RepairIssueTemplate.render(context)
    assert title == "🚨 Repair: Database corrupt"
    assert "Raised. Severity: **critical**." in message
    assert "to see details" in message
    assert "Breaks in" not in message
    assert "learn more" not in message


def test_repair_issue_template_names_the_integration_it_is_about() -> None:
    from ha_boss.notifications.templates import RepairIssueTemplate

    context = NotificationContext(
        notification_type=NotificationType.REPAIR_ISSUE,
        severity=NotificationSeverity.ERROR,
        extra={"title": "Orphan", "domain": "homeassistant", "issue_domain": "huesyncbox"},
    )
    _, message = RepairIssueTemplate.render(context)
    assert "Raised by the `homeassistant` integration about `huesyncbox`." in message


def test_used_by_line_orders_labels_and_caps_the_list() -> None:
    from ha_boss.core.types import EntityUser
    from ha_boss.notifications.templates import MAX_USED_BY, used_by_line

    assert used_by_line(()) is None
    assert used_by_line(None) is None
    wake = EntityUser("automation", "automation.wake", "Wake up")
    assert used_by_line([wake]) == "Used by: Wake up."
    users = [
        EntityUser("scene", "scene.evening", "Evening"),
        EntityUser("script", "script.goodnight", "Goodnight"),
        EntityUser("automation", "automation.b", "b porch"),
        EntityUser("automation", "automation.a", "A porch"),
        EntityUser("automation", "automation.a", "A porch"),  # same one twice
        EntityUser("automation", "automation.a_2", "A porch"),  # another, same name
    ]
    assert used_by_line(users) == (
        "Used by: A porch, A porch, b porch, Goodnight (script) and Evening (scene)."
    )
    # A kind HA Boss doesn't know sorts last and is labelled by its kind
    odd = EntityUser("blueprint", "blueprint.x", "Motion")
    assert used_by_line([odd, wake]) == "Used by: Wake up and Motion (blueprint)."
    many = [
        EntityUser("automation", f"automation.{n}", f"Auto {n}") for n in range(MAX_USED_BY + 2)
    ]
    line = used_by_line(many)
    assert line is not None and line.endswith(f"Auto {MAX_USED_BY - 1} and 2 more.")


def test_issue_detected_template_names_what_uses_the_entity() -> None:
    from ha_boss.core.types import EntityUser

    context = NotificationContext(
        notification_type=NotificationType.ISSUE_DETECTED,
        severity=NotificationSeverity.WARNING,
        entity_id="light.porch",
        issue_type="unavailable",
        extra={
            "used_by": [EntityUser("automation", "automation.porch", "Porch at dusk")],
            "note": "Likely cause: Hue needs re-authentication.",
        },
    )
    _, message = IssueDetectedTemplate.render(context)
    assert (
        "Status: **unavailable**.\n\nLikely cause: Hue needs re-authentication."
        "\n\nUsed by: Porch at dusk.\n"
    ) in message


def test_issue_group_template_names_what_uses_the_members() -> None:
    from ha_boss.core.types import EntityUser
    from ha_boss.notifications.templates import IssueGroupTemplate

    context = NotificationContext(
        notification_type=NotificationType.ISSUE_GROUP,
        severity=NotificationSeverity.WARNING,
        extra={
            "group": "device",
            "name": "Hexa",
            "members": [{"entity_id": "light.h", "name": "H", "issue_type": "unavailable"}],
            "used_by": [EntityUser("script", "script.goodnight", "Goodnight")],
        },
    )
    _, message = IssueGroupTemplate.render(context)
    assert "Used by: Goodnight (script)." in message


def test_escape_markdown() -> None:
    from ha_boss.notifications.templates import escape_markdown

    assert escape_markdown("Front Door") == "Front Door"
    assert escape_markdown(r"a*b_c`d[e]f<g>~h\i&j") == r"a\*b\_c\`d\[e\]f\<g>\~h\\i\&j"


def test_templates_escape_names_from_home_assistant() -> None:
    """Names show as written: no italics, links or code from their characters."""
    from ha_boss.core.types import EntityUser
    from ha_boss.notifications.templates import (
        IntegrationProblemTemplate,
        IssueGroupTemplate,
        RepairIssueTemplate,
        escape_markdown,
    )

    name = "Porch *dusk* [x](y) a_b"
    escaped = escape_markdown(name)
    rendered = [
        IssueDetectedTemplate.render(
            NotificationContext(
                notification_type=NotificationType.ISSUE_DETECTED,
                severity=NotificationSeverity.WARNING,
                entity_id="light.porch",
                friendly_name=name,
                extra={"used_by": [EntityUser("script", "script.x", name)]},
            )
        )[1],
        IssueGroupTemplate.render(
            NotificationContext(
                notification_type=NotificationType.ISSUE_GROUP,
                severity=NotificationSeverity.WARNING,
                extra={
                    "group": "integration",
                    "name": "Hue",
                    "members": [
                        {
                            "entity_id": "light.p",
                            "name": name,
                            "issue_type": "unavailable",
                            "device": name,
                        }
                    ],
                },
            )
        )[1],
        IntegrationProblemTemplate.render(
            NotificationContext(
                notification_type=NotificationType.INTEGRATION_PROBLEM,
                severity=NotificationSeverity.ERROR,
                integration_name=name,
                issue_type="setup_error",
                extra={"domain": "hue", "reason": name},
            )
        )[1],
        RepairIssueTemplate.render(
            NotificationContext(
                notification_type=NotificationType.REPAIR_ISSUE,
                severity=NotificationSeverity.ERROR,
                extra={"title": name, "domain": "hue"},
            )
        )[1],
    ]
    for message in rendered:
        assert escaped in message
        assert name not in message


@pytest.mark.parametrize(
    "name", ["ends\\", "a**b", "<b>~x~</b>", "\\[y](z)", "tick`", "a_b_c", "[x](y)", "A &copy; B"]
)
def test_escaped_names_read_as_written_in_a_push(name: str) -> None:
    from ha_boss.notifications.manager import NotificationManager
    from ha_boss.notifications.templates import escape_markdown

    pushed = NotificationManager._strip_markdown(f"**{escape_markdown(name)}** (`light.x`)")
    assert pushed == f"{name} (light.x)"


def test_errors_reasons_and_problems_are_escaped_on_one_line() -> None:
    from ha_boss.notifications.templates import (
        IntegrationProblemTemplate,
        SelfCheckTemplate,
    )

    text = "Cannot connect\n# to _host_ <x>"
    one_line = r"Cannot connect # to \_host\_ \<x>"
    _, connection = ConnectionErrorTemplate.render(
        NotificationContext(
            notification_type=NotificationType.CONNECTION_ERROR,
            severity=NotificationSeverity.ERROR,
            error=text,
        )
    )
    assert f"**Error:** {one_line}" in connection
    _, integration = IntegrationProblemTemplate.render(
        NotificationContext(
            notification_type=NotificationType.INTEGRATION_PROBLEM,
            severity=NotificationSeverity.ERROR,
            integration_name="Hue",
            issue_type="setup_error",
            extra={"domain": "hue", "reason": text},
        )
    )
    assert f"Reason: {one_line}" in integration
    _, self_check = SelfCheckTemplate.render(
        NotificationContext(
            notification_type=NotificationType.SELF_CHECK,
            severity=NotificationSeverity.WARNING,
            extra={"problems": [f"REST API unreachable: {text}"]},
        )
    )
    assert f"- REST API unreachable: {one_line}" in self_check


def test_action_verification_failed_escapes_name_and_states() -> None:
    _, message = ActionVerificationFailedTemplate.render(
        NotificationContext(
            notification_type=NotificationType.ACTION_VERIFICATION_FAILED,
            severity=NotificationSeverity.WARNING,
            entity_id="light.porch",
            friendly_name="Porch *main*",
            extra={"service": "light.turn_on", "expected_state": "on", "actual_state": "not_home"},
        )
    )
    assert r"**Porch \*main\*** (`light.porch`)" in message
    assert r"still **not\_home**" in message


def test_repair_issue_template_escapes_version_and_encodes_link_parentheses() -> None:
    from ha_boss.notifications.templates import RepairIssueTemplate

    _, message = RepairIssueTemplate.render(
        NotificationContext(
            notification_type=NotificationType.REPAIR_ISSUE,
            severity=NotificationSeverity.WARNING,
            extra={
                "title": "T",
                "domain": "hue",
                "breaks_in_ha_version": "2027.1_beta",
                "learn_more_url": "https://example.com/wiki/Hue_(bridge)",
            },
        )
    )
    assert r"Breaks in Home Assistant 2027.1\_beta." in message
    assert "[learn more](https://example.com/wiki/Hue_%28bridge%29)" in message
