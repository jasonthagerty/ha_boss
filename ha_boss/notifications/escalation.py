"""Notification escalation facade for HA Boss."""

import logging

from ha_boss.core.config import Config
from ha_boss.core.types import REAUTH, ConfigEntryProblem, HealthIssue
from ha_boss.notifications import (
    NotificationChannel,
    NotificationContext,
    NotificationManager,
    NotificationSeverity,
    NotificationType,
)

logger = logging.getLogger(__name__)


class NotificationEscalator:
    """Facade over a shared NotificationManager with domain-specific methods.

    Accepts the NotificationManager created by the service so that dedup state
    (``_sent_mobile_notifications``) is shared between the escalator and the
    action-handler that processes mobile Ack taps.  Creating a private manager
    inside the escalator would break re-alerting after an Ack.
    """

    def __init__(
        self,
        config: Config,
        notification_manager: NotificationManager,
    ) -> None:
        self.config = config
        self.notification_manager = notification_manager

    async def notify_issue_detected(
        self,
        health_issue: HealthIssue,
    ) -> None:
        """Send notification about a detected issue.

        Args:
            health_issue: Health issue that was detected
        """
        if not self.config.notifications.on_issue_detected:
            logger.debug("Issue-detected notifications are disabled")
            return

        context = NotificationContext(
            notification_type=NotificationType.ISSUE_DETECTED,
            severity=NotificationSeverity.WARNING,
            entity_id=health_issue.entity_id,
            friendly_name=health_issue.friendly_name,
            issue_type=health_issue.issue_type,
            detected_at=health_issue.detected_at,
            extra=(
                {"integration_url": health_issue.integration_url}
                if health_issue.integration_url
                else None
            ),
        )

        # Cloud (internet-dependent) entities flap on external availability we
        # cannot fix — keep them off mobile push; HA/CLI still fire.
        channels = None
        if health_issue.is_cloud and self.config.monitoring.cloud_handling.suppress_mobile_push:
            channels = [NotificationChannel.CLI, NotificationChannel.HOME_ASSISTANT]
            logger.debug(
                f"Cloud entity {health_issue.entity_id}: suppressing mobile push (HA/CLI only)"
            )

        await self.notification_manager.notify(context, channels=channels)
        logger.info(f"Sent issue-detected notification for {health_issue.entity_id}")

    async def notify_config_entry_problem(
        self, problem: ConfigEntryProblem, *, replace: bool = False
    ) -> bool:
        """Alert that an integration (config entry) failed or needs re-authentication.

        Args:
            problem: The config entry problem
            replace: An alert for this entry is already up (the problem changed
                kind): dismiss it first, so the new text shows and pushes. Not on a
                retry of an undelivered alert, where per-channel dedup keeps the
                channels that did deliver from sending twice.

        Returns:
            False if the Home Assistant persistent notification (the alert of record)
            failed and the caller should retry; True otherwise, including when alerts
            are disabled. Mobile push is best-effort.
        """
        if not self.config.notifications.on_issue_detected:
            logger.debug("Issue-detected notifications are disabled")
            return True

        context = self._config_entry_context(problem)
        if replace:
            await self.notification_manager.dismiss(
                self.notification_manager.notification_id_for(context)
            )

        # A cloud integration that can't set up is usually an outage we can't fix;
        # keep it off mobile push like cloud entities. Reauth is never is_cloud.
        channels = None
        if problem.is_cloud and self.config.monitoring.cloud_handling.suppress_mobile_push:
            channels = [NotificationChannel.CLI, NotificationChannel.HOME_ASSISTANT]

        failed = await self.notification_manager.notify(context, channels=channels)
        delivered = NotificationChannel.HOME_ASSISTANT not in failed
        if delivered:
            logger.info(
                f"Sent integration-problem notification for {problem.title} "
                f"({problem.domain}): {problem.kind}"
            )
        return delivered

    async def dismiss_config_entry_problem(self, problem: ConfigEntryProblem) -> None:
        """Clear the alert for a config entry that recovered (no recovery notification).

        Args:
            problem: The problem last reported for the entry
        """
        context = self._config_entry_context(problem)
        await self.notification_manager.dismiss(
            self.notification_manager.notification_id_for(context)
        )
        logger.debug(f"Cleared integration-problem notification for {problem.title}")

    @staticmethod
    def _config_entry_context(problem: ConfigEntryProblem) -> NotificationContext:
        extra: dict[str, str] = {
            "domain": problem.domain,
            "integration_url": problem.integration_url,
        }
        if problem.reason:
            extra["reason"] = problem.reason
        return NotificationContext(
            notification_type=NotificationType.INTEGRATION_PROBLEM,
            severity=(
                NotificationSeverity.ERROR
                if problem.kind in (REAUTH, "setup_error", "migration_error")
                else NotificationSeverity.WARNING
            ),
            integration_id=problem.entry_id,
            integration_name=problem.title,
            issue_type=problem.kind,
            detected_at=problem.since,
            extra=extra,
        )

    async def notify_connection_error(self, error: str | None = None) -> None:
        """Send notification about a persistent WebSocket connection failure.

        Fired when the WebSocket has been disconnected for longer than
        config.websocket.reconnect_notify_after_seconds.

        Args:
            error: Optional description of the connection error.
        """
        context = NotificationContext(
            notification_type=NotificationType.CONNECTION_ERROR,
            severity=NotificationSeverity.ERROR,
            error=error,
        )
        await self.notification_manager.notify(context)
        logger.info("Sent connection-error notification")

    async def dismiss_issue_detected(self, entity_id: str) -> None:
        """Clear a prior issue-detected notification without sending a recovery alert.

        Used by monitor-and-notify mode on recovery: dismisses the
        issue-detected notification (and re-arms its mobile push) but does NOT
        emit a recovery notification, so users who only enabled
        ``on_issue_detected`` are not sent alerts they did not configure.

        Args:
            entity_id: Entity that recovered.
        """
        issue_notification_id = f"haboss_issue_detected_{entity_id.replace('.', '_')}"
        await self.notification_manager.dismiss(issue_notification_id)
        logger.debug(f"Cleared issue-detected notification for {entity_id}")


async def create_notification_escalator(
    config: Config,
    notification_manager: NotificationManager,
) -> NotificationEscalator:
    """Create a notification escalator backed by a shared NotificationManager.

    Args:
        config: HA Boss configuration
        notification_manager: Shared NotificationManager (must be the same
            instance used by the service's action handler so dedup state is shared).

    Returns:
        Initialized notification escalator
    """
    return NotificationEscalator(config, notification_manager)
