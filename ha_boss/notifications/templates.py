"""Notification message templates for various alert types."""

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any


class NotificationType(StrEnum):
    """Types of notifications that can be sent."""

    CONNECTION_ERROR = "connection_error"
    ISSUE_DETECTED = "issue_detected"
    ACTION_VERIFICATION_FAILED = "action_verification_failed"
    SELF_CHECK = "self_check"
    INTEGRATION_PROBLEM = "integration_problem"


class NotificationSeverity(StrEnum):
    """Severity levels for notifications."""

    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


@dataclass
class NotificationContext:
    """Context data for rendering notification templates.

    Attributes:
        notification_type: Type of notification
        severity: Notification severity level
        entity_id: Optional entity ID related to the notification
        integration_name: Optional integration name
        integration_id: Optional integration entry ID
        issue_type: Optional issue type (e.g., "unavailable", "stale")
        error: Optional error message or exception
        attempts: Optional number of attempts made
        detected_at: Optional datetime when issue was detected
        failure_count: Optional consecutive failure count
        reset_time: Optional reset time for circuit breaker
        stats: Optional statistics dictionary
        extra: Additional context-specific data
    """

    notification_type: NotificationType
    severity: NotificationSeverity
    entity_id: str | None = None
    friendly_name: str | None = None
    integration_name: str | None = None
    integration_id: str | None = None
    issue_type: str | None = None
    error: str | Exception | None = None
    attempts: int | None = None
    detected_at: datetime | None = None
    failure_count: int | None = None
    reset_time: datetime | None = None
    stats: dict[str, Any] | None = None
    extra: dict[str, Any] | None = None


_SEVERITY_EMOJI: dict[NotificationSeverity, str] = {
    NotificationSeverity.INFO: "ℹ️",
    NotificationSeverity.WARNING: "⚠️",
    NotificationSeverity.ERROR: "🛑",
    NotificationSeverity.CRITICAL: "🚨",
}

# Human-readable phrasing for the common issue types.
_ISSUE_PHRASING: dict[str, str] = {
    "unavailable": "is unavailable",
    "unknown": "is in an unknown state",
    "stale": "stopped updating",
}


def display_name(context: NotificationContext) -> str:
    """Return a human-friendly name for the entity in a notification.

    Prefers the entity's ``friendly_name``; otherwise derives a readable name
    from the entity_id (e.g. ``sensor.back_patio_motion`` -> "Back Patio Motion").
    """
    if context.friendly_name:
        return context.friendly_name
    if context.entity_id:
        object_id = context.entity_id.split(".", 1)[-1]
        return object_id.replace("_", " ").title()
    return "Entity"


def severity_emoji(severity: NotificationSeverity) -> str:
    """Return the emoji for a severity level."""
    return _SEVERITY_EMOJI.get(severity, "")


class NotificationTemplate:
    """Base class for notification templates."""

    @staticmethod
    def format_time_ago(dt: datetime) -> str:
        """Format datetime as time ago string.

        Args:
            dt: Datetime to format

        Returns:
            Human-readable time ago string
        """
        now = datetime.now(UTC)
        # Handle naive datetimes by adding UTC
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)

        delta = now - dt

        if delta.total_seconds() < 60:
            return "just now"
        elif delta.total_seconds() < 3600:
            minutes = int(delta.total_seconds() / 60)
            return f"{minutes} minute{'s' if minutes != 1 else ''} ago"
        elif delta.total_seconds() < 86400:
            hours = int(delta.total_seconds() / 3600)
            return f"{hours} hour{'s' if hours != 1 else ''} ago"
        else:
            days = delta.days
            return f"{days} day{'s' if days != 1 else ''} ago"

    @staticmethod
    def format_time_until(dt: datetime) -> str:
        """Format datetime as time until string.

        Args:
            dt: Datetime to format

        Returns:
            Human-readable time until string
        """
        now = datetime.now(UTC)
        # Handle naive datetimes by adding UTC
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)

        delta = dt - now

        if delta.total_seconds() < 60:
            return "less than a minute"
        elif delta.total_seconds() < 3600:
            minutes = int(delta.total_seconds() / 60)
            return f"{minutes} minute{'s' if minutes != 1 else ''}"
        elif delta.total_seconds() < 86400:
            hours = int(delta.total_seconds() / 3600)
            return f"{hours} hour{'s' if hours != 1 else ''}"
        else:
            days = int(delta.total_seconds() / 86400)
            return f"{days} day{'s' if days != 1 else ''}"

    @staticmethod
    def render(context: NotificationContext) -> tuple[str, str]:
        """Render notification title and message.

        Args:
            context: Notification context

        Returns:
            Tuple of (title, message)
        """
        raise NotImplementedError("Subclasses must implement render()")


