"""Alerts for Home Assistant config entries that fail or need re-authentication.

Home Assistant reports integration health per config entry. Two WebSocket
subscriptions carry what HA Boss needs:

* ``config_entries/subscribe`` sends every entry (``state``, ``reason``, ``domain``,
  ``title``, ``disabled_by``, ``source``) as a snapshot, then one item per change.
* ``config_entries/flow/subscribe`` sends the non-user config flows in progress, then
  ``added``/``removed`` changes. A flow whose ``context.source`` is ``reauth`` means the
  entry's credentials stopped working. An auth failure during setup leaves the entry
  in ``setup_error``; one while running leaves it ``loaded``, so only the flow shows it.

Both send a fresh snapshot on every subscribe, so a reconnect resyncs. Events only
update in-memory state; :meth:`ConfigEntryMonitor.check`, run periodically, applies
the grace period and calls the alert/resolve callbacks.

A problem is tracked as an *episode* per entry, from the first sighting until the
entry is healthy again. Home Assistant retries a ``setup_retry`` entry with backoff
(5 s doubling to 10 min), passing through ``setup_in_progress`` each time; those
transitional states keep the episode (and its kind) instead of ending it.
"""

import fnmatch
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from ha_boss.core.config import Config
from ha_boss.core.types import REAUTH, ConfigEntryProblem

logger = logging.getLogger(__name__)

# Config entry states that mean the integration isn't working. not_loaded (never
# set up, or unloaded on purpose) is not a failure.
FAILED_STATES = frozenset({"setup_error", "setup_retry", "migration_error", "failed_unload"})

# Passed through on every setup retry and reload, and (not_loaded) while Home
# Assistant starts up: no news about an open episode, which keeps its kind. An entry
# in one of these without an open episode is not a problem.
TRANSITIONAL_STATES = frozenset({"setup_in_progress", "unload_in_progress", "not_loaded"})

# not_loaded keeps an open episode only this long: a slow HA startup is over well
# within it, while an entry left unloaded (e.g. unloaded by hand) ends its episode.
NOT_LOADED_HOLD = timedelta(minutes=15)

# A change of kind (e.g. reauth -> setup_error while HA reloads an entry the user
# just re-authenticated) must last this long before it replaces the alert.
KIND_CHANGE_HOLD = timedelta(seconds=60)

# on_problem(problem, previous): previous is the alert of another kind already sent
# for this entry (dismiss it first), or None. Returns True once the alert was
# delivered; False keeps it pending, so the next check retries it (previous None).
ProblemCallback = Callable[[ConfigEntryProblem, ConfigEntryProblem | None], Awaitable[bool]]
ResolvedCallback = Callable[[ConfigEntryProblem], Awaitable[None]]


