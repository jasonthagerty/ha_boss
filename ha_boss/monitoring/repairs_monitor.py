"""Alerts for issues in Home Assistant's Repairs dashboard.

Integrations (and Home Assistant itself) raise *repair issues* for problems the user
has to act on: a setup that breaks in a coming release, a missing integration, a
device that needs attention. Home Assistant lists them under Settings -> Repairs but
doesn't push them anywhere.

``repairs/list_issues`` returns the active issues, with ``ignored`` set on those the
user chose to ignore. HA Boss lists them again when Home Assistant fires
``repairs_issue_registry_updated`` (the WebSocket client subscribes when the token
allows it), on every (re)connect, and at least every :data:`FULL_REFRESH`, so a refused
event subscription or a missed event costs a few minutes at most. Events only mark a
refresh as due; :meth:`RepairsMonitor.check`, run periodically, does the listing,
applies the grace period and calls the alert/resolve callbacks.

An issue is alerted once while it stays listed. Its alert is cleared, without a
recovery notification, once the user ignores the issue or it stops qualifying
(``min_severity``, ``ignore``), or once Home Assistant has stopped listing it for
:data:`RESOLVE_HOLD`. Most issues aren't stored across a Home Assistant restart: they
are listed again only once their integration raises them again, which can take a few
minutes after HA Boss reconnects.
"""

import fnmatch
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from ha_boss.core.config import Config
from ha_boss.core.types import REPAIR_SEVERITIES, RepairIssue

if TYPE_CHECKING:
    from ha_boss.core.ha_client import HomeAssistantClient

logger = logging.getLogger(__name__)

# The issues are listed again at least this often, events or not
FULL_REFRESH = timedelta(minutes=5)

# An alerted issue Home Assistant stopped listing is resolved only after this long:
# after a Home Assistant restart its integration may take a while to raise it again
RESOLVE_HOLD = timedelta(minutes=5)

# {name} placeholders in Home Assistant translation strings
_PLACEHOLDER = re.compile(r"\{(\w+)\}")

# on_issue(issue) returns True once the alert was delivered; False (or raising)
# keeps it pending, so the next check retries it.
IssueCallback = Callable[[RepairIssue], Awaitable[bool]]
ResolvedCallback = Callable[[RepairIssue], Awaitable[None]]


