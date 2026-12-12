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
from ha_boss.core.types import HealthIssue
from ha_boss.discovery.integration_manager import IntegrationDiscovery
from ha_boss.monitoring.health_monitor import HealthMonitor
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


class ServiceState:
    """Service lifecycle states."""

    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    ERROR = "error"


class HABossService:
    """Main service orchestration for HA Boss.

    Coordinates all MVP components for multiple Home Assistant instances:
    - Per-instance WebSocket monitoring
    - Per-instance Health detection
    - Per-instance Notification escalation
    - Shared database for all instances
    """

    def __init__(self, config: Config) -> None:
        """Initialize HA Boss service.

        Args:
            config: HA Boss configuration
        """
        self.config = config
        self.state = ServiceState.STOPPED

        # Shared components (initialized in start())
        self.database: Database | None = None

        # Per-instance components (keyed by instance_id)
        self.ha_clients: dict[str, HomeAssistantClient] = {}
        self.websocket_clients: dict[str, WebSocketClient] = {}
        self.state_trackers: dict[str, StateTracker] = {}
        self.health_monitors: dict[str, HealthMonitor] = {}
        self.integration_discoveries: dict[str, IntegrationDiscovery] = {}
        self.entity_discoveries: dict[str, EntityDiscoveryService | None] = {}
        self.integration_classifiers: dict[str, IntegrationClassifier | None] = {}
        self.notification_managers: dict[str, NotificationManager] = {}
        self.escalation_managers: dict[str, NotificationEscalator] = {}
        self.action_verifiers: dict[str, ActionVerifier] = {}
        self.deep_selftests: dict[str, DeepSelfTest] = {}

        # Instances whose startup entity discovery failed (time.monotonic() of the
        # failure); they monitor nothing until a retry (started with the background
        # tasks) or any other refresh succeeds.
        self._discovery_failing_since: dict[str, float] = {}

        # Background tasks
        self._tasks: list[asyncio.Task[None]] = []
        self._shutdown_event = asyncio.Event()

        self.start_time: datetime | None = None

        # WebSocket broadcast throttling (per instance, per entity)
        # Key: f"{instance_id}:{entity_id}", Value: last broadcast timestamp

    def _get_default_instance_id(self) -> str:
        """Get the default instance ID (first instance or 'default').

        Returns:
            The default instance ID

        Raises:
            RuntimeError: If no instances are configured
        """
        if not self.ha_clients:
            raise RuntimeError("No instances configured")
        return list(self.ha_clients.keys())[0]

    # Backward compatibility properties for single-instance access
    @property
    def ha_client(self) -> "HomeAssistantClient | None":
        """Get the default HA client for backward compatibility."""
        return self.ha_clients.get(self._get_default_instance_id())

    @property
    def websocket_client(self) -> WebSocketClient | None:
        """Get the default WebSocket client for backward compatibility."""
        return self.websocket_clients.get(self._get_default_instance_id())

    @property
    def state_tracker(self) -> StateTracker | None:
        """Get the default state tracker for backward compatibility."""
        return self.state_trackers.get(self._get_default_instance_id())

    @property
    def health_monitor(self) -> HealthMonitor | None:
        """Get the default health monitor for backward compatibility."""
        return self.health_monitors.get(self._get_default_instance_id())

    @property
    def integration_discovery(self) -> IntegrationDiscovery | None:
        """Get the default integration discovery for backward compatibility."""
        return self.integration_discoveries.get(self._get_default_instance_id())

    @property
    def entity_discovery(self) -> "EntityDiscoveryService | None":
        """Get the default entity discovery for backward compatibility."""
        return self.entity_discoveries.get(self._get_default_instance_id())

    async def _initialize_instance(self, instance_id: str, url: str, token: str) -> None:
        """Initialize all components for a single Home Assistant instance.

        Args:
            instance_id: Unique identifier for this instance
            url: Home Assistant URL
            token: Long-lived access token

        Raises:
            HomeAssistantConnectionError: Cannot connect to HA
            HomeAssistantAuthError: Authentication failed
        """
        logger.info(f"[{instance_id}] Initializing instance...")
        assert self.database is not None  # set in start() before instances are initialized

        # 1. Create Home Assistant client
        logger.info(f"[{instance_id}] Connecting to Home Assistant at {url}...")
        from ha_boss.core.config import HomeAssistantInstance
        from ha_boss.core.ha_client import HomeAssistantClient

        instance = HomeAssistantInstance(instance_id=instance_id, url=url, token=token)
        self.ha_clients[instance_id] = HomeAssistantClient(instance=instance, config=self.config)

        # Test connection
        await self.ha_clients[instance_id].get_states()
        logger.info(f"[{instance_id}] ✓ Home Assistant connection established")

        # 2. Initialize notification manager
        logger.info(f"[{instance_id}] Initializing notification manager...")
        self.notification_managers[instance_id] = NotificationManager(
            config=self.config,
            ha_client=self.ha_clients[instance_id],
        )
        logger.info(f"[{instance_id}] ✓ Notification manager initialized")

        # 2b. Startup self-check: validate our own alerting pipeline against the
        # live instance (mobile push configured? notify services exist? heartbeat
        # target present?). Non-fatal — problems are notified, not raised.
        try:
            from ha_boss.monitoring.self_check import run_self_check

            await run_self_check(
                config=self.config,
                ha_client=self.ha_clients[instance_id],
                notification_manager=self.notification_managers[instance_id],
                instance_id=instance_id,
            )
        except Exception as e:
            logger.warning(f"[{instance_id}] Startup self-check failed to run: {e}")

        # 3. Discover integrations
        logger.info(f"[{instance_id}] Discovering integrations...")
        self.integration_discoveries[instance_id] = IntegrationDiscovery(
            ha_client=self.ha_clients[instance_id],
            database=self.database,
            config=self.config,
        )
        # Attempt discovery but don't fail if it doesn't work
        try:
            await self.integration_discoveries[instance_id].discover_all()
            logger.info(f"[{instance_id}] ✓ Integration discovery completed")
        except Exception as e:
            logger.warning(f"[{instance_id}] Integration discovery failed, continuing anyway: {e}")

        # 4. Entity discovery from automations/scenes/scripts
        if self.config.monitoring.auto_discovery.enabled:
            from ha_boss.discovery.entity_discovery import EntityDiscoveryService

            logger.info(f"[{instance_id}] Initializing entity discovery...")

            async def on_discovery_refreshed(states: list[dict[str, Any]]) -> None:
                await self._on_discovery_refreshed(instance_id, states)

            entity_discovery = EntityDiscoveryService(
                ha_client=self.ha_clients[instance_id],
                database=self.database,
                config=self.config,
                on_refreshed=on_discovery_refreshed,
            )
            self.entity_discoveries[instance_id] = entity_discovery
            try:
                stats = await entity_discovery.discover_and_refresh(
                    trigger_type="startup", trigger_source="service_init"
                )
                logger.info(
                    f"[{instance_id}] ✓ Entity discovery completed: "
                    f"{stats['automations_found']} automations, "
                    f"{stats['scenes_found']} scenes, {stats['scripts_found']} scripts, "
                    f"{stats['entities_discovered']} entities"
                )
                # A previous run may have left one up; dismissing a missing id is a no-op
                await self._dismiss_discovery_failure(instance_id)
            except Exception as e:
                # Keep the (empty) discovery scope rather than running unfiltered:
                # monitoring every HA entity would flood alerts. A background retry
                # fills the tracker once discovery succeeds.
                logger.warning(
                    f"[{instance_id}] Entity discovery failed at startup: {e}. "
                    f"Monitoring NO entities until it succeeds; retrying in "
                    f"{self._discovery_retry_delays()[0]:.0f}s"
                )
                # No notification yet: on a host reboot HA is often still starting. The
                # retry loop raises it once discovery has failed for a few minutes.
                self._discovery_failing_since[instance_id] = time.monotonic()
        else:
            logger.info(f"[{instance_id}] Entity auto-discovery disabled in configuration")
            self.entity_discoveries[instance_id] = None

        # 5. Initialize state tracker with REST snapshot
        logger.info(f"[{instance_id}] Initializing state tracker...")

        # Create callback wrapper to include instance_id
        async def on_state_updated_wrapper(
            new_state: EntityState, old_state: EntityState | None
        ) -> None:
            await self._on_state_updated(instance_id, new_state, old_state)

        self.state_trackers[instance_id] = StateTracker(
            instance_id=instance_id,
            database=self.database,
            # Wire in discovery so the tracker only caches (and the health monitor
            # only checks) entities that auto-discovery found in automations/scenes/
            # scripts. Without this the REST snapshot below loads ALL entities
            # unfiltered, the monitored set is effectively "everything", and
            # unreferenced cloud entities (PSN, Plex, Life360) get flagged when they
            # flap. integration_discovery feeds entity→integration mapping.
            entity_discovery=self.entity_discoveries.get(instance_id),
            integration_discovery=self.integration_discoveries.get(instance_id),
            on_state_updated=on_state_updated_wrapper,
        )

        # Fetch initial state from REST API
        states = await self.ha_clients[instance_id].get_states()
        for state_data in states:
            # Wrap REST API format in WebSocket event format
            event_data = {
                "entity_id": state_data.get("entity_id"),
                "new_state": state_data,
            }
            await self.state_trackers[instance_id].update_state(event_data)

        logger.info(f"[{instance_id}] ✓ State tracker initialized with {len(states)} entities")

        # 5b. Classify integrations by iot_class (cloud vs local) so the health
        # monitor can treat internet-dependent integrations (PSN, Plex, Life360)
        # gently, and link notifications to the entity's integration page. Always
        # built (the link doesn't depend on cloud handling; is_cloud() checks the
        # flag itself). Best-effort: if the first refresh fails the classifier is kept
        # with empty maps (no entity is cloud, no link) and the periodic refresh retries.
        from ha_boss.discovery.integration_classifier import IntegrationClassifier

        classifier = IntegrationClassifier(
            ha_client=self.ha_clients[instance_id],
            config=self.config,
            database=self.database,
            instance_id=instance_id,
        )
        self.integration_classifiers[instance_id] = classifier
        try:
            await classifier.refresh()
            logger.info(f"[{instance_id}] ✓ Integration classifier initialized")
        except Exception as e:
            logger.warning(
                f"[{instance_id}] Integration classification failed; continuing without "
                f"cloud handling or integration links until the next refresh: {e}"
            )

        # 6. Initialize health monitor
        logger.info(f"[{instance_id}] Initializing health monitor...")
        self.health_monitors[instance_id] = HealthMonitor(
            config=self.config,
            state_tracker=self.state_trackers[instance_id],
            database=self.database,
            on_issue_detected=lambda issue: self._on_health_issue(instance_id, issue),
            integration_classifier=self.integration_classifiers.get(instance_id),
        )
        await self.health_monitors[instance_id].start()
        logger.info(f"[{instance_id}] ✓ Health monitor started")

        # 8. Initialize escalation manager (shares the notification manager so
        #    mobile Ack dedup state is consistent between escalation and the
        #    action handler that processes companion app acknowledgements)
        logger.info(f"[{instance_id}] Initializing escalation manager...")
        self.escalation_managers[instance_id] = NotificationEscalator(
            config=self.config,
            notification_manager=self.notification_managers[instance_id],
        )
        logger.info(f"[{instance_id}] ✓ Escalation manager initialized")

        # 9h. Initialize action verifier (if enabled)
        if self.config.monitoring.action_verification.enabled:
            try:
                from ha_boss.monitoring.action_verifier import ActionVerifier

                logger.info(f"[{instance_id}] Initializing action verifier...")
                self.action_verifiers[instance_id] = ActionVerifier(
                    ha_client=self.ha_clients[instance_id],
                    notification_manager=self.notification_managers[instance_id],
                    config=self.config,
                    instance_id=instance_id,
                )
                logger.info(f"[{instance_id}] ✓ Action verifier initialized")
            except Exception as e:
                logger.warning(
                    f"[{instance_id}] Failed to initialize action verifier: {e}. "
                    "Action verification disabled for this instance."
                )

        # 10. Connect WebSocket
        logger.info(f"[{instance_id}] Connecting to Home Assistant WebSocket...")
        action_verifier = self.action_verifiers.get(instance_id)
        # Only handle notification actions when mobile push is configured (the
        # acknowledge action arrives via the companion app).
        on_notification_action = (
            (lambda data: self._on_notification_action(instance_id, data))
            if self.config.notifications.mobile_push_services
            else None
        )
        # Deep self-test (if enabled) is created before the WebSocket client so the
        # on_connected callback (fired during start()) finds it; the client
        # reference is attached below, before start().
        on_connected = None
        if self.config.self_test.enabled:
            from ha_boss.monitoring.deep_selftest import DeepSelfTest

            self.deep_selftests[instance_id] = DeepSelfTest(
                config=self.config,
                ha_client=self.ha_clients[instance_id],
                database=self.database,
                notification_manager=self.notification_managers[instance_id],
                websocket_client=None,
                instance_id=instance_id,
            )
            on_connected = lambda ha_version: self._on_websocket_connected(  # noqa: E731
                instance_id, ha_version
            )
        self.websocket_clients[instance_id] = WebSocketClient(
            instance=instance,
            config=self.config,
            entity_discovery=self.entity_discoveries.get(instance_id),
            on_state_changed=lambda event: self._on_websocket_state_changed(instance_id, event),
            on_service_call=(
                action_verifier.handle_service_call if action_verifier is not None else None
            ),
            on_notification_action=on_notification_action,
            on_connect_lost=lambda: self._on_connect_lost(instance_id),
            on_connected=on_connected,
        )
        if instance_id in self.deep_selftests:
            self.deep_selftests[instance_id].websocket_client = self.websocket_clients[instance_id]
            logger.info(f"[{instance_id}] ✓ Deep self-test initialized")
        await self.websocket_clients[instance_id].start()

        logger.info(f"[{instance_id}] ✓ WebSocket connected and subscribed")

        logger.info(f"[{instance_id}] ✅ Instance initialization complete")

    async def start(self) -> None:
        """Start the HA Boss service and all components.

        Initialization order:
        1. Database initialization
        2. Home Assistant client connection + test
        3. Notification manager
        4. Integration discovery
        5. Entity discovery (auto-discovery from automations/scenes/scripts)
        6. State tracker with REST snapshot (filtered by discovery)
        7. Health monitor
        8. Escalation manager
        9. WebSocket connection and subscription
        10. Background monitoring tasks (including periodic discovery)

        Raises:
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
            # 1. Initialize database (shared across all instances)
            logger.info("Initializing database...")
            self.database = Database(self.config.database.path)
            await self.database.init_db()

            # Validate database schema version
            is_valid, message = await self.database.validate_version()
            if not is_valid:
                logger.error(f"Database schema version error: {message}")
                raise DatabaseError(message)
            logger.info(f"✓ Database initialized ({message})")

            # 2. Initialize all Home Assistant instances (from config: url/token or instances)
            instances = self.config.home_assistant.instances
            if not instances:
                raise ValueError("No Home Assistant instances configured. Cannot start service.")

            logger.info(f"Initializing {len(instances)} Home Assistant instance(s)...")

            # Initialize instances sequentially to avoid overwhelming resources
            for instance_config in instances:
                await self._initialize_instance(
                    instance_id=instance_config.instance_id,
                    url=instance_config.url,
                    token=instance_config.token,
                )

            logger.info(f"✅ All {len(instances)} instance(s) initialized successfully")

            # 3. Start background tasks
            logger.info("Starting background tasks...")
            self._start_background_tasks()

            # 4. Startup deep self-test (if enabled) — after everything is wired,
            # so the discovery/notification checks see the real component state.
            for instance_id in self.deep_selftests:
                task = asyncio.create_task(self._run_deep_selftest(instance_id, "startup"))
                task.set_name(f"deep_selftest_startup_{instance_id}")
                self._tasks.append(task)

            self.state = ServiceState.RUNNING
            logger.info("✅ HA Boss service started successfully")
            logger.info(f"Mode: {self.config.mode}")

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
            name: Loop name for error logs, prefixed with ``[instance_id]`` where
                there is one (logged as "<name> failed: <error>")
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
        """Start all background tasks for all instances."""
        # Note: WebSocket is already started in _initialize_instance() via start(),
        # which creates its own listening loop. HealthMonitor likewise runs its own
        # loop per instance.
        refresh_interval = self.config.monitoring.auto_discovery.refresh_interval_seconds

        for instance_id in self.websocket_clients:
            self._spawn(
                self._periodic_snapshot_validation(instance_id),
                f"periodic_snapshot_validation_{instance_id}",
            )

            entity_discovery = self.entity_discoveries.get(instance_id)
            if entity_discovery and instance_id in self._discovery_failing_since:
                self._spawn(
                    self._retry_initial_discovery(instance_id),
                    f"initial_discovery_retry_{instance_id}",
                )

            if entity_discovery and refresh_interval > 0:
                self._spawn(
                    entity_discovery.start_periodic_refresh(refresh_interval),
                    f"periodic_discovery_refresh_{instance_id}",
                )

            # Same cadence as entity discovery
            if self.integration_classifiers.get(instance_id) is not None and refresh_interval > 0:
                self._spawn(
                    self._periodic_classifier_refresh(instance_id, refresh_interval),
                    f"periodic_classifier_refresh_{instance_id}",
                )

            if self.config.websocket.event_staleness_seconds > 0:
                self._spawn(
                    self._periodic_websocket_watchdog(instance_id),
                    f"periodic_websocket_watchdog_{instance_id}",
                )

            if self.config.heartbeat.enabled:
                self._spawn(
                    self._periodic_heartbeat(instance_id), f"periodic_heartbeat_{instance_id}"
                )

            # REST-based HA version poll (self-test trigger independent of the WebSocket)
            if (
                instance_id in self.deep_selftests
                and self.config.self_test.version_poll_interval_seconds > 0
            ):
                self._spawn(
                    self._periodic_version_poll(instance_id),
                    f"periodic_version_poll_{instance_id}",
                )

            self._spawn(
                self._periodic_self_check(instance_id), f"periodic_self_check_{instance_id}"
            )

        if self.config.database.retention_days > 0:
            self._spawn(self._periodic_db_cleanup(), "periodic_db_cleanup")

        logger.info(
            f"Started {len(self._tasks)} background tasks for {len(self.websocket_clients)} instance(s)"
        )

    async def _periodic_snapshot_validation(self, instance_id: str) -> None:
        """Periodically validate state tracker cache against REST API snapshot.

        Runs immediately, then every ``monitoring.snapshot_interval_seconds``.

        Args:
            instance_id: Home Assistant instance identifier
        """

        async def run_once() -> None:
            ha_client = self.ha_clients.get(instance_id)
            state_tracker = self.state_trackers.get(instance_id)
            if not (ha_client and state_tracker):
                return

            logger.debug(f"[{instance_id}] Fetching REST API snapshot for validation...")
            states = await ha_client.get_states()
            for state_data in states:
                entity_id = state_data.get("entity_id")
                if entity_id:
                    # update_state() takes the WebSocket event shape; a bare REST state
                    # has no "new_state" and must be wrapped (as at startup).
                    await state_tracker.update_state(
                        {"entity_id": entity_id, "new_state": state_data}
                    )
            logger.debug(f"[{instance_id}] Validated {len(states)} entities via REST snapshot")

        await self._run_periodic(
            f"[{instance_id}] periodic snapshot validation",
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

    async def _retry_initial_discovery(self, instance_id: str) -> None:
        """Retry a failed startup entity discovery with backoff until it succeeds.

        Until then the instance monitors nothing. On success the discovery
        service's on_refreshed callback reconciles the state tracker, which adds
        the monitored entities and health-checks them.

        Args:
            instance_id: Home Assistant instance identifier
        """
        delay, cap = self._discovery_retry_delays()
        while not self._shutdown_event.is_set():
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                return
            if self._shutdown_event.is_set():
                return

            entity_discovery = self.entity_discoveries.get(instance_id)
            if entity_discovery is None or instance_id not in self._discovery_failing_since:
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
                    f"[{instance_id}] Entity discovery retry failed: {e}. Still monitoring "
                    f"NO entities; retrying in {delay:.0f}s"
                )
                failing_since = self._discovery_failing_since.get(instance_id)
                if (
                    failing_since is not None
                    and time.monotonic() - failing_since >= _DISCOVERY_FAILURE_NOTIFY_SECONDS
                ):
                    # Deduped by the notification manager, so raised once
                    await self._notify_discovery_failure(instance_id, e)
                    if instance_id not in self._discovery_failing_since:
                        # A concurrent refresh succeeded (and dismissed) while sending
                        await self._dismiss_discovery_failure(instance_id)
                continue

            return

    @staticmethod
    def _discovery_failure_context(error: Exception | None = None) -> NotificationContext:
        """Notification context for a failed startup entity discovery."""
        problem = (
            f"Entity discovery failed at startup ({error}). HA Boss is monitoring NO "
            f"entities until it succeeds; it retries automatically."
        )
        return NotificationContext(
            notification_type=NotificationType.SELF_CHECK,
            severity=NotificationSeverity.WARNING,
            integration_name=_DISCOVERY_FAILURE_CONTEXT_NAME,
            extra={"problems": [problem]},
        )

    async def _notify_discovery_failure(self, instance_id: str, error: Exception) -> None:
        """Raise the persistent "discovery failed, monitoring nothing" notification."""
        manager = self.notification_managers.get(instance_id)
        if manager is None:
            return
        try:
            # HA only: the retry loop already logs every failure
            await manager.notify(
                self._discovery_failure_context(error),
                channels=[NotificationChannel.HOME_ASSISTANT],
            )
        except Exception as e:
            logger.error(f"[{instance_id}] Failed to send discovery-failure notification: {e}")

    async def _dismiss_discovery_failure(self, instance_id: str) -> None:
        """Clear the discovery-failure notification once discovery has succeeded."""
        manager = self.notification_managers.get(instance_id)
        if manager is None:
            return
        try:
            await manager.dismiss(manager.notification_id_for(self._discovery_failure_context()))
        except Exception as e:
            logger.debug(f"[{instance_id}] Failed to clear discovery-failure notification: {e}")

    async def _on_discovery_refreshed(self, instance_id: str, states: list[dict[str, Any]]) -> None:
        """Apply a successful discovery refresh to the instance's tracker and monitor.

        Newly monitored entities are added to the state tracker (and health-checked);
        entities no longer monitored are evicted and their issue tracking dropped.
        An evicted entity that had alerted gets its issue-detected notification
        dismissed, without a recovery alert: once it is out of scope HA Boss can't
        clear that alert when the entity recovers, so it would otherwise linger.

        Args:
            instance_id: Home Assistant instance identifier
            states: HA state snapshot the refresh built its monitored set from
        """
        # Any successful refresh (retry, periodic or reload-triggered) ends the
        # startup-failure retry loop and clears its notification.
        if self._discovery_failing_since.pop(instance_id, None) is not None:
            logger.info(
                f"[{instance_id}] ✓ Entity discovery succeeded after failing at startup; "
                f"monitoring resumed"
            )
            await self._dismiss_discovery_failure(instance_id)

        state_tracker = self.state_trackers.get(instance_id)
        if state_tracker is None:
            # The startup discovery runs before the tracker exists; the tracker is
            # then built from a fresh snapshot, filtered by the new monitored set.
            return

        evicted = await state_tracker.refresh_monitored_set(states)
        health_monitor = self.health_monitors.get(instance_id)
        if not (evicted and health_monitor):
            return

        reported = health_monitor.forget_entities(evicted)
        escalation_manager = self.escalation_managers.get(instance_id)
        if not (escalation_manager and self.config.notifications.on_issue_detected):
            return
        for entity_id in reported:
            try:
                await escalation_manager.dismiss_issue_detected(entity_id)
            except Exception as e:
                logger.debug(
                    f"[{instance_id}] Failed to clear issue-detected notification for "
                    f"no-longer-monitored {entity_id}: {e}"
                )

    async def _periodic_classifier_refresh(self, instance_id: str, interval: float) -> None:
        """Periodically re-classify entities so newly-added cloud integrations are detected.

        Args:
            instance_id: Home Assistant instance identifier
            interval: Seconds between refreshes
        """

        async def run_once() -> bool | None:
            classifier = self.integration_classifiers.get(instance_id)
            if classifier is None:
                return False
            await classifier.refresh()
            logger.debug(f"[{instance_id}] Integration classifier refreshed")
            return None

        await self._run_periodic(
            f"[{instance_id}] integration classifier refresh", interval, run_once
        )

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

    def _websocket_stream_is_live(self, instance_id: str) -> bool:
        """Whether the instance's WebSocket is connected *and* delivering messages.

        ``is_connected()`` alone is not enough: a half-open socket reports open
        while nothing arrives. Anything past the staleness threshold counts as
        dead — the watchdog is concurrently forcing a reconnect.

        Args:
            instance_id: Home Assistant instance identifier

        Returns:
            True when the event stream can be trusted.
        """
        ws_client = self.websocket_clients.get(instance_id)
        if ws_client is None:
            return False
        if not ws_client.is_connected():
            return False

        threshold = self.config.websocket.event_staleness_seconds
        if threshold <= 0:
            return True

        silent_for = ws_client.seconds_since_last_message()
        return silent_for is None or silent_for < threshold

    async def _periodic_websocket_watchdog(self, instance_id: str) -> None:
        """Force a reconnect when the WebSocket stops delivering messages.

        Exception handling in the listen loop cannot catch every way a stream
        dies (a half-open TCP connection delivers nothing and raises nothing),
        so liveness is asserted positively: if nothing has arrived for
        ``event_staleness_seconds``, probe with a ping and require a reply.

        Args:
            instance_id: Home Assistant instance identifier
        """
        threshold = self.config.websocket.event_staleness_seconds
        probe_timeout = self.config.websocket.staleness_probe_timeout_seconds
        # Check often enough to detect staleness promptly without busy-looping.
        check_interval = max(30, threshold // 5)

        async def run_once() -> None:
            ws_client = self.websocket_clients.get(instance_id)
            if ws_client is None:
                return

            silent_for = ws_client.seconds_since_last_message()
            if silent_for is None or silent_for < threshold:
                return

            # Nothing for a while. A genuinely quiet instance answers a ping;
            # a dead stream does not.
            logger.info(
                f"[{instance_id}] No WebSocket message for {silent_for:.0f}s; "
                f"probing the event stream"
            )
            if await ws_client.send_ping():
                await asyncio.sleep(probe_timeout)
                silent_for = ws_client.seconds_since_last_message()
                if silent_for is not None and silent_for < threshold:
                    return

            logger.warning(
                f"[{instance_id}] WebSocket event stream is stale "
                f"(no message for {threshold}s, liveness probe unanswered); "
                f"forcing reconnect"
            )
            await ws_client.force_reconnect("event stream stale")

        await self._run_periodic(f"[{instance_id}] WebSocket watchdog", check_interval, run_once)

    async def _periodic_version_poll(self, instance_id: str) -> None:
        """Poll the HA version over REST and self-test when it changes.

        The WebSocket ``on_connected`` hook detects an update only if the socket
        reconnects; when the socket is itself broken, that never happens and an
        HA update goes unverified. Polling over REST closes that hole.

        Args:
            instance_id: Home Assistant instance identifier
        """

        async def run_once() -> None:
            ha_client = self.ha_clients.get(instance_id)
            if ha_client is None:
                return
            ha_config = await ha_client.get_config()
            await self._check_ha_version_change(instance_id, ha_config.get("version"))

        await self._run_periodic(
            f"[{instance_id}] Home Assistant version poll",
            self.config.self_test.version_poll_interval_seconds,
            run_once,
        )

    async def _periodic_heartbeat(self, instance_id: str) -> None:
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

        Args:
            instance_id: Home Assistant instance identifier
        """
        from ha_boss.monitoring.heartbeat import send_heartbeat

        heartbeat = self.config.heartbeat

        async def run_once() -> None:
            ha_client = self.ha_clients.get(instance_id)
            if ha_client is None:
                return
            if heartbeat.require_websocket and not self._websocket_stream_is_live(instance_id):
                logger.warning(
                    f"[{instance_id}] Withholding heartbeat: the WebSocket event "
                    f"stream is not live, so HA Boss is not monitoring"
                )
                return
            failing_since = self._discovery_failing_since.get(instance_id)
            if (
                failing_since is not None
                and time.monotonic() - failing_since >= _DISCOVERY_BLIND_HEARTBEAT_SECONDS
            ):
                logger.warning(
                    f"[{instance_id}] Withholding heartbeat: entity discovery has been "
                    f"failing since startup, so HA Boss is monitoring nothing"
                )
                return
            try:
                await send_heartbeat(ha_client, heartbeat.entity_id)
            except Exception as e:
                # Expected while HA is restarting; retried on the next beat.
                logger.warning(f"[{instance_id}] Heartbeat failed: {e}")
                return
            logger.debug(f"[{instance_id}] Heartbeat sent to {heartbeat.entity_id}")

        await self._run_periodic(
            f"[{instance_id}] heartbeat", heartbeat.interval_seconds, run_once, run_first=True
        )

    async def _periodic_self_check(self, instance_id: str) -> None:
        """Re-run the notification-pipeline self-check once a day.

        Args:
            instance_id: Home Assistant instance identifier
        """
        from ha_boss.monitoring.self_check import run_self_check

        async def run_once() -> None:
            ha_client = self.ha_clients.get(instance_id)
            notification_manager = self.notification_managers.get(instance_id)
            if ha_client and notification_manager:
                await run_self_check(
                    config=self.config,
                    ha_client=ha_client,
                    notification_manager=notification_manager,
                    instance_id=instance_id,
                )

        await self._run_periodic(f"[{instance_id}] periodic self-check", _ONE_DAY, run_once)

    async def _on_websocket_state_changed(self, instance_id: str, event: dict[str, Any]) -> None:
        """Handle state_changed events from WebSocket.

        Args:
            instance_id: Home Assistant instance identifier
            event: WebSocket state_changed event data containing entity_id, new_state, old_state
        """
        try:
            # On-demand deep self-test: request helper flipped off → on in HA
            deep_selftest = self.deep_selftests.get(instance_id)
            if (
                deep_selftest is not None
                and event.get("entity_id") == self.config.self_test.request_entity_id
                and (event.get("new_state") or {}).get("state") == "on"
                and (event.get("old_state") or {}).get("state") != "on"
            ):
                task = asyncio.create_task(self._run_deep_selftest(instance_id, "switch"))
                task.set_name(f"deep_selftest_switch_{instance_id}")
                self._tasks.append(task)

            # Update state tracker with full event data
            # event structure: {entity_id: "...", new_state: {...}, old_state: {...}}
            state_tracker = self.state_trackers.get(instance_id)
            if state_tracker:
                await state_tracker.update_state(event)

        except Exception as e:
            logger.error(
                f"[{instance_id}] Error handling WebSocket state change: {e}", exc_info=True
            )

    async def _on_websocket_connected(self, instance_id: str, ha_version: str | None) -> None:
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
            instance_id: Home Assistant instance identifier
            ha_version: HA version reported by the auth handshake
        """
        health_monitor = self.health_monitors.get(instance_id)
        if health_monitor is not None:
            health_monitor.begin_settling_period(self.config.monitoring.reconnect_settle_seconds)

        if instance_id not in self.deep_selftests:
            return
        task = asyncio.create_task(self._check_ha_version_change(instance_id, ha_version))
        task.set_name(f"deep_selftest_version_check_{instance_id}")
        self._tasks.append(task)

    async def _run_deep_selftest(self, instance_id: str, trigger: str) -> None:
        """Run the deep self-test, containing any failure to a log line."""
        deep_selftest = self.deep_selftests.get(instance_id)
        if deep_selftest is None:
            return
        try:
            await deep_selftest.run(trigger=trigger)
        except Exception as e:
            logger.error(f"[{instance_id}] Deep self-test crashed: {e}", exc_info=True)

    async def _check_ha_version_change(self, instance_id: str, ha_version: str | None) -> None:
        """Persist the HA version and self-test on change, containing failures."""
        deep_selftest = self.deep_selftests.get(instance_id)
        if deep_selftest is None:
            return
        try:
            await deep_selftest.check_version_change(ha_version)
        except Exception as e:
            logger.error(f"[{instance_id}] HA version check crashed: {e}", exc_info=True)

    async def _on_connect_lost(self, instance_id: str) -> None:
        """Called once when the WebSocket has been disconnected for an extended period.

        Args:
            instance_id: Home Assistant instance identifier
        """
        threshold_min = self.config.websocket.reconnect_notify_after_seconds // 60
        error_msg = (
            f"Connection to Home Assistant [{instance_id}] has been lost for "
            f"over {threshold_min} minutes — still retrying."
        )
        logger.error(f"[{instance_id}] {error_msg}")
        escalation_manager = self.escalation_managers.get(instance_id)
        if escalation_manager:
            try:
                await escalation_manager.notify_connection_error(error_msg)
            except Exception as e:
                logger.error(
                    f"[{instance_id}] Failed to send connection-lost notification: {e}",
                    exc_info=True,
                )

    async def _on_notification_action(self, instance_id: str, data: dict[str, Any]) -> None:
        """Handle a mobile_app_notification_action event (e.g. acknowledge tap).

        Args:
            instance_id: Home Assistant instance identifier
            data: Event data; its ``action`` field identifies the tapped action.
        """
        action = data.get("action", "")
        manager = self.notification_managers.get(instance_id)
        if manager and action:
            try:
                await manager.handle_notification_action(action)
            except Exception as e:
                logger.error(
                    f"[{instance_id}] Error handling notification action {action!r}: {e}",
                    exc_info=True,
                )

    async def _on_state_updated(
        self, instance_id: str, new_state: EntityState, old_state: EntityState | None
    ) -> None:
        """Callback when entity state is updated.

        Args:
            instance_id: Home Assistant instance identifier
            new_state: New entity state
            old_state: Previous state (if any)
        """

        # Feed the update into the health monitor's stateful pipeline. It reports
        # through the on_issue_detected callback itself (after the grace period,
        # deduped, and persisted), so this must not also notify — an earlier
        # version called the grace-bypassing check_entity_now() here and alerted
        # on every single state event.
        health_monitor = self.health_monitors.get(instance_id)
        if health_monitor:
            try:
                await health_monitor.check_entity_state(new_state)
            except Exception as e:
                logger.error(
                    f"[{instance_id}] Error checking health for {new_state.entity_id}: {e}",
                    exc_info=True,
                )

    async def _on_health_issue(self, instance_id: str, issue: HealthIssue) -> None:
        """Callback when health issue is detected.

        Args:
            instance_id: Home Assistant instance identifier
            issue: Detected health issue
        """
        logger.info(
            f"[{instance_id}] Health issue detected: {issue.entity_id} - {issue.issue_type} "
            f"(detected at {issue.detected_at})"
        )

        # Recovery: nothing to alert on, just clear the earlier alert
        if issue.issue_type == "recovered":
            logger.info(f"[{instance_id}] Entity {issue.entity_id} recovered")
            # Clear any prior issue-detected alert WITHOUT emitting a recovery
            # notification: there is no recovery-alert setting, and a user who enabled
            # on_issue_detected only asked to hear about problems.
            escalation_manager = self.escalation_managers.get(instance_id)
            if escalation_manager and self.config.notifications.on_issue_detected:
                try:
                    await escalation_manager.dismiss_issue_detected(issue.entity_id)
                except Exception as e:
                    logger.debug(
                        f"[{instance_id}] Failed to clear issue-detected notification for "
                        f"{issue.entity_id}: {e}"
                    )
            return

        escalation_manager = self.escalation_managers.get(instance_id)

        # Monitor-and-notify: alert on detection (HA Boss never changes HA itself)
        if escalation_manager and issue.issue_type in ("unavailable", "unknown", "stale"):
            try:
                await escalation_manager.notify_issue_detected(issue)
                # Invariant: no alert stays up for an entity HA Boss no longer monitors.
                # Eviction dismisses alerts already marked reported, but this one was
                # still being sent (not yet marked; HealthMonitor won't mark it), so the
                # eviction missed it: clear it here.
                state_tracker = self.state_trackers.get(instance_id)
                if (
                    self.config.notifications.on_issue_detected
                    and state_tracker
                    and not await state_tracker.is_entity_monitored(issue.entity_id)
                ):
                    await escalation_manager.dismiss_issue_detected(issue.entity_id)
            except Exception as e:
                logger.error(
                    f"[{instance_id}] Failed to send issue-detected notification for "
                    f"{issue.entity_id}: {e}"
                )

    async def stop(self) -> None:
        """Gracefully stop the HA Boss service."""
        if self.state not in (ServiceState.RUNNING, ServiceState.STARTING):
            logger.warning(f"Service not running (state: {self.state})")
            return

        logger.info("Stopping HA Boss service...")
        self.state = ServiceState.STOPPING

        # Signal shutdown
        self._shutdown_event.set()

        # Cancel all background tasks
        for task in self._tasks:
            task.cancel()

        # Wait for tasks to complete
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
            self._tasks.clear()

        # Cleanup components
        await self._cleanup()

        self.state = ServiceState.STOPPED
        logger.info("HA Boss service stopped")

    async def _cleanup(self) -> None:
        """Clean up all components for all instances."""

        # Clean up each instance
        for instance_id in list(self.ha_clients.keys()):
            logger.info(f"[{instance_id}] Cleaning up instance components...")

            # Stop health monitor
            health_monitor = self.health_monitors.get(instance_id)
            if health_monitor:
                try:
                    await health_monitor.stop()
                except Exception as e:
                    logger.error(f"[{instance_id}] Error stopping health monitor: {e}")

            # Stop entity discovery periodic refresh
            entity_discovery = self.entity_discoveries.get(instance_id)
            if entity_discovery:
                try:
                    await entity_discovery.stop_periodic_refresh()
                except Exception as e:
                    logger.error(f"[{instance_id}] Error stopping entity discovery: {e}")

            # Stop WebSocket
            websocket_client = self.websocket_clients.get(instance_id)
            if websocket_client:
                try:
                    await websocket_client.stop()

                except Exception as e:
                    logger.error(f"[{instance_id}] Error stopping WebSocket: {e}")

            # Close HA client
            ha_client = self.ha_clients.get(instance_id)
            if ha_client:
                try:
                    await ha_client.close()
                except Exception as e:
                    logger.error(f"[{instance_id}] Error closing HA client: {e}")

            # Cancel any pending action verification tasks
            action_verifier = self.action_verifiers.get(instance_id)
            if action_verifier:
                try:
                    await action_verifier.shutdown()
                except Exception as e:
                    logger.error(f"[{instance_id}] Error shutting down action verifier: {e}")

            # Remove new components from dictionaries
            self.action_verifiers.pop(instance_id, None)

        # Close database (shared)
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

        def signal_handler(sig: signal.Signals) -> None:
            logger.info(f"Received signal {sig.name}, initiating shutdown...")
            asyncio.create_task(self.stop())

        # Register signal handlers
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, partial(signal_handler, sig))

        # Start the service
        await self.start()

        # Wait for shutdown signal
        await self._shutdown_event.wait()

        logger.info("Service run completed")

    def get_status(self) -> dict[str, Any]:
        """Get current service status.

        Returns:
            Dictionary with service status information including all instances
        """
        uptime_seconds = 0.0
        if self.start_time:
            uptime_seconds = (datetime.now(UTC) - self.start_time).total_seconds()

        instances_status = {}
        for instance_id in self.ha_clients.keys():
            websocket_client = self.websocket_clients.get(instance_id)
            instances_status[instance_id] = {
                "websocket_connected": (
                    websocket_client.is_connected() if websocket_client else False
                ),
            }

        return {
            "state": self.state,
            "mode": self.config.mode,
            "uptime_seconds": uptime_seconds,
            "start_time": self.start_time.isoformat() if self.start_time else None,
            "instance_count": len(self.ha_clients),
            "instances": instances_status,
        }
