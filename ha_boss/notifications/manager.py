"""Notification manager for routing alerts to various channels."""

import logging
import re
from enum import StrEnum

from ha_boss.core.config import Config
from ha_boss.core.ha_client import HomeAssistantClient
from ha_boss.notifications.templates import (
    NotificationContext,
    NotificationSeverity,
    TemplateRegistry,
)

logger = logging.getLogger(__name__)

# Prefix for the mobile "Acknowledge" action; the notification_id is appended so
# the action handler knows which notification to clear.
_ACK_ACTION_PREFIX = "HABOSS_ACK::"

# Markdown link `[text](url)`; reduced to its text in plain-text mobile pushes. Brackets
# escaped by templates.escape_markdown (names from Home Assistant) aren't links. (A link
# directly after escaped text ending in a backslash would be missed: templates start
# links on their own line or after " · ".)
_MARKDOWN_LINK = re.compile(r"(?<!\\)\[((?:\\.|[^\]\\])+)\]\([^)]*\)")
# A whole line that carries a markdown link (e.g. the integration link in issue alerts).
_MARKDOWN_LINK_LINE = re.compile(
    r"^[^\n]*(?<!\\)\[(?:\\.|[^\]\\\n])+\]\([^)]*\)[^\n]*$", re.MULTILINE
)
# A character escaped by templates.escape_markdown, or a ** / ` mark (one pass, so an
# escaped backslash before a mark doesn't hide the mark)
_MARKDOWN_ESCAPE_OR_MARK = re.compile(r"\\([\\`*_\[\]<~&])|\*\*|`")
_PUSH_TAP_HINT = "Tap to open the integration in Home Assistant."


class NotificationChannel(StrEnum):
    """Notification delivery channels."""

    HOME_ASSISTANT = "home_assistant"  # HA persistent notifications
    CLI = "cli"  # CLI/stdout via logging (for Docker logs)
    MOBILE = "mobile"  # Mobile push via notify.send_message


