"""Main service orchestration for HA Boss."""

import asyncio
import logging
import signal
import time
from collections.abc import Awaitable, Callable, Coroutine
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any

from ha_boss.core.config import Config
from ha_boss.core.database import Database
from ha_boss.core.exceptions import (
    DatabaseError,
)
from ha_boss.core.types import ConfigEntryProblem, HealthIssue, RepairIssue
from ha_boss.monitoring.config_entry_monitor import ConfigEntryMonitor
from ha_boss.monitoring.health_monitor import HealthMonitor
from ha_boss.monitoring.repairs_monitor import RepairsMonitor
from ha_boss.monitoring.state_tracker import EntityState, StateTracker
from ha_boss.monitoring.websocket_client import WebSocketClient
from ha_boss.notifications.escalation import NotificationEscalator
from ha_boss.notifications.manager import NotificationChannel, NotificationManager
from ha_boss.notifications.templates import (
    NotificationContext,
    NotificationSeverity,
    NotificationType,
)

if TYPE_CHECKING:
    from ha_boss.core.ha_client import HomeAssistantClient
    from ha_boss.discovery.entity_discovery import EntityDiscoveryService
    from ha_boss.discovery.integration_classifier import IntegrationClassifier
    from ha_boss.monitoring.action_verifier import ActionVerifier
    from ha_boss.monitoring.deep_selftest import DeepSelfTest

logger = logging.getLogger(__name__)

# How often the config entry monitor applies grace periods (well below any grace)
CONFIG_ENTRY_CHECK_SECONDS = 30

# How often the repairs monitor applies the grace period (it lists the issues again
# only when Home Assistant reported a change, or every repairs_monitor.FULL_REFRESH)
REPAIRS_CHECK_SECONDS = 30

# How often queued entity alerts are sent (grouped); each send also waits for them
# to stop changing for alert_groups.QUIET_PERIOD
ISSUE_ALERT_FLUSH_SECONDS = 5

# How long shutdown waits to send entity alerts still queued (well inside Docker's
# default 10 s stop grace period)
FINAL_FLUSH_TIMEOUT_SECONDS = 5

_ONE_DAY = 86400.0

# Retry backoff for an entity discovery that failed at startup: first retry after
# 30s, doubling up to 5 minutes (or the refresh interval, if shorter).
_DISCOVERY_RETRY_INITIAL_SECONDS = 30.0
_DISCOVERY_RETRY_MAX_SECONDS = 300.0

# Withhold the heartbeat once startup discovery has been failing this long, so HA's
# dead-man's-switch automation reports that HA Boss is blind. By 15 minutes the
# backoff above has made 5 attempts (at 0.5, 1.5, 3.5, 7.5 and 12.5 min), so it
# is past an HA restart or a passing hiccup: it is stuck.
_DISCOVERY_BLIND_HEARTBEAT_SECONDS = 900.0

# Notify about a failing startup discovery only once it has been failing this long.
# A host reboot starts HA Boss while HA is still STARTING (refreshes are deferred
# until RUNNING), which commonly takes 1-3 minutes; the retry that fails past 3
# minutes (the one at ~3.5 min) is beyond a normal boot.
_DISCOVERY_FAILURE_NOTIFY_SECONDS = 180.0

# Stable name so the discovery-failure notification ID is deterministic
# (haboss_self_check_entity_discovery): repeats dedupe and success dismisses it.
_DISCOVERY_FAILURE_CONTEXT_NAME = "entity_discovery"


class _StartupAbortedError(Exception):
    """stop() was called while start() was still running."""


class ServiceState:
    """Service lifecycle states."""

    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    ERROR = "error"


