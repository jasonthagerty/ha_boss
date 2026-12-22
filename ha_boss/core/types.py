"""Shared type definitions for HA Boss.

This module contains common data types used across multiple components
to avoid circular dependencies.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import quote

# ConfigEntryProblem.kind for an entry whose credentials need renewing
REAUTH = "reauth"
# ConfigEntryProblem kinds alerted at ERROR severity (the rest are WARNING)
ERROR_KINDS = frozenset({REAUTH, "setup_error", "migration_error"})
# Home Assistant repair issue severities, least to most severe
REPAIR_SEVERITIES = ("warning", "error", "critical")
# Relative HA frontend URL of the Repairs dashboard
REPAIRS_URL = "/config/repairs"


# What can reference an entity (HealthIssue.used_by), in the order alerts list them
ENTITY_USER_KINDS = ("automation", "script", "scene")


@dataclass(frozen=True)
class EntityUser:
    """An automation, script or scene that references an entity.

    Attributes:
        kind: One of :data:`ENTITY_USER_KINDS`
        entity_id: Its entity ID (e.g. ``automation.porch_at_dusk``)
        name: Its friendly name
    """

    kind: str
    entity_id: str
    name: str

    @property
    def label(self) -> str:
        """How alerts name it: "Porch at dusk", "Goodnight (script)"."""
        return self.name if self.kind == "automation" else f"{self.name} ({self.kind})"


class HealthIssue:
    """Represents a detected health issue with an entity.

    Args:
        entity_id: The entity that has the issue
        issue_type: Type of issue (e.g., "unavailable", "stale", "unknown")
        detected_at: When the issue was first detected
        details: Optional additional context about the issue
        is_cloud: Whether the entity belongs to a cloud (internet-dependent)
            integration; used to route notifications more gently.
        friendly_name: Optional human-friendly entity name.
        integration_url: Optional relative HA frontend URL of the entity's
            integration (config entry highlighted), linked from notifications.
        device_id: Optional device the entity belongs to (alert grouping).
        device_name: Optional display name of that device.
        config_entry_id: Optional config entry the entity belongs to (alert grouping).
        integration_title: Optional title of that config entry.
        used_by: The automations, scripts and scenes that reference the entity.
    """

    def __init__(
        self,
        entity_id: str,
        issue_type: str,
        detected_at: datetime,
        details: dict[str, Any] | None = None,
        is_cloud: bool = False,
        friendly_name: str | None = None,
        integration_url: str | None = None,
        device_id: str | None = None,
        device_name: str | None = None,
        config_entry_id: str | None = None,
        integration_title: str | None = None,
        used_by: tuple[EntityUser, ...] = (),
    ):
        self.entity_id = entity_id
        self.issue_type = issue_type
        self.detected_at = detected_at
        self.details = details or {}
        self.is_cloud = is_cloud
        self.friendly_name = friendly_name
        self.integration_url = integration_url
        self.device_id = device_id
        self.device_name = device_name
        self.config_entry_id = config_entry_id
        self.integration_title = integration_title
        self.used_by = used_by

    def __repr__(self) -> str:
        return (
            f"HealthIssue(entity_id={self.entity_id!r}, "
            f"issue_type={self.issue_type!r}, "
            f"detected_at={self.detected_at!r})"
        )


@dataclass(frozen=True)
class ConfigEntryProblem:
    """A Home Assistant config entry (integration) that failed or needs re-authentication.

    Attributes:
        entry_id: Config entry ID
        domain: Integration domain (e.g. ``"hue"``)
        title: Config entry title shown in Home Assistant
        kind: :data:`REAUTH`, or the failed config entry state (``setup_error``,
            ``setup_retry``, ``migration_error``, ``failed_unload``)
        reason: Home Assistant's reason for the failure, if it gave one
        since: When HA Boss first saw the entry in trouble (this episode)
        is_cloud: Setup failure of a cloud (internet-dependent) integration; never
            True for reauth, which the user can always fix
    """

    entry_id: str
    domain: str
    title: str
    kind: str
    reason: str | None
    since: datetime
    is_cloud: bool = False

    @property
    def integration_url(self) -> str:
        """Relative HA frontend URL of the integration page with this entry highlighted."""
        return (
            f"/config/integrations/integration/{quote(self.domain, safe='')}"
            f"?config_entry={quote(self.entry_id, safe='')}"
        )


@dataclass(frozen=True)
class RepairIssue:
    """An issue listed in Home Assistant's Repairs dashboard.

    Attributes:
        domain: Integration that raised it (e.g. ``"homeassistant"``)
        issue_id: Its ID, unique per domain
        severity: One of :data:`REPAIR_SEVERITIES`
        title: Its title as Home Assistant shows it (English)
        issue_domain: Integration the issue is about, when not the one that raised it
        created: When Home Assistant raised it, if known
        is_fixable: Whether Home Assistant offers a fix for it in the Repairs dashboard
        breaks_in_ha_version: Home Assistant version in which it starts breaking things
        learn_more_url: Link to more details, if the integration gave one
    """

    domain: str
    issue_id: str
    severity: str
    title: str
    issue_domain: str | None = None
    created: datetime | None = None
    is_fixable: bool = False
    breaks_in_ha_version: str | None = None
    learn_more_url: str | None = None

    @property
    def key(self) -> tuple[str, str]:
        """(domain, issue_id): what identifies the issue in Home Assistant."""
        return (self.domain, self.issue_id)