class IssueDetectedTemplate(NotificationTemplate):
    """Template for issue-detected notifications (monitor-and-notify mode)."""

    @staticmethod
    def render(context: NotificationContext) -> tuple[str, str]:
        """Render issue-detected notification.

        Args:
            context: Notification context

        Returns:
            Tuple of (title, message)
        """
        name = display_name(context)
        issue = context.issue_type or "unavailable"
        phrasing = _ISSUE_PHRASING.get(issue, f"has an issue ({issue})")
        title = f"{severity_emoji(context.severity)} {name} {phrasing}".strip()

        lines = [f"**{name}** (`{context.entity_id}`)"]

        if context.detected_at:
            time_ago = IssueDetectedTemplate.format_time_ago(context.detected_at)
            lines.append(f"Status: **{issue}** since {time_ago}.")
        else:
            lines.append(f"Status: **{issue}**.")

        integration_url = (context.extra or {}).get("integration_url")
        if integration_url:
            lines.extend(
                [
                    "",
                    f"[Open integration in Home Assistant]({integration_url}) "
                    "(⋮ → Health shows details on HA 2026.12+)",
                ]
            )

        lines.extend(
            [
                "",
                "Long-press this notification to acknowledge it.",
            ]
        )

        message = "\n".join(lines)
        return title, message


class ConnectionErrorTemplate(NotificationTemplate):
    """Template for connection error notifications."""

    @staticmethod
    def render(context: NotificationContext) -> tuple[str, str]:
        """Render connection error notification.

        Args:
            context: Notification context

        Returns:
            Tuple of (title, message)
        """
        title = "HA Boss: Connection Error"

        lines = [
            "**Issue:** Cannot connect to Home Assistant",
        ]

        if context.error:
            lines.append(f"**Error:** {context.error}")

        lines.extend(
            [
                "",
                "**Possible Causes:**",
                "- Home Assistant is offline or restarting",
                "- Network connectivity issues",
                "- Invalid access token",
                "",
                "HA Boss will continue attempting to reconnect.",
            ]
        )

        message = "\n".join(lines)
        return title, message


class ActionVerificationFailedTemplate(NotificationTemplate):
    """Template for action-verification-failed notifications.

    Fired when a state-changing service call did not produce the expected entity
    state within the configured delay window.
    """

    @staticmethod
    def render(context: NotificationContext) -> tuple[str, str]:
        """Render action-verification-failed notification.

        Expects the following keys in ``context.extra``:

        - ``service`` (str): Full service name that was called, e.g. ``"light.turn_off"``.
        - ``expected_state`` (str): The state the entity was expected to reach.
        - ``actual_state`` (str): The state the entity actually has.
        - ``delay_seconds`` (int): How many seconds elapsed before the check ran.

        ``context.entity_id`` must be the target entity ID.

        Args:
            context: Notification context

        Returns:
            Tuple of (title, message)
        """
        name = display_name(context)
        extra = context.extra or {}
        service = extra.get("service", "unknown service")
        expected_state = extra.get("expected_state", "unknown")
        actual_state = extra.get("actual_state", "unknown")
        delay_seconds = extra.get("delay_seconds", 0)

        title = f"{severity_emoji(context.severity)} {name} didn't respond".strip()

        lines = [
            f"**{name}** (`{context.entity_id}`)",
            f"`{service}` expected **{expected_state}** but it's still **{actual_state}** "
            f"after {delay_seconds}s.",
            "",
            "Long-press this notification to acknowledge it.",
        ]

        message = "\n".join(lines)
        return title, message