class NotificationManager:
    """Manages notification routing to multiple channels.

    Features:
    - Multiple channels: HA persistent notifications, CLI/stdout
    - Severity-based routing
    - Template-based message generation
    - Deduplication to avoid spam
    - Dry-run mode support
    """

    def __init__(
        self,
        config: Config,
        ha_client: HomeAssistantClient | None = None,
    ) -> None:
        """Initialize notification manager.

        Args:
            config: HA Boss configuration
            ha_client: Optional Home Assistant API client (required for HA notifications)
        """
        self.config = config
        self.ha_client = ha_client

        # Track sent HA notifications to avoid spam
        # notification_id -> context
        self._sent_notifications: dict[str, NotificationContext] = {}

        # Track sent mobile pushes separately (no dismiss concept; cleared on recovery)
        self._sent_mobile_notifications: dict[str, NotificationContext] = {}
        # Ids whose last push reached every configured service (see was_pushed)
        self._pushed_everywhere: set[str] = set()

        # Channel enablement
        self._channels: dict[NotificationChannel, bool] = {
            NotificationChannel.HOME_ASSISTANT: ha_client is not None,
            NotificationChannel.CLI: True,  # Always available
            NotificationChannel.MOBILE: (
                ha_client is not None and bool(config.notifications.mobile_push_services)
            ),
        }

        # State the channel map loudly: a silently-disabled channel (e.g. mobile
        # push emptied by a config rewrite) has historically gone unnoticed until
        # an alert was missed.
        mobile_state = (
            f"on ({', '.join(config.notifications.mobile_push_services)})"
            if self._channels[NotificationChannel.MOBILE]
            else "OFF"
        )
        ha_state = "on" if self._channels[NotificationChannel.HOME_ASSISTANT] else "OFF"
        logger.info(f"Notification channels: HA={ha_state}, CLI=on, MOBILE={mobile_state}")
        if (
            not self._channels[NotificationChannel.MOBILE]
            and config.notifications.on_issue_detected
        ):
            logger.warning(
                "Mobile push is DISABLED (no mobile_push_services configured) — issue "
                "alerts will only appear as HA persistent notifications. If unintended, "
                "set HABOSS_MOBILE_PUSH_SERVICE in .env and restart."
            )

    def enable_channel(self, channel: NotificationChannel) -> None:
        """Enable a notification channel.

        Args:
            channel: Channel to enable
        """
        if channel == NotificationChannel.HOME_ASSISTANT and self.ha_client is None:
            logger.warning("Cannot enable HOME_ASSISTANT channel: ha_client is None")
            return

        self._channels[channel] = True
        logger.info(f"Enabled notification channel: {channel}")

    def disable_channel(self, channel: NotificationChannel) -> None:
        """Disable a notification channel.

        Args:
            channel: Channel to disable
        """
        self._channels[channel] = False
        logger.info(f"Disabled notification channel: {channel}")

    async def notify(
        self,
        context: NotificationContext,
        channels: list[NotificationChannel] | None = None,
    ) -> set[NotificationChannel]:
        """Send notification to specified channels.

        A channel that already delivered this notification (same id) skips it, so
        calling again after a failure only retries the channels that failed.

        Args:
            context: Notification context
            channels: Optional list of channels to send to. If None, routes based on severity.

        Returns:
            The channels that failed (all requested ones if rendering failed). Mobile
            push reports failures in its own log lines and never counts as failed.
        """
        # Determine channels to use
        if channels is None:
            channels = self._get_channels_for_severity(context.severity)

        # Render message using template
        try:
            title, message = TemplateRegistry.render(context)
        except Exception as e:
            logger.error(f"Failed to render notification template: {e}", exc_info=True)
            return set(channels)

        # Send to each enabled channel
        failed: set[NotificationChannel] = set()
        for channel in channels:
            if not self._channels.get(channel, False):
                logger.debug(f"Channel {channel} is disabled, skipping")
                continue

            try:
                if channel == NotificationChannel.HOME_ASSISTANT:
                    await self._send_to_home_assistant(title, message, context)
                elif channel == NotificationChannel.CLI:
                    await self._send_to_cli(title, message, context)
                elif channel == NotificationChannel.MOBILE:
                    await self._send_to_mobile(title, message, context)
            except Exception as e:
                logger.error(f"Failed to send notification to {channel}: {e}", exc_info=True)
                failed.add(channel)
        return failed

    async def dismiss(
        self,
        notification_id: str,
        channel: NotificationChannel = NotificationChannel.HOME_ASSISTANT,
    ) -> bool:
        """Dismiss a previous notification.

        Args:
            notification_id: Notification ID to dismiss
            channel: Channel to dismiss from (only HA supported)

        Returns:
            False if Home Assistant failed the dismiss (worth retrying), else True
        """
        # Re-arm both channels for this id (a push can't be recalled, but a future
        # recurrence should alert again). Done regardless of the HA dismiss outcome:
        # if the dismiss fails, the next notify for this id re-creates the HA
        # notification (same id, so it replaces the old text) instead of skipping it.
        self._sent_mobile_notifications.pop(notification_id, None)
        self._pushed_everywhere.discard(notification_id)
        self._sent_notifications.pop(notification_id, None)

        if channel != NotificationChannel.HOME_ASSISTANT:
            logger.debug(f"Dismiss not supported for channel: {channel}")
            return True

        if self.ha_client is None:
            logger.warning("Cannot dismiss notification: ha_client is None")
            return True

        if self.config.is_dry_run:
            logger.info(f"[DRY RUN] Would dismiss notification: {notification_id}")
            return True

        try:
            await self.ha_client.call_service(
                "persistent_notification",
                "dismiss",
                {"notification_id": notification_id},
            )
            logger.debug(f"Dismissed notification: {notification_id}")
            return True

        except Exception as e:
            logger.warning(f"Failed to dismiss notification {notification_id}: {e}")
            return False

    async def _send_to_home_assistant(
        self,
        title: str,
        message: str,
        context: NotificationContext,
    ) -> None:
        """Send notification to Home Assistant persistent notifications.

        Args:
            title: Notification title
            message: Notification message
            context: Notification context
        """
        if self.ha_client is None:
            logger.warning("Cannot send HA notification: ha_client is None")
            return

        # Generate notification ID
        notification_id = self._generate_notification_id(context)

        # Check if we should send (deduplication)
        if notification_id in self._sent_notifications:
            logger.debug(f"Notification {notification_id} already sent, skipping")
            return

        if self.config.is_dry_run:
            logger.info(f"[DRY RUN] Would send HA notification: {title}")
            logger.debug(f"[DRY RUN] Message: {message}")
            return

        try:
            await self.ha_client.create_persistent_notification(
                message=message,
                title=title,
                notification_id=notification_id,
            )

            # Track sent notification
            self._sent_notifications[notification_id] = context

            logger.info(f"Sent HA notification: {notification_id}")

        except Exception as e:
            logger.error(f"Failed to send HA notification: {e}", exc_info=True)
            raise

    async def _send_to_cli(
        self,
        title: str,
        message: str,
        context: NotificationContext,
    ) -> None:
        """Send notification to CLI/stdout via logging.

        Args:
            title: Notification title
            message: Notification message
            context: Notification context
        """
        # Map severity to log level
        log_level = self._get_log_level_for_severity(context.severity)

        # Format for CLI output
        cli_message = f"{title}\n{message}"

        # Log with appropriate level
        logger.log(log_level, cli_message)

    async def _send_to_mobile(
        self,
        title: str,
        message: str,
        context: NotificationContext,
    ) -> None:
        """Send notification as an actionable mobile push.

        Calls each configured mobile-app notify service (e.g.
        ``notify.mobile_app_jason_s_iphone``) with a ``tag`` (so the push can be
        cleared later) and an "Acknowledge" action that the companion app shows
        on long-press. Deduplicates per notification_id so a persistent issue
        pushes once.

        Args:
            title: Notification title
            message: Notification message (markdown; stripped to plain text here)
            context: Notification context
        """
        if self.ha_client is None:
            logger.warning("Cannot send mobile push: ha_client is None")
            return

        services = self.config.notifications.mobile_push_services
        if not services:
            return

        notification_id = self._generate_notification_id(context)

        # Deduplicate (avoid re-pushing the same issue every health-check cycle)
        if notification_id in self._sent_mobile_notifications:
            logger.debug(f"Mobile push {notification_id} already sent, skipping")
            return

        if self.config.is_dry_run:
            logger.info(f"[DRY RUN] Would send mobile push to {services}: {title}")
            return

        integration_url = (context.extra or {}).get("integration_url")
        if integration_url:
            # The push itself opens the link, so swap the link line for a tap hint
            # instead of leaving "Open integration…" text that can't be tapped.
            tap_hint = (context.extra or {}).get("tap_hint") or _PUSH_TAP_HINT
            message = _MARKDOWN_LINK_LINE.sub(tap_hint, message)
        plain_message = self._strip_markdown(message)
        data = {
            "tag": notification_id,
            "actions": [
                {"action": f"{_ACK_ACTION_PREFIX}{notification_id}", "title": "Acknowledge"}
            ],
        }
        # Tapping the push opens the affected integration (iOS: url, Android: clickAction).
        if integration_url:
            data["url"] = integration_url
            data["clickAction"] = integration_url

        sent_any = False
        failed_any = False
        for service in services:
            try:
                await self.ha_client.call_service(
                    "notify",
                    self._notify_service_name(service),
                    {"title": title, "message": plain_message, "data": data},
                )
                sent_any = True
            except Exception as e:
                logger.error(f"Failed to send mobile push to {service}: {e}")
                failed_any = True

        if sent_any:
            self._sent_mobile_notifications[notification_id] = context
            logger.info(f"Sent mobile push: {notification_id}")
        if sent_any and not failed_any:
            self._pushed_everywhere.add(notification_id)
        else:
            self._pushed_everywhere.discard(notification_id)

    @staticmethod
    def _notify_service_name(configured: str) -> str:
        """Map a configured value to a notify service name.

        Accepts either ``notify.mobile_app_x`` or ``mobile_app_x`` and returns
        the service part (``mobile_app_x``) for a legacy ``notify.<service>`` call,
        which (unlike ``notify.send_message``) supports the ``data`` field needed
        for actionable notifications.
        """
        return configured.split(".", 1)[-1]

    @staticmethod
    def _strip_markdown(text: str) -> str:
        """Reduce markdown to plain text for mobile pushes.

        Drops ** and ` marks, reduces links to their text and removes the escapes
        templates.escape_markdown added, so names read as written.
        """
        text = _MARKDOWN_LINK.sub(r"\1", text)
        return _MARKDOWN_ESCAPE_OR_MARK.sub(lambda m: m.group(1) or "", text)

    async def _clear_mobile(self, notification_id: str) -> None:
        """Clear a previously-sent mobile push by its tag on all services."""
        if self.ha_client is None:
            return
        for service in self.config.notifications.mobile_push_services:
            try:
                await self.ha_client.call_service(
                    "notify",
                    self._notify_service_name(service),
                    {"message": "clear_notification", "data": {"tag": notification_id}},
                )
            except Exception as e:
                logger.debug(f"Failed to clear mobile push {notification_id} on {service}: {e}")

    def forget(self, notification_id: str) -> None:
        """Forget that a notification was sent, so the next notify() sends it again.

        Used to replace a notification's text in place: Home Assistant replaces a
        persistent notification created with the same ID. Re-arms mobile push too.

        Args:
            notification_id: Notification ID to forget
        """
        self._sent_notifications.pop(notification_id, None)
        self._sent_mobile_notifications.pop(notification_id, None)
        self._pushed_everywhere.discard(notification_id)

    def is_showing(self, notification_id: str) -> bool:
        """Whether a sent HA notification hasn't been dismissed or acknowledged since.

        Only dismissals through HA Boss are seen (including the mobile Acknowledge
        action), not ones made in the Home Assistant UI.

        Args:
            notification_id: Notification ID to check
        """
        if self.config.is_dry_run:
            return True  # nothing is recorded as sent in dry run
        return notification_id in self._sent_notifications

    def was_pushed(self, notification_id: str) -> bool:
        """Whether this notification's push reached every configured mobile service.

        Since its last dismiss or forget. A push that failed on some services doesn't
        count, so an alert it would cover still pushes to the phones it missed.

        Args:
            notification_id: Notification ID to check
        """
        if self.config.is_dry_run:
            return self._channels[NotificationChannel.MOBILE]  # pushes aren't recorded
        return notification_id in self._pushed_everywhere

    async def clear_mobile(self, notification_id: str) -> None:
        """Remove a mobile push from the devices (best effort, never raises).

        Args:
            notification_id: Notification ID (the push's tag)
        """
        await self._clear_mobile(notification_id)

    async def handle_notification_action(self, action: str) -> None:
        """Handle a mobile_app_notification_action action string.

        For our "Acknowledge" action, dismiss the matching HA persistent
        notification and clear the mobile push. Non-HA-Boss actions are ignored.

        Args:
            action: The ``action`` field from a mobile_app_notification_action event.
        """
        if not action.startswith(_ACK_ACTION_PREFIX):
            return
        notification_id = action[len(_ACK_ACTION_PREFIX) :]
        logger.info(f"Acknowledging notification from mobile: {notification_id}")
        # dismiss() clears the HA persistent notification and re-arms the mobile
        # dedup; _clear_mobile removes the push from the device.
        await self.dismiss(notification_id)
        await self._clear_mobile(notification_id)

    def notification_id_for(self, context: NotificationContext) -> str:
        """Return the notification ID that ``notify(context)`` would use.

        Public accessor so callers can dismiss/replace a prior notification
        without re-deriving the ID format themselves.

        Args:
            context: Notification context.

        Returns:
            The deterministic notification ID for this context.
        """
        return self._generate_notification_id(context)

    def _generate_notification_id(self, context: NotificationContext) -> str:
        """Generate unique notification ID for tracking.

        Args:
            context: Notification context

        Returns:
            Notification ID string
        """
        from datetime import UTC, datetime

        if context.notification_id:
            return context.notification_id

        # Base ID on notification type
        base_id = f"haboss_{context.notification_type.value}"

        # Add entity-specific suffix if available
        if context.entity_id:
            entity_suffix = context.entity_id.replace(".", "_")
            base_id = f"{base_id}_{entity_suffix}"
        elif context.integration_id:
            integration_suffix = context.integration_id.replace("-", "_")
            base_id = f"{base_id}_{integration_suffix}"
        elif context.integration_name:
            name_suffix = context.integration_name.replace(" ", "_").lower()
            base_id = f"{base_id}_{name_suffix}"
        else:
            # For generic notifications without specific entity/integration,
            # add timestamp to prevent collisions
            timestamp_suffix = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
            base_id = f"{base_id}_{timestamp_suffix}"

        return base_id

    def _get_channels_for_severity(
        self,
        severity: NotificationSeverity,
    ) -> list[NotificationChannel]:
        """Determine which channels to use based on severity.

        Args:
            severity: Notification severity

        Returns:
            List of channels to send to
        """
        # Default routing: CLI for all, HA for warnings and above
        channels = [NotificationChannel.CLI]

        if severity in (
            NotificationSeverity.WARNING,
            NotificationSeverity.ERROR,
            NotificationSeverity.CRITICAL,
        ):
            channels.append(NotificationChannel.HOME_ASSISTANT)
            channels.append(NotificationChannel.MOBILE)

        return channels

    def _get_log_level_for_severity(self, severity: NotificationSeverity) -> int:
        """Map notification severity to logging level.

        Args:
            severity: Notification severity

        Returns:
            Logging level integer
        """
        mapping = {
            NotificationSeverity.INFO: logging.INFO,
            NotificationSeverity.WARNING: logging.WARNING,
            NotificationSeverity.ERROR: logging.ERROR,
            NotificationSeverity.CRITICAL: logging.CRITICAL,
        }
        return mapping.get(severity, logging.INFO)

    def get_sent_notifications(self) -> dict[str, NotificationContext]:
        """Get all sent notifications.

        Returns:
            Dictionary of notification_id -> context
        """
        return self._sent_notifications.copy()

    def clear_sent_notifications(self) -> None:
        """Clear tracking of sent notifications."""
        self._sent_notifications.clear()
        logger.debug("Cleared sent notifications tracking")


async def create_notification_manager(
    config: Config,
    ha_client: HomeAssistantClient | None = None,
) -> NotificationManager:
    """Create a notification manager.

    Args:
        config: HA Boss configuration
        ha_client: Optional Home Assistant API client

    Returns:
        Initialized notification manager
    """
    manager = NotificationManager(config, ha_client)
    logger.info("Created notification manager")
    return manager
