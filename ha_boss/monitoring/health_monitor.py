"""Health monitoring for Home Assistant entities."""

import asyncio
import fnmatch
import itertools
import logging
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any

from ha_boss.core.config import Config
from ha_boss.core.database import Database, HealthEvent
from ha_boss.core.exceptions import DatabaseError
from ha_boss.core.types import EntityUser, HealthIssue
from ha_boss.monitoring.state_tracker import EntityState, StateTracker

logger = logging.getLogger(__name__)

# Issue types that mean "the entity has no usable state"; switching between them
# continues the same unhealthy episode rather than starting a new one.
_NOT_AVAILABLE = frozenset({"unavailable", "unknown"})


class HealthMonitor:
    """Monitors entity health and detects issues.

    Tracks entity states and detects:
    - Unavailable entities (state = "unavailable")
    - Unknown entities (state = "unknown")
    - Stale entities (opt-in via monitoring.stale_entities: no state change for the threshold)

    Respects grace periods to avoid false positives from transient issues.
    """

    def __init__(
        self,
        config: Config,
        database: Database,
        state_tracker: StateTracker,
        on_issue_detected: Callable[[HealthIssue], Coroutine[Any, Any, None]] | None = None,
        integration_classifier: Any | None = None,
        used_by: Callable[[str], tuple[EntityUser, ...]] | None = None,
    ) -> None:
        """Initialize health monitor.

        Args:
            config: HA Boss configuration
            database: Database manager
            state_tracker: State tracker for entity states
            on_issue_detected: Optional callback when issue detected
            integration_classifier: Optional classifier used to detect cloud
                (internet-dependent) entities for gentler grace/notification.
            used_by: Optional lookup of the automations/scripts/scenes that reference
                an entity (see EntityDiscoveryService.used_by), named in alerts.
        """
        self.config = config
        self.database = database
        self.state_tracker = state_tracker
        self.on_issue_detected = on_issue_detected
        self.integration_classifier = integration_classifier
        self.used_by = used_by

        # Track when issues were first detected (for grace period)
        # entity_id -> (issue_type, first_detected_time)
        self._issue_tracker: dict[str, tuple[str, datetime]] = {}

        # Track previously reported issues to avoid duplicate notifications
        self._reported_issues: set[str] = set()  # entity_id

        # Entities whose issue is being reported right now (the alert is still
        # being sent); see _handle_detected_issue.
        self._reporting: set[str] = set()  # entity_id

        # Identity of each tracked unhealthy episode: assigned when the entity starts
        # being tracked, dropped when it recovers or is forgotten. Unlike the
        # first_detected timestamp (which the settling window and an issue-type change
        # restart for grace purposes) it changes only when a new episode begins.
        self._episodes: dict[str, int] = {}  # entity_id -> episode id
        self._episode_ids = itertools.count(1)

        # Settling window: while set, issues are tracked but never reported.
        # After a reconnect the cached view of the world is stale and Home
        # Assistant is still repopulating entities, so anything "unavailable"
        # right now says more about the restart than about the device.
        self._settle_until: datetime | None = None

        # Monitoring task
        self._monitor_task: asyncio.Task[None] | None = None
        self._running = False

    async def start(self) -> None:
        """Start health monitoring loop."""
        self._running = True
        self._monitor_task = asyncio.create_task(self._monitor_loop())
        logger.info("Health monitor started")

        monitoring = self.config.monitoring
        if monitoring.stale_entities:
            logger.info(
                f"Stale detection on for {len(monitoring.stale_entities)} pattern(s) "
                f"(no state change for {monitoring.stale_threshold_seconds}s): "
                f"{', '.join(monitoring.stale_entities)}"
            )
        else:
            logger.info("Stale detection off (monitoring.stale_entities is empty)")

    async def stop(self) -> None:
        """Stop health monitoring loop."""
        self._running = False
        if self._monitor_task and not self._monitor_task.done():
            self._monitor_task.cancel()
            try:
                await self._monitor_task
            except asyncio.CancelledError:
                # Swallow the monitor task's cancellation, not one aimed at the caller
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise
        logger.info("Health monitor stopped")

    async def _monitor_loop(self) -> None:
        """Main monitoring loop - periodically checks entity health."""
        while self._running:
            try:
                await self._check_all_entities()
            except Exception as e:
                logger.error(f"Error in health monitoring loop: {e}", exc_info=True)

            # Sleep until next check (use a fraction of grace period)
            check_interval = max(30, self.config.monitoring.grace_period_seconds // 2)
            await asyncio.sleep(check_interval)

    async def _check_all_entities(self) -> None:
        """Check health of all monitored entities."""
        all_states = await self.state_tracker.get_all_states()

        for entity_id, entity_state in all_states.items():
            # Skip entities excluded from monitoring
            if not self._should_monitor_entity(entity_id):
                continue

            # A discovery refresh may have evicted it since the snapshot was taken;
            # checking it now would re-track an entity forget_entities() just cleared.
            if not await self.state_tracker.is_entity_monitored(entity_id):
                continue

            await self._check_entity_health(entity_state)

    def forget_entities(self, entity_ids: set[str]) -> set[str]:
        """Drop all issue tracking for entities that are no longer monitored.

        Clears any pending grace period and the already-reported flag, so an entity
        evicted from monitoring never alerts later, and starts with a clean slate if
        it is monitored again. No recovery is reported: the entity didn't recover,
        HA Boss just stopped watching it.

        Args:
            entity_ids: Entities evicted from the state tracker

        Returns:
            The subset that had an issue reported (an alert may still be showing)
        """
        reported = entity_ids & self._reported_issues
        for entity_id in entity_ids:
            self._issue_tracker.pop(entity_id, None)
            self._episodes.pop(entity_id, None)
        self._reported_issues -= entity_ids
        return reported

    def begin_settling_period(self, seconds: int) -> None:
        """Suppress issue reporting for a while after a (re)connect.

        Home Assistant repopulates its entities over several seconds after a
        restart, and HA Boss's cache is stale for the length of any WebSocket
        outage. Reporting during that window produces alerts about the restart
        rather than about any real fault.

        Args:
            seconds: Length of the settling window (<= 0 disables it)
        """
        if seconds <= 0:
            return

        self._settle_until = datetime.now(UTC) + timedelta(seconds=seconds)
        logger.info(f"Health reporting suppressed for {seconds}s while entity states re-settle")

    def _is_settling(self, now: datetime) -> bool:
        """Whether the post-(re)connect settling window is still open."""
        return self._settle_until is not None and now < self._settle_until

    async def check_entity_state(self, entity_state: EntityState) -> None:
        """Run the full stateful health pipeline for one entity.

        This is the entry point for event-driven checks. It is deliberately the
        *same* path the periodic loop uses, so a state update honours the grace
        period, the already-reported dedup, persistence, and recovery handling.

        Do not use :meth:`check_entity_now` for this — it bypasses all of that.

        Args:
            entity_state: Current entity state
        """
        if not self._should_monitor_entity(entity_state.entity_id):
            return

        await self._check_entity_health(entity_state)

    async def _check_entity_health(self, entity_state: EntityState) -> None:
        """Check health of a single entity.

        Args:
            entity_state: Current entity state
        """
        issue_type = self._detect_issue_type(entity_state)

        if issue_type:
            # Issue detected
            await self._handle_detected_issue(entity_state, issue_type)
        else:
            # Entity is healthy
            await self._handle_recovery(entity_state)

    def _detect_issue_type(self, entity_state: EntityState) -> str | None:
        """Detect what type of issue (if any) an entity has.

        Args:
            entity_state: Current entity state

        Returns:
            Issue type string or None if healthy
        """
        state = entity_state.state

        # Check for unavailable state
        if state == "unavailable":
            # Some entities (e.g. a TV/media player) report 'unavailable' as their
            # normal powered-off state. For those, unavailable is healthy and we
            # skip the stale check too (an off device naturally stops updating).
            if self.config.monitoring.is_unavailable_expected(entity_state.entity_id):
                return None
            return "unavailable"

        # Check for unknown state. An entity whose 'unavailable' is expected (e.g. a
        # powered-off TV) may report 'unknown' for the same reason, so the same
        # unavailable_ok suppression applies. Stateless domains (button, scene, ...)
        # stay 'unknown' until first used, so it is normal for them.
        if state == "unknown":
            monitoring = self.config.monitoring
            if monitoring.is_unavailable_expected(
                entity_state.entity_id
            ) or monitoring.is_unknown_expected(entity_state.entity_id):
                return None
            return "unknown"

        # Stale check is opt-in (monitoring.stale_entities): HA only bumps
        # last_updated on a state change, so most entities — a light left on, an
        # idle scene, a steady battery level — legitimately go hours without one.
        if not self.config.monitoring.is_stale_check_enabled(entity_state.entity_id):
            return None

        # Check for stale state (no state change for threshold period)
        time_since_update = datetime.now(UTC) - entity_state.last_updated
        stale_threshold = timedelta(seconds=self.config.monitoring.stale_threshold_seconds)

        if time_since_update > stale_threshold:
            return "stale"

        return None

    async def _handle_detected_issue(self, entity_state: EntityState, issue_type: str) -> None:
        """Handle a detected health issue.

        Args:
            entity_state: Entity with issue
            issue_type: Type of issue detected
        """
        entity_id = entity_state.entity_id
        now = datetime.now(UTC)

        episode = self._episodes.get(entity_id)
        if entity_id not in self._issue_tracker or episode is None:
            # A new unhealthy episode (or one tracked without an id yet)
            episode = self._episodes[entity_id] = next(self._episode_ids)

        # Inside the settling window, keep tracking but restart the grace clock:
        # an entity must be continuously unhealthy for a full grace period after
        # things settle before it is worth waking someone up about.
        if self._is_settling(now):
            self._issue_tracker[entity_id] = (issue_type, now)
            return

        # Check if this is a new issue or continuation
        if entity_id in self._issue_tracker:
            tracked_type, first_detected = self._issue_tracker[entity_id]

            if tracked_type != issue_type:
                if {tracked_type, issue_type} <= _NOT_AVAILABLE:
                    # Flipping between unknown and unavailable is one unhealthy
                    # episode: keep the grace clock running so flapping still alerts.
                    self._issue_tracker[entity_id] = (issue_type, first_detected)
                else:
                    # A different kind of issue (e.g. stale) starts a fresh grace period
                    self._issue_tracker[entity_id] = (issue_type, now)
                    return

            # Check if grace period has elapsed (cloud entities get a longer grace)
            time_in_issue = now - first_detected
            grace_period = timedelta(
                seconds=self.config.monitoring.get_entity_grace_period(
                    entity_id, is_cloud=self._is_cloud(entity_id)
                )
            )

            if time_in_issue < grace_period:
                # Still in grace period, don't report yet
                return

            # Grace period elapsed - report if not already reported (or being reported:
            # another check of the entity while its alert is still going out)
            if entity_id not in self._reported_issues and entity_id not in self._reporting:
                # The entity stays in _reporting until the bookkeeping below is done,
                # so a recovery handled during any of these awaits is left to it.
                self._reporting.add(entity_id)
                try:
                    await self._report_issue(entity_state, issue_type, first_detected)
                    # Invariant: an entity is in _reported_issues only while its
                    # reported episode is still tracked and the entity still monitored.
                    # _report_issue awaits (the alert is being sent), and meanwhile:
                    # - a discovery refresh may evict the entity (forget_entities drops
                    #   the episode; the service dismisses the alert after sending, see
                    #   HABossService._on_health_issue) and maybe re-add it;
                    # - the entity may recover. _handle_recovery then ends the episode
                    #   but reports no recovery, since the issue isn't marked reported
                    #   yet; a dismissal then would also precede the alert it is meant
                    #   to clear.
                    # So re-check both here, once the alert exists. The episode is read
                    # after the last await so nothing can end it unseen.
                    if not await self.state_tracker.is_entity_monitored(entity_id):
                        return
                    if (
                        entity_id in self._issue_tracker
                        and self._episodes.get(entity_id) == episode
                    ):
                        self._reported_issues.add(entity_id)
                    else:
                        # The reported episode ended while its alert was sent
                        # (recovered, possibly unhealthy again as a new episode with
                        # its own grace period, or evicted and re-added): report the
                        # recovery now so the alert is cleared.
                        current = await self.state_tracker.get_state(entity_id)
                        await self._report_recovery(current or entity_state, issue_type)
                finally:
                    self._reporting.discard(entity_id)

        else:
            # New issue detected - start tracking
            self._issue_tracker[entity_id] = (issue_type, now)

    async def _handle_recovery(self, entity_state: EntityState) -> None:
        """Handle entity recovery from issue.

        Args:
            entity_state: Entity that has recovered
        """
        entity_id = entity_state.entity_id

        # Check if entity was previously in issue state
        if entity_id in self._issue_tracker:
            tracked_type, first_detected = self._issue_tracker[entity_id]

            # Remove from tracking
            del self._issue_tracker[entity_id]
            self._episodes.pop(entity_id, None)

            # If issue was reported, report recovery
            if entity_id in self._reported_issues:
                await self._report_recovery(entity_state, tracked_type)
                # discard: forget_entities may have dropped it during the await
                self._reported_issues.discard(entity_id)
            elif entity_id in self._reporting:
                # Its alert is still being sent; the reporter clears it once sent
                logger.debug(f"Entity {entity_id} recovered while its alert was being sent")
            else:
                # Issue resolved during grace period - no action needed
                logger.debug(
                    f"Entity {entity_id} recovered from {tracked_type} during grace period"
                )

    async def _report_issue(
        self, entity_state: EntityState, issue_type: str, first_detected: datetime
    ) -> None:
        """Report a health issue after grace period.

        Args:
            entity_state: Entity with issue
            issue_type: Type of issue
            first_detected: When issue was first detected
        """
        entity_id = entity_state.entity_id

        logger.warning(
            f"Health issue detected for {entity_id}: {issue_type} "
            f"(first detected: {first_detected})"
        )

        # Create health issue object
        issue = HealthIssue(
            entity_id=entity_id,
            issue_type=issue_type,
            detected_at=first_detected,
            details={
                "state": entity_state.state,
                "last_updated": entity_state.last_updated.isoformat(),
                "grace_period_seconds": self.config.monitoring.grace_period_seconds,
            },
            is_cloud=self._is_cloud(entity_id),
            friendly_name=entity_state.attributes.get("friendly_name"),
            integration_url=self._integration_url(entity_id),
        )
        classifier = self.integration_classifier
        if classifier is not None:
            device = classifier.device_for(entity_id)
            if device is not None:
                issue.device_id, issue.device_name = device
            entry = classifier.config_entry_for(entity_id)
            if entry is not None:
                issue.config_entry_id, issue.integration_title = entry
        if self.used_by is not None:
            try:
                issue.used_by = self.used_by(entity_id)
            except Exception as e:
                # An in-memory lookup: failing means a bug, so make it visible
                logger.warning(f"Could not look up what uses {entity_id}: {e}")

        # Persist to database. Best effort: _persist_health_event logs a failure, and
        # the alert must go out regardless.
        try:
            await self._persist_health_event(issue)
        except DatabaseError:
            pass

        # Call callback if registered
        if self.on_issue_detected:
            try:
                await self.on_issue_detected(issue)
            except Exception as e:
                logger.error(f"Error in issue_detected callback: {e}", exc_info=True)

    async def _report_recovery(self, entity_state: EntityState, previous_issue_type: str) -> None:
        """Report entity recovery from health issue.

        Args:
            entity_state: Entity that recovered
            previous_issue_type: Type of issue it recovered from
        """
        entity_id = entity_state.entity_id

        logger.info(f"Entity {entity_id} recovered from {previous_issue_type}")

        # Create recovery event
        issue = HealthIssue(
            entity_id=entity_id,
            issue_type="recovered",
            detected_at=datetime.now(UTC),
            details={
                "previous_issue": previous_issue_type,
                "current_state": entity_state.state,
                "last_updated": entity_state.last_updated.isoformat(),
            },
        )

        # Persist to database. Best effort: _persist_health_event logs a failure, and
        # the alert must be cleared regardless.
        try:
            await self._persist_health_event(issue)
        except DatabaseError:
            pass

        # Tell the service, so it can clear the alert it raised for this entity.
        # Without this the recovery is only ever written to the database and the
        # notification stays up until the user dismisses it by hand.
        if self.on_issue_detected:
            try:
                await self.on_issue_detected(issue)
            except Exception as e:
                logger.error(f"Error in recovery callback: {e}", exc_info=True)

    async def _persist_health_event(self, issue: HealthIssue) -> None:
        """Persist health event to database.

        Args:
            issue: Health issue to persist
        """
        try:
            async with self.database.async_session() as session:
                event = HealthEvent(
                    entity_id=issue.entity_id,
                    event_type=issue.issue_type,
                    timestamp=issue.detected_at,
                    details=issue.details,
                )
                session.add(event)
                await session.commit()

        except Exception as e:
            logger.error(
                f"Failed to persist health event for {issue.entity_id}: {e}", exc_info=True
            )
            raise DatabaseError(f"Failed to persist health event: {e}") from e

    def _should_monitor_entity(self, entity_id: str) -> bool:
        """Check if entity should be monitored based on include/exclude patterns.

        ``exclude`` always wins. When auto-discovery scopes the state tracker,
        ``include`` has already ADDED its matches to the discovered set, so it is not
        re-applied here as an allowlist. Without discovery, a non-empty ``include``
        limits monitoring to matching entities.

        Args:
            entity_id: Entity identifier

        Returns:
            True if entity should be monitored
        """
        # Check exclude patterns first
        for pattern in self.config.monitoring.exclude:
            if fnmatch.fnmatch(entity_id, pattern):
                return False

        # Discovery-scoped tracker: include was merged into the monitored set already
        if self.state_tracker.entity_discovery is not None:
            return True

        # If include list is empty, monitor all (except excluded)
        if not self.config.monitoring.include:
            return True

        # Check include patterns
        for pattern in self.config.monitoring.include:
            if fnmatch.fnmatch(entity_id, pattern):
                return True

        return False

    def _is_cloud(self, entity_id: str) -> bool:
        """Whether an entity belongs to a cloud (internet-dependent) integration."""
        if self.integration_classifier is None:
            return False
        return bool(self.integration_classifier.is_cloud(entity_id))

    def _integration_url(self, entity_id: str) -> str | None:
        """Relative HA frontend URL of the entity's integration, if known."""
        if self.integration_classifier is None:
            return None
        url: str | None = self.integration_classifier.integration_url_for(entity_id)
        return url

    async def check_entity_now(self, entity_id: str) -> HealthIssue | None:
        """Report an entity's current health, ignoring all reporting state.

        A stateless point-in-time query for interactive use. It deliberately
        bypasses the grace period, the already-reported dedup, the settling
        window, and persistence.

        **Never drive notifications from this.** Doing so was the cause of a
        47-alert storm: it was called on every state update, so a Home Assistant
        restart alerted on every entity the instant it blinked out. Use
        :meth:`check_entity_state` for anything that can raise an alert.

        Args:
            entity_id: Entity identifier

        Returns:
            Health issue if detected, None if healthy
        """
        entity_state = await self.state_tracker.get_state(entity_id)
        if not entity_state:
            return None

        issue_type = self._detect_issue_type(entity_state)
        if not issue_type:
            return None

        return HealthIssue(
            entity_id=entity_id,
            issue_type=issue_type,
            detected_at=datetime.now(UTC),
            details={
                "state": entity_state.state,
                "last_updated": entity_state.last_updated.isoformat(),
            },
            is_cloud=self._is_cloud(entity_id),
            friendly_name=entity_state.attributes.get("friendly_name"),
            integration_url=self._integration_url(entity_id),
        )


async def create_health_monitor(
    config: Config,
    database: Database,
    state_tracker: StateTracker,
    on_issue_detected: Callable[[HealthIssue], Coroutine[Any, Any, None]] | None = None,
) -> HealthMonitor:
    """Create and start a health monitor.

    Args:
        config: HA Boss configuration
        database: Database manager
        state_tracker: State tracker for entity states
        on_issue_detected: Optional callback when issue detected

    Returns:
        Started health monitor
    """
    monitor = HealthMonitor(config, database, state_tracker, on_issue_detected=on_issue_detected)
    await monitor.start()
    return monitor
