"""Group entity alerts by device and integration (config entry).

Without grouping, a device with many entities or an integration whose hub went
offline raises one alert per entity. The grouper keeps the set of entities whose
alert is due and shows one alert per group instead:

* A device's unhealthy entities share one alert; an entity without a device is a
  group of its own (the ungrouped behaviour).
* Once ``notifications.grouping.integration_min_devices`` devices (or device-less
  entities) of one config entry are unhealthy at the same time, they roll up into one
  integration alert. It stays rolled up until all of them recover, so it doesn't
  split back into device alerts as they recover one by one.

Each group is one Home Assistant persistent notification, updated in place as
entities join or recover and dismissed once all have recovered. It pushes when it
first appears (unless all its entities are cloud entities and cloud push is
suppressed), when new entities join it after :data:`REPUSH_AFTER` without a push, and
when a local entity joins one that never pushed. Other updates go to Home Assistant only.

:meth:`AlertGrouper.add` and :meth:`AlertGrouper.remove` only record changes;
:meth:`AlertGrouper.flush`, run periodically, sends them, once nothing has changed for
:data:`QUIET_PERIOD` (or changes have waited :data:`MAX_WAIT`). The health monitor
reports every entity whose grace period expired in one pass, so that batches an outage
into one alert.
"""

import logging
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

from ha_boss.core.config import Config
from ha_boss.core.types import HealthIssue
from ha_boss.notifications.manager import NotificationChannel, NotificationManager
from ha_boss.notifications.templates import (
    NotificationContext,
    NotificationSeverity,
    NotificationType,
    display_name,
)

logger = logging.getLogger(__name__)

# flush() waits until alerts have stopped changing for this long
QUIET_PERIOD = timedelta(seconds=5)

# ...but sends anyway once changes have been waiting this long (steady churn)
MAX_WAIT = timedelta(seconds=30)

# A group pushes again when entities join it this long after its last push
REPUSH_AFTER = timedelta(minutes=30)


@dataclass(frozen=True)
class _ShownGroup:
    notification_id: str
    members: frozenset[str]
    issue_types: frozenset[tuple[str, str]]  # (entity_id, issue_type): what the text says
    pushed_at: datetime | None  # last mobile push; None = never pushed (e.g. all cloud)


