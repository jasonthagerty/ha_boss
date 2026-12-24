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
from ha_boss.core.types import ConfigEntryProblem, HealthIssue
from ha_boss.notifications.manager import NotificationChannel, NotificationManager
from ha_boss.notifications.templates import (
    INTEGRATION_PHRASING,
    NotificationContext,
    NotificationSeverity,
    NotificationType,
    display_name,
    escape_markdown,
)

logger = logging.getLogger(__name__)

# flush() waits until alerts have stopped changing for this long
QUIET_PERIOD = timedelta(seconds=5)

# ...but sends anyway once changes have been waiting this long (steady churn)
MAX_WAIT = timedelta(seconds=30)

# A group pushes again when entities join it this long after its last push
REPUSH_AFTER = timedelta(minutes=30)

# A group held back by an integration alert pushes if its entities are still unhealthy
# this long after the integration problem resolved (they normally recover within
# seconds of the integration loading)
RELEASE_HOLD = timedelta(minutes=2)


@dataclass(frozen=True)
class _ShownGroup:
    notification_id: str
    members: frozenset[str]
    issue_types: frozenset[tuple[str, str]]  # (entity_id, issue_type): what the text says
    pushed_at: datetime | None  # last mobile push; None = never pushed (e.g. all cloud)
    held: bool = False  # a push was held back because an integration alert covers it
    note: str | None = None  # the integration-alert note the text carries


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
        # Integration (config entry) alerts that are up, and when recent ones resolved
        # entry id -> (problem, whether its alert pushed: only then does it hold pushes)
        self._integration_problems: dict[str, tuple[ConfigEntryProblem, bool]] = {}
        self._resolved_at: dict[str, datetime] = {}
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

    def integration_problem_alerted(self, problem: ConfigEntryProblem, *, pushed: bool) -> None:
        """Record that an integration's alert is up (sent or replaced).

        Entity alerts for its entities name it as the likely cause. If it pushed, a
        group whose entities all belong to integrations whose alerts pushed doesn't
        push: the integration alert already told the user.

        Args:
            problem: The config entry problem that was alerted
            pushed: Whether the integration alert's mobile push went out
        """
        self._integration_problems[problem.entry_id] = (problem, pushed)
        self._resolved_at.pop(problem.entry_id, None)

    def integration_alert_pushed(self, entry_id: str) -> bool:
        """Whether the integration alert recorded as up for this entry pushed."""
        alerted = self._integration_problems.get(entry_id)
        return alerted is not None and alerted[1]

    def integration_problem_resolved(self, entry_id: str) -> None:
        """Record that an integration's alert was cleared (the entry recovered).

        Groups it held back push if still unhealthy after :data:`RELEASE_HOLD`.

        Args:
            entry_id: The config entry
        """
        alerted = self._integration_problems.pop(entry_id, None)
        if alerted is not None and alerted[1]:
            self._resolved_at[entry_id] = datetime.now(UTC)

    def forget_integration_problems(self) -> None:
        """Forget all integration alerts (integration monitoring became unavailable).

        Groups they held back push at the next flush: HA Boss can no longer tell
        whether the integrations are still failing.
        """
        self._integration_problems.clear()
        self._resolved_at.clear()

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
        for entry_id, resolved_at in list(self._resolved_at.items()):
            if now - resolved_at >= RELEASE_HOLD:
                del self._resolved_at[entry_id]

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
        note = self._integration_note(issues)
        covered = self._covered_by_integration_alert(issues)
        may_push = self._may_push(issues)
        shown = self._shown.get(key)
        unsynced = key in self._unsynced
        # A push held back by an integration alert that no longer covers the group,
        # unless the user acknowledged the alert since
        release = (
            shown is not None
            and shown.held
            and may_push
            and not covered
            and self.notification_manager.is_showing(shown.notification_id)
        )
        if (
            shown is not None
            and shown.issue_types == issue_types
            and shown.note == note
            and not unsynced
            and not release
        ):
            return
        joined = members - shown.members if shown is not None else members
        if (
            shown is not None
            and not joined
            and not unsynced
            and not release
            and not self.notification_manager.is_showing(shown.notification_id)
        ):
            # No new entities and the user dismissed it (e.g. acknowledged on the
            # phone): don't bring it back to say fewer things are broken, and drop
            # any push held back for it.
            self._shown[key] = replace(
                shown, members=members, issue_types=issue_types, note=note, held=False
            )
            return

        # Notable: a new alert, a held-back push being released, or new entities joining
        # one that hasn't pushed (e.g. all cloud so far) or hasn't pushed for
        # REPUSH_AFTER. Other changes go to HA only.
        notable = (
            shown is None
            or release
            or (bool(joined) and (shown.pushed_at is None or now - shown.pushed_at >= REPUSH_AFTER))
        )
        wants_push = notable and may_push
        push = wants_push and not covered
        if push:
            held = False
        elif wants_push:
            held = True  # the integration alert covers it
        else:
            held = shown.held if shown is not None else False
        channels = [NotificationChannel.HOME_ASSISTANT]
        if notable:
            channels.insert(0, NotificationChannel.CLI)
        if push:
            channels.append(NotificationChannel.MOBILE)

        context = self._context(key, issues, note)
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
            self._shown[key] = _ShownGroup(
                notification_id, members, old_types, pushed_at, held, note
            )
            return
        self._unsynced.discard(key)
        self._shown[key] = _ShownGroup(notification_id, members, issue_types, pushed_at, held, note)
        if notable:
            held_note = " (push held: an integration alert covers it)" if held else ""
            logger.info(f"Alert sent for {len(members)} entit(ies) in group {key}{held_note}")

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

    def _context(
        self, key: str, issues: list[HealthIssue], note: str | None = None
    ) -> NotificationContext:
        kind, _, ident = key.partition(":")
        first = min(issues, key=lambda i: i.detected_at)
        notification_id = (
            f"haboss_issue_detected_{ident.replace('.', '_')}"
            if kind == "entity"
            else f"haboss_issue_detected_{kind}_{ident}"
        )
        used_by = list(dict.fromkeys(user for i in issues for user in i.used_by))
        if len(issues) == 1 and kind != "entry":
            # One entity: the familiar single-entity alert
            single: dict[str, Any] = {
                k: v
                for k, v in (
                    ("integration_url", first.integration_url),
                    ("note", note),
                    ("used_by", used_by),
                )
                if v
            }
            return NotificationContext(
                notification_type=NotificationType.ISSUE_DETECTED,
                severity=NotificationSeverity.WARNING,
                entity_id=first.entity_id,
                friendly_name=first.friendly_name,
                issue_type=first.issue_type,
                detected_at=first.detected_at,
                extra=single or None,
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
        if note:
            extra["note"] = note
        if used_by:
            extra["used_by"] = used_by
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

    def _covered_by_integration_alert(self, issues: list[HealthIssue]) -> bool:
        """Whether every entity belongs to an integration whose alert pushed and is up,
        or resolved within RELEASE_HOLD (expired entries are purged by flush)."""
        return all(
            i.config_entry_id is not None
            and (
                self._integration_problems.get(i.config_entry_id, (None, False))[1]
                or i.config_entry_id in self._resolved_at
            )
            for i in issues
        )

    def _integration_note(self, issues: list[HealthIssue]) -> str | None:
        """A line pointing at the integration alerts that are up for these entities."""
        problems = {
            i.config_entry_id: self._integration_problems[i.config_entry_id][0]
            for i in issues
            if i.config_entry_id in self._integration_problems
        }
        if not problems:
            return None
        causes = "; ".join(
            f"{escape_markdown(p.title)} "
            f"{INTEGRATION_PHRASING.get(p.kind, f'has a problem ({p.kind})')}"
            for p in sorted(problems.values(), key=lambda p: p.title)
        )
        return f"Likely cause: {causes} (see its integration alert)."

    def _may_push(self, issues: list[HealthIssue]) -> bool:
        """Whether this group's alert may go to mobile (not when it's all cloud)."""
        cloud = self.config.monitoring.cloud_handling
        # Cloud entities flap on outages we can't fix: no push (as ungrouped)
        return not (cloud.suppress_mobile_push and all(i.is_cloud for i in issues))