class ConfigEntryMonitor:
    """Tracks config entry state and reauth flows; alerts on persistent problems."""

    def __init__(
        self,
        config: Config,
        on_problem: ProblemCallback,
        on_resolved: ResolvedCallback,
        is_cloud_domain: Callable[[str], bool] | None = None,
    ) -> None:
        """Initialize the monitor.

        Args:
            config: HA Boss configuration (reads ``monitoring.config_entries`` and
                ``monitoring.cloud_handling``)
            on_problem: Called when a problem outlasts its grace period, and again
                if its kind changes for longer than :data:`KIND_CHANGE_HOLD`
            on_resolved: Called with the last reported problem once the entry is
                healthy again (or removed, disabled or ignored)
            is_cloud_domain: Returns whether an integration domain is cloud-based;
                None treats every integration as local
        """
        self.config = config
        self.on_problem = on_problem
        self.on_resolved = on_resolved
        self.is_cloud_domain = is_cloud_domain

        self._entries: dict[str, dict[str, Any]] = {}
        # flow_id -> (entry_id, handler) for reauth flows in progress. "removed"
        # events carry only the flow_id, so the mapping is kept here.
        self._reauth_flows: dict[str, tuple[str, str]] = {}
        # entry_id -> the open episode's current problem (since = episode start)
        self._open: dict[str, ConfigEntryProblem] = {}
        # entry_id -> (kind, first check that saw it) for a kind differing from the
        # alert that is up; replaces the alert once held for KIND_CHANGE_HOLD
        self._kind_change: dict[str, tuple[str, datetime]] = {}
        # entry_id -> since when the entry has been not_loaded
        self._not_loaded_since: dict[str, datetime] = {}
        # entry_id -> problem last alerted on, delivered or not (cleared on recovery)
        self._alerted: dict[str, ConfigEntryProblem] = {}
        # entry_id -> problem whose alert was delivered (no further attempts)
        self._reported: dict[str, ConfigEntryProblem] = {}
        # No alerting or resolving before this (see begin_settling_period)
        self._settle_until: datetime | None = None

    def begin_settling_period(self, seconds: int) -> None:
        """Hold alerts and resolutions for ``seconds`` after a (re)connect.

        While Home Assistant restarts, entries pass through not_loaded and
        setup_in_progress and reauth flows disappear until setup fails again; read
        as "recovered", that would clear open alerts and re-push them a grace period
        later. Events are still applied; only :meth:`check` waits.

        Args:
            seconds: Window length (0 = no window)
        """
        self._settle_until = datetime.now(UTC) + timedelta(seconds=seconds)

    def reset(self) -> None:
        """Forget all entries, flows and alerts without resolving anything.

        For when the subscriptions are refused (e.g. the token lost admin rights):
        HA Boss can no longer see config entries, which is not the same as them
        having recovered, so alerts already up are left as they are.
        """
        if self._alerted:
            logger.warning(
                f"Config entry monitoring unavailable; {len(self._alerted)} open "
                "integration alert(s) left as they are"
            )
        self._entries = {}
        self._reauth_flows = {}
        self._open = {}
        self._not_loaded_since = {}
        self._kind_change = {}
        self._alerted = {}
        self._reported = {}

    # ----------------------------------------------------------------- events

    def handle_entries_event(self, changes: list[dict[str, Any]]) -> None:
        """Apply a ``config_entries/subscribe`` event (snapshot or changes).

        Args:
            changes: The event's list of ``{"type": ..., "entry": {...}}`` items. A
                snapshot (sent on every subscribe) has ``type`` None on every item;
                an empty list clears all entries.
        """
        if _is_snapshot(changes):
            self._entries = {}
        for change in changes:
            entry = change.get("entry") or {}
            entry_id = entry.get("entry_id")
            if not entry_id:
                continue
            if change.get("type") == "removed":
                self._entries.pop(entry_id, None)
            else:
                self._entries[entry_id] = entry
        self._update_episodes(datetime.now(UTC))

    def handle_flows_event(self, changes: list[dict[str, Any]]) -> None:
        """Apply a ``config_entries/flow/subscribe`` event (snapshot or changes).

        Args:
            changes: The event's list of ``{"type": ..., "flow_id": ..., "flow": {...}}``
                items. ``removed`` items have no ``flow``. An empty list clears all flows.
        """
        if _is_snapshot(changes):
            self._reauth_flows = {}
        for change in changes:
            flow_id = change.get("flow_id")
            if not flow_id:
                continue
            if change.get("type") == "removed":
                self._reauth_flows.pop(flow_id, None)
                continue
            flow = change.get("flow") or {}
            context = flow.get("context") or {}
            entry_id = context.get("entry_id")
            if context.get("source") == REAUTH and entry_id:
                self._reauth_flows[flow_id] = (entry_id, flow.get("handler") or "")
        self._update_episodes(datetime.now(UTC))

    # ------------------------------------------------------------------ check

    async def check(self, now: datetime | None = None) -> None:
        """Alert on problems past their grace period; resolve the ones that cleared.

        Does nothing during a settling window. An alert whose callback returns False
        or raises stays pending and is retried on the next check; a failed resolve
        is logged and not retried. Every alert attempted, delivered or not, is
        resolved once its entry recovers.

        Args:
            now: Current time (for tests); defaults to now in UTC
        """
        now = now or datetime.now(UTC)
        self._update_episodes(now)
        if self._settle_until is not None and now < self._settle_until:
            return

        # Snapshots: the awaits below let WebSocket events (which update _open) and
        # reset() (which replaces these dicts) run in between.
        for entry_id in list(self._open):
            current = self._open.get(entry_id)
            if current is None:  # Gone while an earlier alert was being sent
                continue
            problem = current
            if now - problem.since < self._grace_for(problem):
                continue
            previous = self._reported.get(entry_id)
            if previous is not None:
                if previous.kind == problem.kind:
                    self._kind_change.pop(entry_id, None)
                    continue
                pending = self._kind_change.get(entry_id)
                if pending is None or pending[0] != problem.kind:
                    self._kind_change[entry_id] = (problem.kind, now)
                    continue
                if now - pending[1] < KIND_CHANGE_HOLD:
                    continue
            alerted = self._alerted.get(entry_id)
            replaces = alerted if alerted is not None and alerted.kind != problem.kind else None
            try:
                delivered = await self.on_problem(problem, replaces)
            except Exception as e:
                logger.error(
                    f"Failed to alert on config entry {problem.title} ({problem.domain}): {e}",
                    exc_info=True,
                )
                delivered = False
            # Recorded even if the entry recovered during the await: the resolve pass
            # below then dismisses what was just sent.
            self._alerted[entry_id] = problem
            if delivered:
                self._reported[entry_id] = problem
                self._kind_change.pop(entry_id, None)
            else:
                logger.warning(
                    f"Alert for config entry {problem.title} ({problem.domain}) was not "
                    "delivered; retrying at the next check"
                )

        for entry_id in [e for e in self._alerted if e not in self._open]:
            resolved = self._alerted.pop(entry_id, None)
            if resolved is None:  # reset() ran during an earlier await
                continue
            problem = resolved
            self._reported.pop(entry_id, None)
            self._kind_change.pop(entry_id, None)
            logger.info(f"Config entry {problem.title} ({problem.domain}) recovered")
            try:
                await self.on_resolved(problem)
            except Exception as e:
                logger.error(
                    f"Failed to clear alert for config entry {problem.title} "
                    f"({problem.domain}): {e}",
                    exc_info=True,
                )

    # -------------------------------------------------------------- internals

    def _update_episodes(self, now: datetime) -> None:
        """Open, update and close episodes to match the current entries and flows."""
        not_loaded = {e for e, entry in self._entries.items() if entry.get("state") == "not_loaded"}
        self._not_loaded_since = {e: self._not_loaded_since.get(e, now) for e in not_loaded}
        found = self._find_problems(now)
        for entry_id, (kind, domain, title, reason) in found.items():
            episode = self._open.get(entry_id)
            problem = ConfigEntryProblem(
                entry_id=entry_id,
                domain=domain,
                title=title,
                kind=kind,
                reason=reason,
                since=episode.since if episode else now,
                is_cloud=kind != REAUTH and self._is_cloud(domain),
            )
            if episode is None:
                self._kind_change.pop(entry_id, None)
                detail = f": {reason}" if reason else ""
                logger.info(
                    f"Config entry {title} ({domain}) is {kind}{detail}; alerting if it "
                    f"lasts {self._grace_for(problem).total_seconds():.0f}s"
                )
            self._open[entry_id] = problem
        for entry_id in [e for e in self._open if e not in found]:
            del self._open[entry_id]

    def _find_problems(self, now: datetime) -> dict[str, tuple[str, str, str, str | None]]:
        """Current problem per entry as (kind, domain, title, reason); reauth wins."""
        found: dict[str, tuple[str, str, str, str | None]] = {}

        for entry_id, entry in self._entries.items():
            if not _is_active(entry):
                continue
            state = entry.get("state")
            domain = entry.get("domain") or ""
            title = entry.get("title") or domain
            if state in FAILED_STATES:
                found[entry_id] = (state, domain, title, entry.get("reason"))
            elif state in TRANSITIONAL_STATES and entry_id in self._open:
                if state == "not_loaded" and (
                    now - self._not_loaded_since[entry_id] >= NOT_LOADED_HOLD
                ):
                    continue  # Left unloaded: the episode ends
                # A retry, reload or startup in progress: keep the open episode as it was
                episode = self._open[entry_id]
                found[entry_id] = (episode.kind, domain, title, episode.reason)

        for entry_id, handler in self._reauth_flows.values():
            known = self._entries.get(entry_id)
            if known is not None and not _is_active(known):
                continue
            domain = (known or {}).get("domain") or handler
            title = (known or {}).get("title") or domain
            found[entry_id] = (REAUTH, domain, title, None)

        return {
            entry_id: problem
            for entry_id, problem in found.items()
            if not self._is_ignored(entry_id, problem[1])
        }

    def _is_ignored(self, entry_id: str, domain: str) -> bool:
        patterns = self.config.monitoring.config_entries.ignore
        return any(
            fnmatch.fnmatchcase(domain, pattern) or fnmatch.fnmatchcase(entry_id, pattern)
            for pattern in patterns
        )

    def _is_cloud(self, domain: str) -> bool:
        return self.is_cloud_domain is not None and self.is_cloud_domain(domain)

    def _grace_for(self, problem: ConfigEntryProblem) -> timedelta:
        seconds = self.config.monitoring.config_entries.grace_period_seconds
        cloud_grace = self.config.monitoring.cloud_handling.grace_period_seconds
        if problem.is_cloud and cloud_grace is not None:
            seconds = cloud_grace
        return timedelta(seconds=seconds)


def _is_snapshot(changes: list[dict[str, Any]]) -> bool:
    """A subscribe snapshot: every item has type None (an empty list is one too).

    Safe for the empty list: Home Assistant sends each change as a one-item list
    (``[{"type": change, ...}]``, see ``config_entries_subscribe`` and
    ``config_entries_flow_subscribe`` in homeassistant/components/config/
    config_entries.py), so only a snapshot of zero entries or flows is empty.
    """
    return all(change.get("type") is None for change in changes)


def _is_active(entry: dict[str, Any]) -> bool:
    """False for entries the user disabled or discoveries they chose to ignore."""
    return entry.get("disabled_by") is None and entry.get("source") != "ignore"