class AlertGrouper:
    """Turns per-entity issue alerts into one alert per device or integration."""

    def __init__(self, config: Config, notification_manager: NotificationManager) -> None:
        """Initialize the grouper.

        Args:
            config: HA Boss configuration (reads ``notifications.grouping`` and
                ``monitoring.cloud_handling``)
            notification_manager: Sends, updates and dismisses the notifications
        """
        self.config = config
        self.notification_manager = notification_manager

        self._issues: dict[str, HealthIssue] = {}  # entity_id -> issue whose alert is due
        self._rollups: set[str] = set()  # config entry ids currently rolled up
        self._shown: dict[str, _ShownGroup] = {}  # group key -> what is showing
        self._unsynced: set[str] = set()  # group keys whose last update didn't reach HA
        self._changed_at: datetime | None = None  # last add/remove
        self._pending_since: datetime | None = None  # first add/remove since the last flush

    def add(self, issue: HealthIssue) -> None:
        """Record an entity whose alert is due (sent by the next flush).

        Args:
            issue: The entity's health issue
        """
        self._issues[issue.entity_id] = issue
        self._changed()

    def remove(self, entity_id: str) -> None:
        """Record that an entity no longer needs an alert (recovered or unmonitored).

        Args:
            entity_id: The entity
        """
        if self._issues.pop(entity_id, None) is not None:
            self._changed()

    def _changed(self) -> None:
        self._changed_at = datetime.now(UTC)
        if self._pending_since is None:
            self._pending_since = self._changed_at

    async def flush(self, now: datetime | None = None, *, force: bool = False) -> None:
        """Bring the notifications in line with the recorded alerts.

        Args:
            now: Current time (for tests); defaults to now in UTC
            force: Don't wait for the quiet period
        """
        now = now or datetime.now(UTC)
        if not force and self._changed_at is not None and self._pending_since is not None:
            quiet = now - self._changed_at >= QUIET_PERIOD
            if not quiet and now - self._pending_since < MAX_WAIT:
                return
        self._pending_since = None

        planned = self._plan()

        moved: list[str] = []
        for key in [k for k in self._shown if k not in planned]:
            gone = self._shown[key]
            if not await self.notification_manager.dismiss(gone.notification_id):
                continue  # Home Assistant failed it: retried at the next flush
            # Forgotten only once dismissed: if the dismiss fails, or shutdown cancels
            # it, the next (or final) flush still knows the alert is up
            self._shown.pop(key, None)
            self._unsynced.discard(key)
            if any(entity_id in self._issues for entity_id in gone.members):
                moved.append(gone.notification_id)

        for key, issues in planned.items():
            await self._sync_group(key, issues, now)

        # Entities moved into another alert (an integration rollup): take their old
        # pushes off the phone too, now that the alert covering them has gone out
        for notification_id in moved:
            await self.notification_manager.clear_mobile(notification_id)

    async def _sync_group(self, key: str, issues: list[HealthIssue], now: datetime) -> None:
        """Create or update one group's notification if it differs from what's shown."""
        members = frozenset(issue.entity_id for issue in issues)
        issue_types = frozenset((issue.entity_id, issue.issue_type) for issue in issues)
        shown = self._shown.get(key)
        unsynced = key in self._unsynced
        if shown is not None and shown.issue_types == issue_types and not unsynced:
            return
        joined = members - shown.members if shown is not None else members
        if (
            shown is not None
            and not joined
            and not unsynced
            and not self.notification_manager.is_showing(shown.notification_id)
        ):
            # No new entities and the user dismissed it (e.g. acknowledged on the
            # phone): don't bring it back to say fewer things are broken.
            self._shown[key] = replace(shown, members=members, issue_types=issue_types)
            return

        # Notable: a new alert, or new entities joining one that hasn't pushed (e.g. all
        # cloud so far) or hasn't pushed for REPUSH_AFTER. Other changes go to HA only.
        notable = shown is None or (
            bool(joined) and (shown.pushed_at is None or now - shown.pushed_at >= REPUSH_AFTER)
        )
        push = notable and self._may_push(issues)
        channels = [NotificationChannel.HOME_ASSISTANT]
        if notable:
            channels.insert(0, NotificationChannel.CLI)
        if push:
            channels.append(NotificationChannel.MOBILE)

        context = self._context(key, issues)
        notification_id = self.notification_manager.notification_id_for(context)
        self.notification_manager.forget(notification_id)  # replace in place
        failed = await self.notification_manager.notify(context, channels=channels)
        pushed_at = now if push else (shown.pushed_at if shown is not None else None)
        if NotificationChannel.HOME_ASSISTANT in failed:
            # The HA notification wasn't created or updated: retried at the next flush.
            # Its entities count as announced (logged / pushed above), so the retry goes
            # to HA only; the old issue types mark the text as still to be written.
            self._unsynced.add(key)
            old_types = shown.issue_types if shown is not None else frozenset()
            self._shown[key] = _ShownGroup(notification_id, members, old_types, pushed_at)
            return
        self._unsynced.discard(key)
        self._shown[key] = _ShownGroup(notification_id, members, issue_types, pushed_at)
        if notable:
            logger.info(f"Alert sent for {len(members)} entit(ies) in group {key}")

    # -------------------------------------------------------------- internals

    def _plan(self) -> dict[str, list[HealthIssue]]:
        """Group key -> issues, updating which config entries are rolled up."""
        grouping = self.config.notifications.grouping
        if grouping.enabled:
            entries = {i.config_entry_id for i in self._issues.values() if i.config_entry_id}
            self._rollups &= entries
            units: dict[str, set[str]] = defaultdict(set)
            for issue in self._issues.values():
                if issue.config_entry_id and issue.config_entry_id not in self._rollups:
                    units[issue.config_entry_id].add(
                        f"device:{issue.device_id}" if issue.device_id else issue.entity_id
                    )
            for entry_id, entry_units in units.items():
                if len(entry_units) >= grouping.integration_min_devices:
                    self._rollups.add(entry_id)

        planned: dict[str, list[HealthIssue]] = defaultdict(list)
        for issue in self._issues.values():
            planned[self._key(issue)].append(issue)
        return planned

    def _key(self, issue: HealthIssue) -> str:
        if self.config.notifications.grouping.enabled:
            if issue.config_entry_id in self._rollups:
                return f"entry:{issue.config_entry_id}"
            if issue.device_id:
                return f"device:{issue.device_id}"
        return f"entity:{issue.entity_id}"

    def _context(self, key: str, issues: list[HealthIssue]) -> NotificationContext:
        kind, _, ident = key.partition(":")
        first = min(issues, key=lambda i: i.detected_at)
        notification_id = (
            f"haboss_issue_detected_{ident.replace('.', '_')}"
            if kind == "entity"
            else f"haboss_issue_detected_{kind}_{ident}"
        )
        if len(issues) == 1 and kind != "entry":
            # One entity: the familiar single-entity alert
            return NotificationContext(
                notification_type=NotificationType.ISSUE_DETECTED,
                severity=NotificationSeverity.WARNING,
                entity_id=first.entity_id,
                friendly_name=first.friendly_name,
                issue_type=first.issue_type,
                detected_at=first.detected_at,
                extra={"integration_url": first.integration_url} if first.integration_url else None,
                notification_id=notification_id,
            )

        extra: dict[str, Any] = {
            "members": [
                {
                    "entity_id": i.entity_id,
                    "name": display_name(
                        NotificationContext(
                            notification_type=NotificationType.ISSUE_DETECTED,
                            severity=NotificationSeverity.WARNING,
                            entity_id=i.entity_id,
                            friendly_name=i.friendly_name,
                        )
                    ),
                    "issue_type": i.issue_type,
                    "device": i.device_name if kind == "entry" else None,
                }
                for i in issues
            ]
        }
        if kind == "device":
            extra.update(
                group="device",
                name=first.device_name or ident,
                integration_url=f"/config/devices/device/{quote(ident, safe='')}",
                link_label="Open device in Home Assistant",
                tap_hint="Tap to open the device in Home Assistant.",
            )
        else:
            extra.update(group="integration", name=first.integration_title or ident)
            if first.integration_url:
                extra.update(
                    integration_url=first.integration_url,
                    link_label="Open integration in Home Assistant",
                )
        return NotificationContext(
            notification_type=NotificationType.ISSUE_GROUP,
            severity=NotificationSeverity.WARNING,
            detected_at=first.detected_at,
            extra=extra,
            notification_id=notification_id,
        )

    def _may_push(self, issues: list[HealthIssue]) -> bool:
        """Whether this group's alert may go to mobile (not when it's all cloud)."""
        cloud = self.config.monitoring.cloud_handling
        # Cloud entities flap on outages we can't fix: no push (as ungrouped)
        return not (cloud.suppress_mobile_push and all(i.is_cloud for i in issues))