class SelfCheckTemplate(NotificationTemplate):
    """Template for self-check notifications.

    Fired when the startup/periodic self-check finds problems in HA Boss's own
    alerting pipeline (e.g. mobile push unconfigured, notify service missing).
    """

    @staticmethod
    def render(context: NotificationContext) -> tuple[str, str]:
        """Render self-check notification.

        Expects ``context.extra["problems"]`` to be a list of human-readable
        problem descriptions.

        Args:
            context: Notification context

        Returns:
            Tuple of (title, message)
        """
        title = f"{severity_emoji(context.severity)} HA Boss self-check warning".strip()

        problems = (context.extra or {}).get("problems", [])
        lines = ["**HA Boss's own alerting pipeline needs attention:**", ""]
        lines.extend(f"- {problem}" for problem in problems)
        lines.extend(["", "Until this is fixed, some alerts may not reach you."])

        message = "\n".join(lines)
        return title, message


# Config entry problem kind -> title phrasing
_INTEGRATION_PHRASING: dict[str, str] = {
    "reauth": "needs re-authentication",
    "setup_error": "failed to set up",
    "setup_retry": "isn't ready (retrying setup)",
    "migration_error": "failed to migrate its configuration",
    "failed_unload": "failed to unload",
}


class IntegrationProblemTemplate(NotificationTemplate):
    """Template for a Home Assistant integration (config entry) that failed or needs reauth.

    Expects ``context.integration_name`` (entry title), ``context.issue_type`` (the
    problem kind) and in ``context.extra``: ``domain``, ``integration_url`` and
    optionally ``reason``.
    """

    @staticmethod
    def render(context: NotificationContext) -> tuple[str, str]:
        """Render an integration-problem notification.

        Args:
            context: Notification context

        Returns:
            Tuple of (title, message)
        """
        extra = context.extra or {}
        domain = extra.get("domain", "")
        name = context.integration_name or domain or "Integration"
        kind = context.issue_type or "setup_error"
        phrasing = _INTEGRATION_PHRASING.get(kind, f"has a problem ({kind})")
        title = f"{severity_emoji(context.severity)} {name} {phrasing}".strip()

        lines = [f"**{name}** (`{domain}` integration)"]
        status = f"Status: **{kind}**"
        if context.detected_at:
            status += f" since {IntegrationProblemTemplate.format_time_ago(context.detected_at)}"
        lines.append(status + ".")
        if extra.get("reason"):
            lines.append(f"Reason: {extra['reason']}")
        if kind == "reauth":
            lines.extend(["", "Its credentials stopped working; sign in again to restore it."])

        integration_url = extra.get("integration_url")
        if integration_url:
            action = "re-authenticate" if kind == "reauth" else "see details"
            lines.extend(
                ["", f"[Open integration in Home Assistant]({integration_url}) to {action}"]
            )

        lines.extend(["", "Long-press this notification to acknowledge it."])
        return title, "\n".join(lines)


class TemplateRegistry:
    """Registry for mapping notification types to templates."""

    _templates: dict[NotificationType, type[NotificationTemplate]] = {
        NotificationType.CONNECTION_ERROR: ConnectionErrorTemplate,
        NotificationType.ISSUE_DETECTED: IssueDetectedTemplate,
        NotificationType.ACTION_VERIFICATION_FAILED: ActionVerificationFailedTemplate,
        NotificationType.SELF_CHECK: SelfCheckTemplate,
        NotificationType.INTEGRATION_PROBLEM: IntegrationProblemTemplate,
    }

    @classmethod
    def render(cls, context: NotificationContext) -> tuple[str, str]:
        """Render notification using appropriate template.

        Args:
            context: Notification context

        Returns:
            Tuple of (title, message)

        Raises:
            ValueError: If notification type has no registered template
        """
        template_class = cls._templates.get(context.notification_type)
        if not template_class:
            raise ValueError(f"No template registered for {context.notification_type}")

        return template_class.render(context)
