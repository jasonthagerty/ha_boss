"""Notification escalation facade for HA Boss."""

import hashlib
import logging
import re

from ha_boss.core.config import Config
from ha_boss.core.types import (
    ERROR_KINDS,
    REPAIRS_URL,
    ConfigEntryProblem,
    HealthIssue,
    RepairIssue,
)
from ha_boss.notifications import (
    NotificationChannel,
    NotificationContext,
    NotificationManager,
    NotificationSeverity,
    NotificationType,
)
from ha_boss.notifications.alert_groups import AlertGrouper

logger = logging.getLogger(__name__)

_REPAIR_SEVERITY = {
    "warning": NotificationSeverity.WARNING,
    "error": NotificationSeverity.ERROR,
    "critical": NotificationSeverity.CRITICAL,
}
_NOT_ID_SAFE = re.compile(r"[^a-z0-9_]+")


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
        self.alert_grouper = AlertGrouper(config, notification_manager)
        # Bumped when integration monitoring becomes unavailable: an integration alert
        # sent across that doesn't count as up (see notify_config_entry_problem)
        self._integration_epoch = 0

    async def notify_issue_detected(
        self,
        health_issue: HealthIssue,
    ) -> None:
        """Queue the alert for an entity whose issue outlasted its grace period.

        Sent by the next :meth:`flush_issue_alerts`, grouped with other unhealthy
        entities of the same device or integration (see ``alert_groups``).

        Args:
            health_issue: Health issue that was detected
        """
        if not self.config.notifications.on_issue_detected:
            logger.debug("Issue-detected notifications are disabled")
            return
        self.alert_grouper.add(health_issue)

    async def flush_issue_alerts(self, *, force: bool = False) -> None:
        """Send queued entity alerts and clear recovered ones (grouped).

        Args:
            force: Don't wait for alerts to stop changing first
        """
        await self.alert_grouper.flush(force=force)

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
        epoch = self._integration_epoch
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
        if (delivered or replace) and epoch == self._integration_epoch:
            # Not if integration monitoring became unavailable during the awaits: that
            # forgot the integration alerts, and this one must not hold pushes again.
            # Entity alerts it explains say so, and don't push while it's up, if it
            # pushed itself (issue #319). After a failed replace too: the earlier alert
            # did go out and the next check retries this one; the note stays current.
            pushed = self.notification_manager.was_pushed(
                self.notification_manager.notification_id_for(context)
            )
            if not delivered:
                # The replace's dismiss re-armed the push, so a failed retry says nothing
                # about the earlier alert: keep what it did
                pushed = pushed or self.alert_grouper.integration_alert_pushed(problem.entry_id)
            self.alert_grouper.integration_problem_alerted(problem, pushed=pushed)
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
        self.alert_grouper.integration_problem_resolved(problem.entry_id)
        context = self._config_entry_context(problem)
        await self.notification_manager.dismiss(
            self.notification_manager.notification_id_for(context)
        )
        logger.debug(f"Cleared integration-problem notification for {problem.title}")

    def forget_integration_problems(self) -> None:
        """Integration monitoring became unavailable: stop holding entity-alert pushes."""
        self._integration_epoch += 1
        self.alert_grouper.forget_integration_problems()

    async def notify_repair_issue(self, issue: RepairIssue) -> bool:
        """Alert on an issue listed in Home Assistant's Repairs dashboard.

        Args:
            issue: The repair issue

        Returns:
            False if the Home Assistant persistent notification (the alert of record)
            failed and the caller should retry; True otherwise, including when alerts
            are disabled. Mobile push is best-effort.
        """
        if not self.config.notifications.on_issue_detected:
            logger.debug("Issue-detected notifications are disabled")
            return True
        failed = await self.notification_manager.notify(self._repair_context(issue))
        delivered = NotificationChannel.HOME_ASSISTANT not in failed
        if delivered:
            logger.info(
                f"Sent repair-issue notification for {issue.title} "
                f"({issue.domain}, {issue.severity})"
            )
        return delivered

    async def dismiss_repair_issue(self, issue: RepairIssue) -> None:
        """Clear the alert for a repair issue that went away (no recovery notification).

        Args:
            issue: The repair issue last alerted on
        """
        await self.notification_manager.dismiss(
            self.notification_manager.notification_id_for(self._repair_context(issue))
        )
        logger.debug(f"Cleared repair-issue notification for {issue.title}")

    @staticmethod
    def _repair_context(issue: RepairIssue) -> NotificationContext:
        # Readable, plus a hash of the exact key: the slug alone can collide
        slug = "_".join(_NOT_ID_SAFE.sub("_", part.lower()) for part in issue.key)
        digest = hashlib.sha256("\0".join(issue.key).encode()).hexdigest()[:8]
        extra: dict[str, str | bool] = {
            "title": issue.title,
            "domain": issue.domain,
            "is_fixable": issue.is_fixable,
            "integration_url": REPAIRS_URL,
            "tap_hint": "Tap to open Repairs in Home Assistant.",
        }
        if issue.issue_domain and issue.issue_domain != issue.domain:
            extra["issue_domain"] = issue.issue_domain
        if issue.breaks_in_ha_version:
            extra["breaks_in_ha_version"] = issue.breaks_in_ha_version
        if issue.learn_more_url:
            extra["learn_more_url"] = issue.learn_more_url
        return NotificationContext(
            notification_type=NotificationType.REPAIR_ISSUE,
            severity=_REPAIR_SEVERITY.get(issue.severity, NotificationSeverity.WARNING),
            integration_name=issue.domain,
            issue_type=issue.issue_id,
            detected_at=issue.created,
            extra=extra,
            notification_id=f"haboss_repair_{slug}_{digest}",
        )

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
                if problem.kind in ERROR_KINDS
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
        """Drop an entity's alert without sending a recovery alert.

        Used on recovery and when an entity stops being monitored. The next
        :meth:`flush_issue_alerts` removes it from its group's alert, or dismisses the
        alert once nothing is left in it. No recovery notification is sent, so users
        who only enabled ``on_issue_detected`` aren't sent alerts they didn't ask for.

        Args:
            entity_id: Entity that recovered or is no longer monitored.
        """
        self.alert_grouper.remove(entity_id)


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