class RepairsMonitor:
    """Lists Home Assistant repair issues; alerts on the ones that stay listed."""

    def __init__(
        self,
        config: Config,
        ha_client: "HomeAssistantClient",
        on_issue: IssueCallback,
        on_resolved: ResolvedCallback,
    ) -> None:
        """Initialize the monitor.

        Args:
            config: HA Boss configuration (reads ``monitoring.repairs``)
            ha_client: Home Assistant client (lists issues, fetches their titles)
            on_issue: Called when a qualifying issue outlasts the grace period
            on_resolved: Called with an alerted issue once it no longer qualifies
                (removed, ignored, or filtered out by the configuration)
        """
        self.config = config
        self.ha_client = ha_client
        self.on_issue = on_issue
        self.on_resolved = on_resolved

        self._refresh_due = True
        self._last_refresh: datetime | None = None
        self._list_failed = False
        # (domain, issue_id) -> the qualifying issue as last listed
        self._open: dict[tuple[str, str], RepairIssue] = {}
        # Every issue in the last listing, qualifying or not (e.g. ignored)
        self._listed: set[tuple[str, str]] = set()
        # Alerted issue -> since when Home Assistant hasn't listed it
        self._missing_since: dict[tuple[str, str], datetime] = {}
        # (domain, issue_id) -> when HA Boss first listed it (grace starts here)
        self._first_seen: dict[tuple[str, str], datetime] = {}
        # Issues alerted on, delivered or not (cleared once resolved)
        self._alerted: dict[tuple[str, str], RepairIssue] = {}
        # Issues whose alert was delivered (no further attempts)
        self._reported: set[tuple[str, str]] = set()
        # Translation key -> title template, for the domains in _title_domains
        self._titles: dict[str, str] = {}
        self._title_domains: set[str] = set()
        # No alerting or resolving before this (see begin_settling_period)
        self._settle_until: datetime | None = None

    def request_refresh(self) -> None:
        """List the issues again at the next check (Home Assistant reported a change).

        Sync: safe to call from a WebSocket event handler.
        """
        self._refresh_due = True

    def begin_settling_period(self, seconds: int) -> None:
        """Hold off alerting and resolving for a while (e.g. after a reconnect).

        Home Assistant raises and withdraws issues while integrations start up. The
        issues are still listed meanwhile, so the grace period runs from when they
        were first seen.

        Args:
            seconds: Window length (0 = no window)
        """
        self._settle_until = datetime.now(UTC) + timedelta(seconds=seconds)
        self._refresh_due = True

    async def check(self, now: datetime | None = None) -> None:
        """List the issues if due; alert on those past the grace period, clear the rest.

        Args:
            now: Current time (for tests); defaults to now in UTC
        """
        now = now or datetime.now(UTC)
        if (
            self._refresh_due
            or self._last_refresh is None
            or now - self._last_refresh >= FULL_REFRESH
        ):
            await self._refresh(now)
        if self._settle_until is not None and now < self._settle_until:
            return

        grace = timedelta(seconds=self.config.monitoring.repairs.grace_period_seconds)
        for key, issue in list(self._open.items()):
            if key in self._reported or now - self._first_seen[key] < grace:
                continue
            try:
                delivered = await self.on_issue(issue)
            except Exception as e:
                logger.error(
                    f"Failed to alert on repair issue {issue.title} ({issue.domain}): {e}",
                    exc_info=True,
                )
                delivered = False
            self._alerted[key] = issue
            if delivered:
                self._reported.add(key)
            else:
                logger.warning(
                    f"Alert for repair issue {issue.title} ({issue.domain}) was not "
                    "delivered; retrying at the next check"
                )

        for key in list(self._missing_since):
            if key in self._open or key not in self._alerted:
                del self._missing_since[key]
        for key in [k for k in self._alerted if k not in self._open]:
            if key not in self._listed:
                missing_since = self._missing_since.setdefault(key, now)
                if now - missing_since < RESOLVE_HOLD:
                    continue
                del self._missing_since[key]
            resolved = self._alerted.pop(key)
            self._reported.discard(key)
            self._first_seen.pop(key, None)  # raised again later: a new grace period
            logger.info(f"Repair issue {resolved.title} ({resolved.domain}) cleared")
            try:
                await self.on_resolved(resolved)
            except Exception as e:
                logger.error(
                    f"Failed to clear alert for repair issue {resolved.title} "
                    f"({resolved.domain}): {e}",
                    exc_info=True,
                )

    # -------------------------------------------------------------- internals

    async def _refresh(self, now: datetime) -> None:
        """List the issues; on failure keep the last listing and retry next check."""
        # Cleared first: an event arriving during the awaits below marks it due again
        self._refresh_due = False
        try:
            listed = await self.ha_client.get_repair_issues()
        except Exception as e:
            self._refresh_due = True
            if not self._list_failed:
                logger.warning(f"Could not list Home Assistant repair issues: {e}")
            else:
                logger.debug(f"Could not list Home Assistant repair issues: {e}")
            self._list_failed = True
            return
        if self._list_failed:
            logger.info("Listing Home Assistant repair issues works again")
        self._list_failed = False
        self._last_refresh = now

        self._listed = {
            (item["domain"], item["issue_id"])
            for item in listed
            if item.get("domain") and item.get("issue_id")
        }
        qualifying = [item for item in listed if self._qualifies(item)]
        await self._load_titles({item["domain"] for item in qualifying})
        current = {}
        for item in qualifying:
            issue = self._to_issue(item)
            current[issue.key] = issue
            self._first_seen.setdefault(issue.key, now)
        # An alerted issue keeps its start until resolved: if it's back within
        # RESOLVE_HOLD, an undelivered alert is retried without a new grace period
        for key in [k for k in self._first_seen if k not in current and k not in self._alerted]:
            del self._first_seen[key]
        self._open = current

    def _qualifies(self, item: dict[str, Any]) -> bool:
        settings = self.config.monitoring.repairs
        domain = item.get("domain")
        issue_id = item.get("issue_id")
        about = item.get("issue_domain")
        severity = item.get("severity")
        if not domain or not issue_id or item.get("ignored"):
            return False
        if severity not in REPAIR_SEVERITIES or REPAIR_SEVERITIES.index(
            severity
        ) < REPAIR_SEVERITIES.index(settings.min_severity):
            return False
        names = [domain, issue_id] + ([about] if about else [])
        return not any(
            fnmatch.fnmatchcase(name, pattern) for pattern in settings.ignore for name in names
        )

    async def _load_titles(self, domains: set[str]) -> None:
        """Fetch title templates for domains not fetched yet (best effort)."""
        missing = sorted(domains - self._title_domains)
        if not missing:
            return
        try:
            resources = await self.ha_client.get_translations("issues", missing)
        except Exception as e:
            # Titles fall back to the translation key; retried at the next listing
            logger.debug(f"Could not fetch repair issue titles for {missing}: {e}")
            return
        self._titles.update({k: v for k, v in resources.items() if k.endswith(".title")})
        # A domain with no strings back (e.g. still loading after a Home Assistant
        # restart) is asked again at the next listing
        self._title_domains.update(
            d for d in missing if any(k.startswith(f"component.{d}.") for k in resources)
        )

    def _to_issue(self, item: dict[str, Any]) -> RepairIssue:
        domain = item["domain"]
        # As the Home Assistant frontend does: the issue ID when there's no key
        key = item.get("translation_key") or item["issue_id"]
        template = self._titles.get(f"component.{domain}.issues.{key}.title")
        if template:
            placeholders = item.get("translation_placeholders") or {}
            title = _PLACEHOLDER.sub(
                lambda m: str(placeholders.get(m.group(1), m.group(0))), template
            )
        else:
            title = str(key).replace("_", " ").capitalize()
        return RepairIssue(
            domain=domain,
            issue_id=item["issue_id"],
            severity=item["severity"],
            title=title,
            issue_domain=item.get("issue_domain") or None,
            created=_parse_time(item.get("created")),
            is_fixable=bool(item.get("is_fixable")),
            breaks_in_ha_version=item.get("breaks_in_ha_version"),
            learn_more_url=_web_url(item.get("learn_more_url")),
        )


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    # Home Assistant sends UTC offsets; a bare time is taken as UTC
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _web_url(value: Any) -> str | None:
    """The URL if it's http(s): it goes into a markdown link in the alert."""
    if isinstance(value, str) and value.startswith(("https://", "http://")):
        return value
    return None
