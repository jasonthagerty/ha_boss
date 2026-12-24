"""Notification message templates for various alert types."""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from ha_boss.core.types import ENTITY_USER_KINDS, EntityUser


class NotificationType(StrEnum):
    """Types of notifications that can be sent."""

    CONNECTION_ERROR = "connection_error"
    ISSUE_DETECTED = "issue_detected"
    ACTION_VERIFICATION_FAILED = "action_verification_failed"
    SELF_CHECK = "self_check"
    INTEGRATION_PROBLEM = "integration_problem"
    ISSUE_GROUP = "issue_group"
    REPAIR_ISSUE = "repair_issue"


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
        notification_id: Overrides the notification ID derived from the other
            fields (e.g. for alerts grouped by device or integration)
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
    notification_id: str | None = None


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


# Characters with a markdown meaning inline; a backslash makes each one literal
_MARKDOWN_SPECIAL = re.compile(r"([\\`*_\[\]<~&])")


def escape_markdown(text: Any, *, one_line: bool = False) -> str:
    """Make a name from Home Assistant show as written in a markdown message.

    Backslash-escapes the characters that mean something inline (``\\ ` * _ [ ] < ~ &``),
    so e.g. "Lights *on*" isn't shown in italics, "[x](y)" isn't a link and "&copy;" isn't ©. Mobile
    pushes are plain text; NotificationManager removes the escapes there.

    Args:
        text: The name (or any text from Home Assistant)
        one_line: Also collapse line breaks and runs of whitespace (for error
            messages and reasons, which could otherwise start new markdown blocks)

    Returns:
        The escaped text
    """
    text = " ".join(str(text).split()) if one_line else str(text)
    return _MARKDOWN_SPECIAL.sub(r"\\\1", text)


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


# Alerts name at most this many of the automations/scripts/scenes using an entity
MAX_USED_BY = 5


def used_by_line(used_by: Iterable[EntityUser] | None) -> str | None:
    """The "Used by: …" line of an entity alert, or None when nothing uses the entities.

    Args:
        used_by: What references the entities (see HealthIssue.used_by); duplicates
            are dropped

    Returns:
        E.g. "Used by: Porch lights at dusk, Goodnight (script) and 3 more."
    """
    users = sorted(
        set(used_by or ()),
        key=lambda u: (
            (
                ENTITY_USER_KINDS.index(u.kind)
                if u.kind in ENTITY_USER_KINDS
                else len(ENTITY_USER_KINDS)
            ),
            u.name.casefold(),
            u.entity_id,
        ),
    )
    if not users:
        return None
    labels = [escape_markdown(user.label) for user in users]
    shown, more = labels[:MAX_USED_BY], len(labels) - MAX_USED_BY
    if more > 0:
        text = f"{', '.join(shown)} and {more} more"
    elif len(shown) > 1:
        text = f"{', '.join(shown[:-1])} and {shown[-1]}"
    else:
        text = shown[0]
    return f"Used by: {text}."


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

        lines = [f"**{escape_markdown(name)}** (`{context.entity_id}`)"]

        if context.detected_at:
            time_ago = IssueDetectedTemplate.format_time_ago(context.detected_at)
            lines.append(f"Status: **{issue}** since {time_ago}.")
        else:
            lines.append(f"Status: **{issue}**.")

        note = (context.extra or {}).get("note")
        if note:
            lines.extend(["", note])

        used_by = used_by_line((context.extra or {}).get("used_by"))
        if used_by:
            lines.extend(["", used_by])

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
            lines.append(f"**Error:** {escape_markdown(context.error, one_line=True)}")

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
            f"**{escape_markdown(name)}** (`{context.entity_id}`)",
            f"`{service}` expected **{escape_markdown(expected_state)}** but it's still "
            f"**{escape_markdown(actual_state)}** "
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
        # Problems carry exception text and configured names: shown as written
        lines.extend(f"- {escape_markdown(problem, one_line=True)}" for problem in problems)
        lines.extend(["", "Until this is fixed, some alerts may not reach you."])

        message = "\n".join(lines)
        return title, message