class HABossService:
    """Main service orchestration for HA Boss.

    Wires up the components that monitor the configured Home Assistant: WebSocket
    events feed the state tracker, the health monitor detects issues, and the
    notification escalator alerts on them.

    An instance is single-use: start() once, stop() once. Its shutdown state is not
    reset, so create a new instance to run again.
    """

    def __init__(self, config: Config) -> None:
        """Initialize HA Boss service.

        Args:
            config: HA Boss configuration
        """
        self.config = config
        self.state = ServiceState.STOPPED

        # Components (initialized in start())
        self.database: Database | None = None
        self.ha_client: HomeAssistantClient | None = None
        self.websocket_client: WebSocketClient | None = None
        self.state_tracker: StateTracker | None = None
        self.health_monitor: HealthMonitor | None = None
        self.entity_discovery: EntityDiscoveryService | None = None
        self.integration_classifier: IntegrationClassifier | None = None
        self.notification_manager: NotificationManager | None = None
        self.escalation_manager: NotificationEscalator | None = None
        self.action_verifier: ActionVerifier | None = None
        self.config_entry_monitor: ConfigEntryMonitor | None = None
        self.repairs_monitor: RepairsMonitor | None = None
        self.deep_selftest: DeepSelfTest | None = None

        # time.monotonic() of a failed startup entity discovery; HA Boss monitors
        # nothing until a retry (started with the background tasks) or any other
        # refresh succeeds.
        self._discovery_failing_since: float | None = None

        # Background tasks
        self._tasks: list[asyncio.Task[None]] = []
        self._shutdown_event = asyncio.Event()
        # _cleanup() runs once; this is set when it has finished
        self._cleanup_started = False
        self._cleanup_done = asyncio.Event()

        self.start_time: datetime | None = None

    async def _initialize_components(self) -> None:
        """Connect to Home Assistant and initialize the monitoring components.

        Raises:
            ConfigurationError: Home Assistant url or token is not set
            HomeAssistantConnectionError: Cannot connect to HA
            HomeAssistantAuthError: Authentication failed
        """
        assert self.database is not None  # set in start() before components are initialized

        # 1. Create Home Assistant client
        from ha_boss.core.ha_client import HomeAssistantClient

        self.ha_client = HomeAssistantClient(self.config)
        logger.info(f"Connecting to Home Assistant at {self.ha_client.base_url}...")

        # Test connection
        await self.ha_client.get_states()
        logger.info("✓ Home Assistant connection established")

        # 2. Initialize notification manager
        logger.info("Initializing notification manager...")
        self.notification_manager = NotificationManager(
            config=self.config,
            ha_client=self.ha_client,
        )
        logger.info("✓ Notification manager initialized")

        # 3. Startup self-check: validate our own alerting pipeline against the
        # live instance (mobile push configured? notify services exist? heartbeat
        # target present?). Non-fatal — problems are notified, not raised.
        try:
            from ha_boss.monitoring.self_check import run_self_check

            await run_self_check(
                config=self.config,
                ha_client=self.ha_client,
                notification_manager=self.notification_manager,
            )
        except Exception as e:
            logger.warning(f"Startup self-check failed to run: {e}")

        # 4. Entity discovery from automations/scenes/scripts
        if self.config.monitoring.auto_discovery.enabled:
            from ha_boss.discovery.entity_discovery import EntityDiscoveryService

            logger.info("Initializing entity discovery...")
            entity_discovery = EntityDiscoveryService(
                ha_client=self.ha_client,
                database=self.database,
                config=self.config,
                on_refreshed=self._on_discovery_refreshed,
            )
            self.entity_discovery = entity_discovery
            try:
                stats = await entity_discovery.discover_and_refresh(
                    trigger_type="startup", trigger_source="service_init"
                )
                logger.info(
                    "✓ Entity discovery completed: "
                    f"{stats['automations_found']} automations, "
                    f"{stats['scenes_found']} scenes, {stats['scripts_found']} scripts, "
                    f"{stats['entities_discovered']} entities"
                )
                # A previous run may have left one up; dismissing a missing id is a no-op
                await self._dismiss_discovery_failure()
            except Exception as e:
                # Keep the (empty) discovery scope rather than running unfiltered:
                # monitoring every HA entity would flood alerts. A background retry
                # fills the tracker once discovery succeeds.
                logger.warning(
                    f"Entity discovery failed at startup: {e}. "
                    "Monitoring NO entities until it succeeds; retrying in "
                    f"{self._discovery_retry_delays()[0]:.0f}s"
                )
                # No notification yet: on a host reboot HA is often still starting. The
                # retry loop raises it once discovery has failed for a few minutes.
                self._discovery_failing_since = time.monotonic()
        else:
            logger.info("Entity auto-discovery disabled in configuration")

        # 5. Initialize state tracker with REST snapshot
        logger.info("Initializing state tracker...")
        self.state_tracker = StateTracker(
            # Wire in discovery so the tracker only caches (and the health monitor
            # only checks) entities that auto-discovery found in automations/scenes/
            # scripts. Without this the REST snapshot below loads ALL entities
            # unfiltered, the monitored set is effectively "everything", and
            # unreferenced cloud entities (PSN, Plex, Life360) get flagged when they
            # flap.
            entity_discovery=self.entity_discovery,
            on_state_updated=self._on_state_updated,
        )

        # Fetch initial state from REST API
        states = await self.ha_client.get_states()
        for state_data in states:
            # Wrap REST API format in WebSocket event format
            event_data = {
                "entity_id": state_data.get("entity_id"),
                "new_state": state_data,
            }
            await self.state_tracker.update_state(event_data)

        tracked = len(await self.state_tracker.get_all_states())
        logger.info(
            f"✓ State tracker initialized: tracking {tracked} of {len(states)} entities "
            "(scoped by discovery)"
        )

        # 6. Classify integrations by iot_class (cloud vs local) so the health
        # monitor can treat internet-dependent integrations (PSN, Plex, Life360)
        # gently, and link notifications to the entity's integration page. Always
        # built (the link doesn't depend on cloud handling; is_cloud() checks the
        # flag itself). Best-effort: if the first refresh fails the classifier is kept
        # with empty maps (no entity is cloud, no link) and the periodic refresh retries.
        from ha_boss.discovery.integration_classifier import IntegrationClassifier

        classifier = IntegrationClassifier(ha_client=self.ha_client, config=self.config)
        self.integration_classifier = classifier
        try:
            await classifier.refresh()
            logger.info("✓ Integration classifier initialized")
        except Exception as e:
            logger.warning(
                "Integration classification failed; continuing without "
                f"cloud handling or integration links until the next refresh: {e}"
            )

        # 7. Initialize health monitor
        logger.info("Initializing health monitor...")
        self.health_monitor = HealthMonitor(
            config=self.config,
            state_tracker=self.state_tracker,
            database=self.database,
            on_issue_detected=self._on_health_issue,
            integration_classifier=self.integration_classifier,
            used_by=self.entity_discovery.used_by if self.entity_discovery else None,
        )
        await self.health_monitor.start()
        logger.info("✓ Health monitor started")

        # 8. Initialize escalation manager (shares the notification manager so
        #    mobile Ack dedup state is consistent between escalation and the
        #    action handler that processes companion app acknowledgements)
        logger.info("Initializing escalation manager...")
        self.escalation_manager = NotificationEscalator(
            config=self.config,
            notification_manager=self.notification_manager,
        )
        logger.info("✓ Escalation manager initialized")

        # 9. Initialize action verifier (if enabled)
        if self.config.monitoring.action_verification.enabled:
            try:
                from ha_boss.monitoring.action_verifier import ActionVerifier

                logger.info("Initializing action verifier...")
                self.action_verifier = ActionVerifier(
                    ha_client=self.ha_client,
                    notification_manager=self.notification_manager,
                    config=self.config,
                )
                logger.info("✓ Action verifier initialized")
            except Exception as e:
                logger.warning(
                    f"Failed to initialize action verifier: {e}. Action verification disabled."
                )

        # 10. Config entry monitor (fed by the WebSocket subscriptions below)
        if self.config.monitoring.config_entries.enabled:
            classifier = self.integration_classifier
            self.config_entry_monitor = ConfigEntryMonitor(
                config=self.config,
                on_problem=self._on_config_entry_problem,
                on_resolved=self._on_config_entry_resolved,
                is_cloud_domain=classifier.is_cloud_domain if classifier else None,
            )
        # Repairs monitor (lists issues itself; WebSocket events only prompt it)
        if self.config.monitoring.repairs.enabled:
            self.repairs_monitor = RepairsMonitor(
                config=self.config,
                ha_client=self.ha_client,
                on_issue=self._on_repair_issue,
                on_resolved=self._on_repair_resolved,
            )

        # 11. Connect WebSocket
        logger.info("Connecting to Home Assistant WebSocket...")
        # Deep self-test (if enabled) is created before the WebSocket client so the
        # on_connected callback (fired during start()) finds it; the client
        # reference is attached below, before start().
        if self.config.self_test.enabled:
            from ha_boss.monitoring.deep_selftest import DeepSelfTest

            self.deep_selftest = DeepSelfTest(
                config=self.config,
                ha_client=self.ha_client,
                database=self.database,
                notification_manager=self.notification_manager,
                websocket_client=None,
            )
        self.websocket_client = WebSocketClient(
            config=self.config,
            entity_discovery=self.entity_discovery,
            on_state_changed=self._on_websocket_state_changed,
            on_service_call=(
                self.action_verifier.handle_service_call if self.action_verifier else None
            ),
            # Only handle notification actions when mobile push is configured (the
            # acknowledge action arrives via the companion app).
            on_notification_action=(
                self._on_notification_action
                if self.config.notifications.mobile_push_services
                else None
            ),
            on_connect_lost=self._on_connect_lost,
            # Always wired: every (re)connect opens the health monitor's settling
            # window; the handler runs the deep self-test part only when it exists.
            on_connected=self._on_websocket_connected,
            on_config_entries=(
                self.config_entry_monitor.handle_entries_event
                if self.config_entry_monitor
                else None
            ),
            on_config_flows=(
                self.config_entry_monitor.handle_flows_event if self.config_entry_monitor else None
            ),
            on_config_entries_unavailable=(
                self._on_config_entries_unavailable if self.config_entry_monitor else None
            ),
            on_repairs_updated=(
                self.repairs_monitor.request_refresh if self.repairs_monitor else None
            ),
        )
        if self.deep_selftest is not None:
            self.deep_selftest.websocket_client = self.websocket_client
            logger.info("✓ Deep self-test initialized")
        await self.websocket_client.start()

        logger.info("✓ WebSocket connected and subscribed")

    async def start(self) -> None:
        """Start the HA Boss service and all components.

        Initialization order:
        1. Database initialization
        2. Components (see ``_initialize_components``): client connection + test,
           notification manager, startup self-check, entity discovery, state
           tracker, integration classifier, health monitor, escalation manager,
           action verifier, WebSocket connection
        3. Background tasks (including periodic discovery)
        4. Startup deep self-test (if enabled)

        Raises:
            ConfigurationError: Home Assistant url or token is not set
            DatabaseError: Database initialization failed
            HomeAssistantConnectionError: Cannot connect to HA
            HomeAssistantAuthError: Authentication failed
        """
        if self.state != ServiceState.STOPPED:
            logger.warning(f"Service already started or starting (state: {self.state})")
            return

        logger.info("Starting HA Boss service...")
        self.state = ServiceState.STARTING
        self.start_time = datetime.now(UTC)

        try:
            # 1. Initialize database
            logger.info("Initializing database...")
            self.database = Database(self.config.database.path)
            await self.database.init_db()

            # Validate database schema version
            is_valid, message = await self.database.validate_version()
            if not is_valid:
                logger.error(f"Database schema version error: {message}")
                raise DatabaseError(message)
            logger.info(f"✓ Database initialized ({message})")
            if self._shutdown_event.is_set():
                raise _StartupAbortedError

            # 2. Connect to Home Assistant and initialize components
            await self._initialize_components()
            # No await from here to RUNNING, so a stop() can't slip in after this check
            if self._shutdown_event.is_set():
                raise _StartupAbortedError

            # 3. Start background tasks
            logger.info("Starting background tasks...")
            self._start_background_tasks()

            # 4. Startup deep self-test (if enabled) — after everything is wired,
            # so the discovery/notification checks see the real component state.
            if self.deep_selftest is not None:
                self._spawn(self._run_deep_selftest("startup"), "deep_selftest_startup")

            self.state = ServiceState.RUNNING
            logger.info("✅ HA Boss service started successfully")
            logger.info(f"Mode: {self.config.mode}")

        except _StartupAbortedError:
            logger.info("Shutdown requested during startup; stopping")
            self.state = ServiceState.STOPPING
            await self._cleanup()
            self.state = ServiceState.STOPPED

        except asyncio.CancelledError:
            # Not an Exception: without this a stop() waiting on _cleanup_done hangs.
            # A second cancellation interrupts only this await; the shielded cleanup
            # still runs to the end and sets _cleanup_done.
            self.state = ServiceState.ERROR
            await asyncio.shield(self._cleanup())
            raise

        except Exception as e:
            self.state = ServiceState.ERROR
            logger.error(f"Failed to start service: {e}", exc_info=True)
            # Cleanup on failure
            await self._cleanup()
            raise

    def _spawn(self, coro: Coroutine[Any, Any, None], name: str) -> None:
        """Start a named background task and track it for shutdown.

        Args:
            coro: Coroutine to run
            name: Task name (shown in asyncio debug output)
        """
        self._tasks.append(asyncio.create_task(coro, name=name))

    async def _run_periodic(
        self,
        name: str,
        interval: float,
        run_once: Callable[[], Awaitable[bool | None]],
        *,
        run_first: bool = False,
    ) -> None:
        """Run ``run_once`` every ``interval`` seconds until shutdown.

        Sleeps before each run, so the first run happens one full interval after
        startup (startup already does the initial pass), unless ``run_first`` is
        set. Shutdown is checked after every sleep. An exception is logged and the
        loop carries on after the next sleep, so a persistent failure never turns
        into a tight retry loop. ``run_once`` returns False to stop the loop
        (e.g. when the component it drives is gone).

        Args:
            name: Loop name for error logs (logged as "<name> failed: <error>")
            interval: Seconds between runs
            run_once: One iteration of work
            run_first: Run once immediately, before the first sleep
        """
        skip_sleep = run_first
        while not self._shutdown_event.is_set():
            if not skip_sleep:
                try:
                    await asyncio.sleep(interval)
                except asyncio.CancelledError:
                    return
                if self._shutdown_event.is_set():
                    return
            skip_sleep = False

            try:
                if await run_once() is False:
                    return
            except asyncio.CancelledError:
                return
            except Exception as e:
                logger.error(f"{name} failed: {e}", exc_info=True)

    def _start_background_tasks(self) -> None:
        """Start all background tasks."""
        # Note: WebSocket is already started in _initialize_components() via start(),
        # which creates its own listening loop. HealthMonitor likewise runs its own loop.
        refresh_interval = self.config.monitoring.auto_discovery.refresh_interval_seconds

        self._spawn(self._periodic_snapshot_validation(), "periodic_snapshot_validation")

        if self.entity_discovery and self._discovery_failing_since is not None:
            self._spawn(self._retry_initial_discovery(), "initial_discovery_retry")

        if self.entity_discovery and refresh_interval > 0:
            self._spawn(
                self.entity_discovery.start_periodic_refresh(refresh_interval),
                "periodic_discovery_refresh",
            )

        # Same cadence as entity discovery
        if self.integration_classifier is not None and refresh_interval > 0:
            self._spawn(
                self._periodic_classifier_refresh(refresh_interval),
                "periodic_classifier_refresh",
            )

        if self.config.websocket.event_staleness_seconds > 0:
            self._spawn(self._periodic_websocket_watchdog(), "periodic_websocket_watchdog")

        if self.config_entry_monitor is not None:
            self._spawn(self._periodic_config_entry_check(), "periodic_config_entry_check")

        if self.repairs_monitor is not None:
            self._spawn(self._periodic_repairs_check(), "periodic_repairs_check")

        self._spawn(self._periodic_issue_alert_flush(), "periodic_issue_alert_flush")

        if self.config.heartbeat.enabled:
            self._spawn(self._periodic_heartbeat(), "periodic_heartbeat")

        # REST-based HA version poll (self-test trigger independent of the WebSocket)
        if (
            self.deep_selftest is not None
            and self.config.self_test.version_poll_interval_seconds > 0
        ):
            self._spawn(self._periodic_version_poll(), "periodic_version_poll")

        self._spawn(self._periodic_self_check(), "periodic_self_check")

        if self.config.database.retention_days > 0:
            self._spawn(self._periodic_db_cleanup(), "periodic_db_cleanup")

        logger.info(f"Started {len(self._tasks)} background tasks")

    async def _periodic_config_entry_check(self) -> None:
        """Alert on config entry problems past their grace period, periodically.

        Skipped while the WebSocket is down: the entry states are frozen then, and
        Home Assistant is likely restarting. The reconnect resyncs them and opens a
        settling window.
        """

        async def run_once() -> bool:
            monitor = self.config_entry_monitor
            if monitor is None:
                return False
            websocket_client = self.websocket_client
            if websocket_client is not None and websocket_client.is_connected():
                await monitor.check()
            return True

        await self._run_periodic("config entry check", CONFIG_ENTRY_CHECK_SECONDS, run_once)

    async def _periodic_repairs_check(self) -> None:
        """Alert on repair issues past their grace period, periodically.

        Skipped while the WebSocket is down, like the config entry check: Home
        Assistant is likely restarting, and the reconnect opens a settling window.
        """

        async def run_once() -> bool:
            monitor = self.repairs_monitor
            if monitor is None:
                return False
            websocket_client = self.websocket_client
            if websocket_client is not None and websocket_client.is_connected():
                await monitor.check()
            return True

        await self._run_periodic("repairs check", REPAIRS_CHECK_SECONDS, run_once)

    async def _on_repair_issue(self, issue: RepairIssue) -> bool:
        """Alert on a repair issue that stayed listed.

        Returns:
            Whether the alert was delivered (False makes the monitor retry it).
        """
        escalation_manager = self.escalation_manager
        if escalation_manager is None:
            return True
        return await escalation_manager.notify_repair_issue(issue)

    async def _on_repair_resolved(self, issue: RepairIssue) -> None:
        """Clear the alert for a repair issue that went away."""
        escalation_manager = self.escalation_manager
        if escalation_manager and self.config.notifications.on_issue_detected:
            await escalation_manager.dismiss_repair_issue(issue)

    async def _periodic_issue_alert_flush(self) -> None:
        """Send queued entity alerts, grouped by device and integration."""

        async def run_once() -> bool:
            escalation_manager = self.escalation_manager
            if escalation_manager is None:
                return False
            await escalation_manager.flush_issue_alerts()
            return True

        await self._run_periodic("issue alert flush", ISSUE_ALERT_FLUSH_SECONDS, run_once)

    async def _on_config_entry_problem(
        self, problem: ConfigEntryProblem, previous: ConfigEntryProblem | None
    ) -> bool:
        """Alert on a config entry that failed or needs re-authentication.

        Returns:
            Whether the alert was delivered (False makes the monitor retry it).
        """
        escalation_manager = self.escalation_manager
        if escalation_manager is None:
            return True
        return await escalation_manager.notify_config_entry_problem(
            problem, replace=previous is not None
        )

    def _on_config_entries_unavailable(self) -> None:
        """Integration monitoring stopped (subscriptions refused): forget its state."""
        if self.config_entry_monitor is not None:
            self.config_entry_monitor.reset()
        if self.escalation_manager is not None:
            # Entity alerts held back by integration alerts push again
            self.escalation_manager.forget_integration_problems()

    async def _on_config_entry_resolved(self, problem: ConfigEntryProblem) -> None:
        """Clear the alert for a config entry that recovered."""
        escalation_manager = self.escalation_manager
        if escalation_manager and self.config.notifications.on_issue_detected:
            await escalation_manager.dismiss_config_entry_problem(problem)

    async def _periodic_snapshot_validation(self) -> None:
        """Periodically validate state tracker cache against REST API snapshot.

        Runs immediately, then every ``monitoring.snapshot_interval_seconds``.
        """

        async def run_once() -> None:
            ha_client = self.ha_client
            state_tracker = self.state_tracker
            if not (ha_client and state_tracker):
                return

            logger.debug("Fetching REST API snapshot for validation...")
            states = await ha_client.get_states()
            for state_data in states:
                entity_id = state_data.get("entity_id")
                if entity_id:
                    # update_state() takes the WebSocket event shape; a bare REST state
                    # has no "new_state" and must be wrapped (as at startup).
                    await state_tracker.update_state(
                        {"entity_id": entity_id, "new_state": state_data}
                    )
            logger.debug(f"Validated {len(states)} entities via REST snapshot")

        await self._run_periodic(
            "periodic snapshot validation",
            self.config.monitoring.snapshot_interval_seconds,
            run_once,
            run_first=True,
        )

    def _discovery_retry_delays(self) -> tuple[float, float]:
        """First delay and cap for retrying a failed startup entity discovery.

        Returns:
            (initial delay, maximum delay) in seconds. The cap is
            ``_DISCOVERY_RETRY_MAX_SECONDS``, or the refresh interval when that is
            shorter (and non-zero); retries happen even with periodic refresh off.
        """
        refresh_interval = self.config.monitoring.auto_discovery.refresh_interval_seconds
        cap = _DISCOVERY_RETRY_MAX_SECONDS
        if refresh_interval > 0:
            cap = min(cap, float(refresh_interval))
        return min(_DISCOVERY_RETRY_INITIAL_SECONDS, cap), cap

    async def _retry_initial_discovery(self) -> None:
        """Retry a failed startup entity discovery with backoff until it succeeds.

        Until then HA Boss monitors nothing. On success the discovery
        service's on_refreshed callback reconciles the state tracker, which adds
        the monitored entities and health-checks them.
        """
        delay, cap = self._discovery_retry_delays()
        while not self._shutdown_event.is_set():
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                return
            if self._shutdown_event.is_set():
                return

            entity_discovery = self.entity_discovery
            if entity_discovery is None or self._discovery_failing_since is None:
                # Gone, or a periodic/reload-triggered refresh already succeeded
                return

            try:
                # On success, _on_discovery_refreshed logs and clears the failure state
                await entity_discovery.discover_and_refresh(
                    trigger_type="startup", trigger_source="startup_retry"
                )
            except asyncio.CancelledError:
                return
            except Exception as e:
                delay = min(delay * 2, cap)
                logger.warning(
                    f"Entity discovery retry failed: {e}. Still monitoring "
                    f"NO entities; retrying in {delay:.0f}s"
                )
                failing_since = self._discovery_failing_since
                if (
                    failing_since is not None
                    and time.monotonic() - failing_since >= _DISCOVERY_FAILURE_NOTIFY_SECONDS
                ):
                    # Deduped by the notification manager, so raised once
                    await self._notify_discovery_failure(e)
                    if self._discovery_failing_since is None:
                        # A concurrent refresh succeeded (and dismissed) while sending
                        await self._dismiss_discovery_failure()
                continue

            return

    @staticmethod
    def _discovery_failure_context(error: Exception | None = None) -> NotificationContext:
        """Notification context for a failed startup entity discovery."""
        problem = (
            f"Entity discovery failed at startup ({error}). HA Boss is monitoring NO "
            "entities until it succeeds; it retries automatically."
        )
        return NotificationContext(
            notification_type=NotificationType.SELF_CHECK,
            severity=NotificationSeverity.WARNING,
            integration_name=_DISCOVERY_FAILURE_CONTEXT_NAME,
            extra={"problems": [problem]},
        )

    async def _notify_discovery_failure(self, error: Exception) -> None:
        """Raise the persistent "discovery failed, monitoring nothing" notification."""
        manager = self.notification_manager
        if manager is None:
            return
        try:
            # HA only: the retry loop already logs every failure
            await manager.notify(
                self._discovery_failure_context(error),
                channels=[NotificationChannel.HOME_ASSISTANT],
            )
        except Exception as e:
            logger.error(f"Failed to send discovery-failure notification: {e}")

    async def _dismiss_discovery_failure(self) -> None:
        """Clear the discovery-failure notification once discovery has succeeded."""
        manager = self.notification_manager
        if manager is None:
            return
        try:
            await manager.dismiss(manager.notification_id_for(self._discovery_failure_context()))
        except Exception as e:
            logger.debug(f"Failed to clear discovery-failure notification: {e}")

    async def _on_discovery_refreshed(self, states: list[dict[str, Any]]) -> None:
        """Apply a successful discovery refresh to the state tracker and health monitor.

        Newly monitored entities are added to the state tracker (and health-checked);
        entities no longer monitored are evicted and their issue tracking dropped.
        An evicted entity that had alerted gets its issue-detected notification
        dismissed, without a recovery alert: once it is out of scope HA Boss can't
        clear that alert when the entity recovers, so it would otherwise linger.

        Args:
            states: HA state snapshot the refresh built its monitored set from
        """
        # Any successful refresh (retry, periodic or reload-triggered) ends the
        # startup-failure retry loop and clears its notification.
        if self._discovery_failing_since is not None:
            self._discovery_failing_since = None
            logger.info("✓ Entity discovery succeeded after failing at startup; monitoring resumed")
            await self._dismiss_discovery_failure()

        state_tracker = self.state_tracker
        if state_tracker is None:
            # The startup discovery runs before the tracker exists; the tracker is
            # then built from a fresh snapshot, filtered by the new monitored set.
            return

        # Known gap (no behaviour change intended): a reload-triggered refresh runs
        # beside the WebSocket listen loop, so a state_changed event for a newly
        # monitored entity that arrives between the refresh's get_states() and this
        # reconcile is dropped (not monitored yet), and the older snapshot state below
        # is cached instead. The window is milliseconds; the next state change or the
        # periodic REST snapshot validation corrects it.
        evicted = await state_tracker.refresh_monitored_set(states)
        health_monitor = self.health_monitor
        if not (evicted and health_monitor):
            return

        reported = health_monitor.forget_entities(evicted)
        escalation_manager = self.escalation_manager
        if not (escalation_manager and self.config.notifications.on_issue_detected):
            return
        for entity_id in reported:
            try:
                await escalation_manager.dismiss_issue_detected(entity_id)
            except Exception as e:
                logger.debug(
                    "Failed to clear issue-detected notification for "
                    f"no-longer-monitored {entity_id}: {e}"
                )

    async def _periodic_classifier_refresh(self, interval: float) -> None:
        """Periodically re-classify entities so newly-added cloud integrations are detected.

        Args:
            interval: Seconds between refreshes
        """

        async def run_once() -> bool | None:
            classifier = self.integration_classifier
            if classifier is None:
                return False
            await classifier.refresh()
            logger.debug("Integration classifier refreshed")
            return None

        await self._run_periodic("integration classifier refresh", interval, run_once)

    async def _periodic_db_cleanup(self) -> None:
        """Purge health-event records older than database.retention_days once per day."""

        async def run_once() -> bool | None:
            if self.database is None:
                return False
            retention_days = self.config.database.retention_days
            result = await self.database.cleanup_old_records(retention_days)
            deleted = sum(result.values())
            if deleted:
                logger.info(
                    f"DB cleanup: removed {deleted} records older than "
                    f"{retention_days}d ({result})"
                )
            else:
                logger.debug("DB cleanup: no records to prune")
            return None

        await self._run_periodic("DB cleanup", _ONE_DAY, run_once)

    def _websocket_stream_is_live(self) -> bool:
        """Whether the WebSocket is connected *and* delivering messages.

        ``is_connected()`` alone is not enough: a half-open socket reports open
        while nothing arrives. Anything past the staleness threshold counts as
        dead — the watchdog is concurrently forcing a reconnect.

        Returns:
            True when the event stream can be trusted.
        """
        ws_client = self.websocket_client
        if ws_client is None:
            return False
        if not ws_client.is_connected():
            return False

        threshold = self.config.websocket.event_staleness_seconds
        if threshold <= 0:
            return True

        silent_for = ws_client.seconds_since_last_message()
        return silent_for is None or silent_for < threshold

    async def _periodic_websocket_watchdog(self) -> None:
        """Force a reconnect when the WebSocket stops delivering messages.

        Exception handling in the listen loop cannot catch every way a stream
        dies (a half-open TCP connection delivers nothing and raises nothing),
        so liveness is asserted positively: if nothing has arrived for
        ``event_staleness_seconds``, probe with a ping and require a reply.
        """
        threshold = self.config.websocket.event_staleness_seconds
        probe_timeout = self.config.websocket.staleness_probe_timeout_seconds
        # Check often enough to detect staleness promptly without busy-looping.
        check_interval = max(30, threshold // 5)

        async def run_once() -> None:
            ws_client = self.websocket_client
            if ws_client is None:
                return

            silent_for = ws_client.seconds_since_last_message()
            if silent_for is None or silent_for < threshold:
                return

            # Nothing for a while. A genuinely quiet instance answers a ping;
            # a dead stream does not.
            logger.info(f"No WebSocket message for {silent_for:.0f}s; probing the event stream")
            if await ws_client.send_ping():
                await asyncio.sleep(probe_timeout)
                silent_for = ws_client.seconds_since_last_message()
                if silent_for is not None and silent_for < threshold:
                    return

            logger.warning(
                "WebSocket event stream is stale "
                f"(no message for {threshold}s, liveness probe unanswered); "
                "forcing reconnect"
            )
            await ws_client.force_reconnect("event stream stale")

        await self._run_periodic("WebSocket watchdog", check_interval, run_once)

    async def _periodic_version_poll(self) -> None:
        """Poll the HA version over REST and self-test when it changes.

        The WebSocket ``on_connected`` hook detects an update only if the socket
        reconnects; when the socket is itself broken, that never happens and an
        HA update goes unverified. Polling over REST closes that hole.
        """

        async def run_once() -> None:
            ha_client = self.ha_client
            if ha_client is None:
                return
            ha_config = await ha_client.get_config()
            await self._check_ha_version_change(ha_config.get("version"))

        await self._run_periodic(
            "Home Assistant version poll",
            self.config.self_test.version_poll_interval_seconds,
            run_once,
        )

    async def _periodic_heartbeat(self) -> None:
        """Stamp the heartbeat helper in HA so the dead-man's-switch automation
        can alert when HA Boss stops beating.

        Beats immediately (so a restart clears staleness fast), then every
        ``heartbeat.interval_seconds``. Failures are logged and retried on the
        next beat.

        With ``heartbeat.require_websocket`` the beat is withheld while the
        event stream is down. The heartbeat travels over REST, so it otherwise
        keeps reporting "alive" through a dead WebSocket — which is how HA Boss
        once monitored nothing for three days with every indicator green.
        Withholding it lets the existing HA-side staleness automation alert.
        """
        from ha_boss.monitoring.heartbeat import send_heartbeat

        heartbeat = self.config.heartbeat

        async def run_once() -> None:
            ha_client = self.ha_client
            if ha_client is None:
                return
            if heartbeat.require_websocket and not self._websocket_stream_is_live():
                logger.warning(
                    "Withholding heartbeat: the WebSocket event "
                    "stream is not live, so HA Boss is not monitoring"
                )
                return
            failing_since = self._discovery_failing_since
            if (
                failing_since is not None
                and time.monotonic() - failing_since >= _DISCOVERY_BLIND_HEARTBEAT_SECONDS
            ):
                logger.warning(
                    "Withholding heartbeat: entity discovery has been "
                    "failing since startup, so HA Boss is monitoring nothing"
                )
                return
            try:
                await send_heartbeat(ha_client, heartbeat.entity_id)
            except Exception as e:
                # Expected while HA is restarting; retried on the next beat.
                logger.warning(f"Heartbeat failed: {e}")
                return
            logger.debug(f"Heartbeat sent to {heartbeat.entity_id}")

        await self._run_periodic("heartbeat", heartbeat.interval_seconds, run_once, run_first=True)

    async def _periodic_self_check(self) -> None:
        """Re-run the notification-pipeline self-check once a day."""
        from ha_boss.monitoring.self_check import run_self_check

        async def run_once() -> None:
            ha_client = self.ha_client
            notification_manager = self.notification_manager
            if ha_client and notification_manager:
                await run_self_check(
                    config=self.config,
                    ha_client=ha_client,
                    notification_manager=notification_manager,
                )

        await self._run_periodic("periodic self-check", _ONE_DAY, run_once)

    async def _on_websocket_state_changed(self, event: dict[str, Any]) -> None:
        """Handle state_changed events from WebSocket.

        Args:
            event: WebSocket state_changed event data containing entity_id, new_state, old_state
        """
        try:
            # On-demand deep self-test: request helper flipped off → on in HA
            deep_selftest = self.deep_selftest
            if (
                deep_selftest is not None
                and event.get("entity_id") == self.config.self_test.request_entity_id
                and (event.get("new_state") or {}).get("state") == "on"
                and (event.get("old_state") or {}).get("state") != "on"
            ):
                task = asyncio.create_task(self._run_deep_selftest("switch"))
                task.set_name("deep_selftest_switch")
                self._tasks.append(task)

            # Update state tracker with full event data
            # event structure: {entity_id: "...", new_state: {...}, old_state: {...}}
            state_tracker = self.state_tracker
            if state_tracker:
                await state_tracker.update_state(event)

        except Exception as e:
            logger.error(f"Error handling WebSocket state change: {e}", exc_info=True)

    async def _on_websocket_connected(self, ha_version: str | None) -> None:
        """Handle a successful WebSocket (re)connection.

        Persists the observed HA version and runs the deep self-test when it
        changed — a reconnect follows every Home Assistant restart, so this is
        where an HA update first becomes visible. Scheduled as a background task
        so the connect path is never blocked by a test run.

        Also opens a settling window on the health monitor. A connect means
        either startup or a reconnect after an outage; in both cases the cached
        entity states are stale and Home Assistant may still be repopulating,
        so alerting immediately reports the restart rather than a real fault.

        Args:
            ha_version: HA version reported by the auth handshake
        """
        health_monitor = self.health_monitor
        if health_monitor is not None:
            health_monitor.begin_settling_period(self.config.monitoring.reconnect_settle_seconds)
        config_entry_monitor = self.config_entry_monitor
        if config_entry_monitor is not None:
            config_entry_monitor.begin_settling_period(
                self.config.monitoring.reconnect_settle_seconds
            )
        repairs_monitor = self.repairs_monitor
        if repairs_monitor is not None:
            # Also lists the issues again: changes while disconnected sent no events
            repairs_monitor.begin_settling_period(self.config.monitoring.reconnect_settle_seconds)

        if self.deep_selftest is None:
            return
        task = asyncio.create_task(self._check_ha_version_change(ha_version))
        task.set_name("deep_selftest_version_check")
        self._tasks.append(task)

    async def _run_deep_selftest(self, trigger: str) -> None:
        """Run the deep self-test, containing any failure to a log line."""
        deep_selftest = self.deep_selftest
        if deep_selftest is None:
            return
        try:
            await deep_selftest.run(trigger=trigger)
        except Exception as e:
            logger.error(f"Deep self-test crashed: {e}", exc_info=True)

    async def _check_ha_version_change(self, ha_version: str | None) -> None:
        """Persist the HA version and self-test on change, containing failures."""
        deep_selftest = self.deep_selftest
        if deep_selftest is None:
            return
        try:
            await deep_selftest.check_version_change(ha_version)
        except Exception as e:
            logger.error(f"HA version check crashed: {e}", exc_info=True)

    async def _on_connect_lost(self) -> None:
        """Called once when the WebSocket has been disconnected for an extended period."""
        threshold_min = self.config.websocket.reconnect_notify_after_seconds // 60
        error_msg = (
            "Connection to Home Assistant has been lost for "
            f"over {threshold_min} minutes — still retrying."
        )
        logger.error(error_msg)
        escalation_manager = self.escalation_manager
        if escalation_manager:
            try:
                await escalation_manager.notify_connection_error(error_msg)
            except Exception as e:
                logger.error(
                    f"Failed to send connection-lost notification: {e}",
                    exc_info=True,
                )

    async def _on_notification_action(self, data: dict[str, Any]) -> None:
        """Handle a mobile_app_notification_action event (e.g. acknowledge tap).

        Args:
            data: Event data; its ``action`` field identifies the tapped action.
        """
        action = data.get("action", "")
        manager = self.notification_manager
        if manager and action:
            try:
                await manager.handle_notification_action(action)
            except Exception as e:
                logger.error(
                    f"Error handling notification action {action!r}: {e}",
                    exc_info=True,
                )

    async def _on_state_updated(
        self, new_state: EntityState, old_state: EntityState | None
    ) -> None:
        """Callback when entity state is updated.

        Args:
            new_state: New entity state
            old_state: Previous state (if any)
        """

        # Feed the update into the health monitor's stateful pipeline. It reports
        # through the on_issue_detected callback itself (after the grace period,
        # deduped, and persisted), so this must not also notify — an earlier
        # version called the grace-bypassing check_entity_now() here and alerted
        # on every single state event.
        health_monitor = self.health_monitor
        if health_monitor:
            try:
                await health_monitor.check_entity_state(new_state)
            except Exception as e:
                logger.error(
                    f"Error checking health for {new_state.entity_id}: {e}",
                    exc_info=True,
                )

    async def _on_health_issue(self, issue: HealthIssue) -> None:
        """Callback when health issue is detected.

        Args:
            issue: Detected health issue
        """
        logger.info(
            f"Health issue detected: {issue.entity_id} - {issue.issue_type} "
            f"(detected at {issue.detected_at})"
        )

        # Recovery: nothing to alert on, just clear the earlier alert
        if issue.issue_type == "recovered":
            logger.info(f"Entity {issue.entity_id} recovered")
            # Clear any prior issue-detected alert WITHOUT emitting a recovery
            # notification: there is no recovery-alert setting, and a user who enabled
            # on_issue_detected only asked to hear about problems.
            escalation_manager = self.escalation_manager
            if escalation_manager and self.config.notifications.on_issue_detected:
                try:
                    await escalation_manager.dismiss_issue_detected(issue.entity_id)
                except Exception as e:
                    logger.debug(
                        f"Failed to clear issue-detected notification for {issue.entity_id}: {e}"
                    )
            return

        escalation_manager = self.escalation_manager

        # Monitor-and-notify: alert on detection (HA Boss never changes HA itself)
        if escalation_manager and issue.issue_type in ("unavailable", "unknown", "stale"):
            try:
                await escalation_manager.notify_issue_detected(issue)
                # Invariant: no alert stays up for an entity HA Boss no longer monitors.
                # Eviction dismisses alerts already marked reported, but this one was
                # still being sent (not yet marked; HealthMonitor won't mark it), so the
                # eviction missed it: clear it here.
                state_tracker = self.state_tracker
                if (
                    self.config.notifications.on_issue_detected
                    and state_tracker
                    and not await state_tracker.is_entity_monitored(issue.entity_id)
                ):
                    await escalation_manager.dismiss_issue_detected(issue.entity_id)
            except Exception as e:
                logger.error(
                    f"Failed to send issue-detected notification for {issue.entity_id}: {e}"
                )

    async def stop(self) -> None:
        """Gracefully stop the HA Boss service.

        During startup this only asks start() to abort at its next step and waits for
        the cleanup it then runs: stopping components while start() is still creating
        and wiring them would race it (tasks spawned after cleanup, RUNNING after
        STOPPED).
        """
        if self.state == ServiceState.STARTING:
            logger.info("Stopping HA Boss service (startup in progress)...")
            self._shutdown_event.set()
            await self._cleanup_done.wait()
            logger.info("HA Boss service stopped")
            return

        if self.state != ServiceState.RUNNING:
            logger.warning(f"Service not running (state: {self.state})")
            return

        logger.info("Stopping HA Boss service...")
        self.state = ServiceState.STOPPING

        # Signal shutdown
        self._shutdown_event.set()

        # Stop background tasks and components, producers first
        await self._cleanup()

        self.state = ServiceState.STOPPED
        logger.info("HA Boss service stopped")

    async def _cleanup(self) -> None:
        """Stop background tasks and components, once.

        A second (or concurrent) call waits for the first to finish instead of
        stopping everything again.
        """
        if self._cleanup_started:
            await self._cleanup_done.wait()
            return
        self._cleanup_started = True
        try:
            await self._stop_components()
        finally:
            self._cleanup_done.set()

    async def _stop_components(self) -> None:
        """Stop background tasks and components, producers before consumers.

        Order: the WebSocket client (event stream, reconnects, reload-triggered
        discovery refreshes), background tasks (periodic loops, the startup
        discovery retry) and the periodic discovery refresh, the action verifier,
        then the health monitor, and last the HA client and database everything
        above uses. Stopping a consumer first let a discovery refresh or event that
        finished during shutdown call into a stopped health monitor or a closed
        client. Each cancellation is awaited; errors are logged, not raised.
        """
        if self.websocket_client:
            try:
                await self.websocket_client.stop()
            except Exception as e:
                logger.error(f"Error stopping WebSocket: {e}")

        tasks, self._tasks = self._tasks, []
        for task in tasks:
            task.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for task, result in zip(tasks, results, strict=True):
            if isinstance(result, Exception):
                logger.error(
                    f"Background task {task.get_name()} failed during shutdown: {result}",
                    exc_info=result,
                )

        if self.entity_discovery:
            try:
                await self.entity_discovery.stop_periodic_refresh()
            except Exception as e:
                logger.error(f"Error stopping entity discovery: {e}")

        # Cancel any pending action verification tasks
        if self.action_verifier:
            try:
                await self.action_verifier.shutdown()
            except Exception as e:
                logger.error(f"Error shutting down action verifier: {e}")
            self.action_verifier = None

        if self.health_monitor:
            try:
                await self.health_monitor.stop()
            except Exception as e:
                logger.error(f"Error stopping health monitor: {e}")

        # Send entity alerts still queued (the periodic flush is stopped by now)
        if self.escalation_manager and self.ha_client:
            try:
                await asyncio.wait_for(
                    self.escalation_manager.flush_issue_alerts(force=True),
                    timeout=FINAL_FLUSH_TIMEOUT_SECONDS,
                )
            except Exception as e:
                logger.error(f"Error sending queued alerts during shutdown: {e}")

        if self.ha_client:
            try:
                await self.ha_client.close()
            except Exception as e:
                logger.error(f"Error closing HA client: {e}")

        if self.database:
            try:
                await self.database.close()
            except Exception as e:
                logger.error(f"Error closing database: {e}")

    async def run_forever(self) -> None:
        """Run the service until interrupted.

        This is the main entry point for running the service in foreground mode.
        Sets up signal handlers and runs until SIGTERM or SIGINT.
        """
        # Set up signal handlers
        loop = asyncio.get_running_loop()

        stop_tasks: set[asyncio.Task[None]] = set()  # keep a reference until done

        def signal_handler(sig: signal.Signals) -> None:
            logger.info(f"Received signal {sig.name}, initiating shutdown...")
            task = asyncio.create_task(self.stop())
            stop_tasks.add(task)
            task.add_done_callback(stop_tasks.discard)

        # Register signal handlers
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, partial(signal_handler, sig))

        # Start the service
        await self.start()

        # Wait for shutdown signal
        await self._shutdown_event.wait()
        # stop() sets the event before it cleans up. Returning now would let
        # asyncio.run() cancel the unfinished cleanup (health monitor, HA client and
        # database never closed), so wait for it.
        await self._cleanup_done.wait()
        # Let the signal's stop() task finish (it logs the final line) before returning.
        await asyncio.gather(*stop_tasks, return_exceptions=True)

        logger.info("Service run completed")

    def get_status(self) -> dict[str, Any]:
        """Get current service status.

        Returns:
            Dictionary with service status information
        """
        uptime_seconds = 0.0
        if self.start_time:
            uptime_seconds = (datetime.now(UTC) - self.start_time).total_seconds()

        return {
            "state": self.state,
            "mode": self.config.mode,
            "uptime_seconds": uptime_seconds,
            "start_time": self.start_time.isoformat() if self.start_time else None,
            "websocket_connected": (
                self.websocket_client.is_connected() if self.websocket_client else False
            ),
        }