# Config entry problem kind -> title phrasing
INTEGRATION_PHRASING: dict[str, str] = {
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
        phrasing = INTEGRATION_PHRASING.get(kind, f"has a problem ({kind})")
        title = f"{severity_emoji(context.severity)} {name} {phrasing}".strip()

        lines = [f"**{escape_markdown(name)}** (`{domain}` integration)"]
        status = f"Status: **{kind}**"
        if context.detected_at:
            status += f" since {IntegrationProblemTemplate.format_time_ago(context.detected_at)}"
        lines.append(status + ".")
        if extra.get("reason"):
            lines.append(f"Reason: {escape_markdown(extra['reason'], one_line=True)}")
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


class RepairIssueTemplate(NotificationTemplate):
    """Template for an issue listed in Home Assistant's Repairs dashboard.

    Expects ``context.detected_at`` (when Home Assistant raised it, optional) and in
    ``context.extra``: ``title``, ``domain``, ``integration_url`` (the Repairs
    dashboard), ``is_fixable`` and optionally ``issue_domain`` (the integration it is
    about, if not the one that raised it), ``breaks_in_ha_version`` and
    ``learn_more_url``.
    """

    @staticmethod
    def render(context: NotificationContext) -> tuple[str, str]:
        """Render a repair-issue notification.

        Args:
            context: Notification context

        Returns:
            Tuple of (title, message)
        """
        extra = context.extra or {}
        name = extra.get("title") or "Home Assistant repair issue"
        domain = extra.get("domain")
        title = f"{severity_emoji(context.severity)} Repair: {name}".strip()

        lines = [f"**{escape_markdown(name)}**"]
        raised = f"Raised by the `{domain}` integration" if domain else "Raised"
        if extra.get("issue_domain"):
            raised += f" about `{extra['issue_domain']}`"
        if context.detected_at:
            raised += f" {RepairIssueTemplate.format_time_ago(context.detected_at)}"
        lines.append(f"{raised}. Severity: **{context.severity.value}**.")
        if extra.get("breaks_in_ha_version"):
            version = escape_markdown(extra["breaks_in_ha_version"])
            lines.append(f"Breaks in Home Assistant {version}.")

        # One line: mobile push swaps a link line for its tap hint
        links = []
        repairs_url = extra.get("integration_url")
        if repairs_url:
            action = "fix it" if extra.get("is_fixable") else "see details"
            links.append(f"[Open Repairs in Home Assistant]({repairs_url}) to {action}")
        if extra.get("learn_more_url"):
            # Encoded parentheses: a ")" in the URL would end the link early
            url = extra["learn_more_url"].replace("(", "%28").replace(")", "%29")
            links.append(f"[learn more]({url})")
        if links:
            lines.extend(["", " · ".join(links)])

        lines.extend(["", "Long-press this notification to acknowledge it."])
        return title, "\n".join(lines)


class IssueGroupTemplate(NotificationTemplate):
    """Template for several unhealthy entities alerted together (one device or integration).

    Expects in ``context.extra``: ``group`` (``"device"`` or ``"integration"``), ``name``
    (device name or integration title), ``members`` (list of dicts with ``entity_id``,
    ``name``, ``issue_type`` and, for integrations, ``device``) and optionally a
    link (``integration_url``) with its label (``link_label``) and ``used_by`` (what
    references the members; see :func:`used_by_line`).
    """

    MAX_LISTED = 10

    @staticmethod
    def render(context: NotificationContext) -> tuple[str, str]:
        """Render a grouped issue notification.

        Args:
            context: Notification context

        Returns:
            Tuple of (title, message)
        """
        extra = context.extra or {}
        members: list[dict[str, Any]] = extra.get("members", [])
        name = extra.get("name") or "Home Assistant"
        issue_types = {m.get("issue_type") for m in members}
        problem = "unavailable" if issue_types <= {"unavailable"} else "unhealthy"

        if extra.get("group") == "integration":
            devices = {m.get("device") or m.get("entity_id") for m in members}
            if len(devices) > 1:
                count = f"{len(devices)} devices"
            else:
                count = f"{len(members)} {'entity' if len(members) == 1 else 'entities'}"
        else:
            count = f"{len(members)} {'entity' if len(members) == 1 else 'entities'}"
        # Titles are plain text in Home Assistant and in pushes: not escaped
        title = f"{severity_emoji(context.severity)} {name}: {count} {problem}".strip()

        lines = []
        if context.detected_at:
            since = IssueGroupTemplate.format_time_ago(context.detected_at)
            lines.extend([f"First one since {since}.", ""])
        listed = sorted(members, key=lambda m: (str(m.get("device") or ""), str(m.get("name"))))
        for member in listed[: IssueGroupTemplate.MAX_LISTED]:
            where = f"{escape_markdown(member['device'])} — " if member.get("device") else ""
            lines.append(
                f"- {where}**{escape_markdown(member.get('name'))}** (`{member.get('entity_id')}`): "
                f"{member.get('issue_type')}"
            )
        if len(listed) > IssueGroupTemplate.MAX_LISTED:
            lines.append(f"- …and {len(listed) - IssueGroupTemplate.MAX_LISTED} more")

        if extra.get("note"):
            lines.extend(["", extra["note"]])

        used_by = used_by_line(extra.get("used_by"))
        if used_by:
            lines.extend(["", used_by])

        url = extra.get("integration_url")
        if url:
            label = extra.get("link_label") or "Open in Home Assistant"
            lines.extend(["", f"[{label}]({url})"])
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
        NotificationType.REPAIR_ISSUE: RepairIssueTemplate,
        NotificationType.ISSUE_GROUP: IssueGroupTemplate,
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
