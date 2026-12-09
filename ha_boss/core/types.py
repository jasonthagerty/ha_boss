"""Shared type definitions for HA Boss.

This module contains common data types used across multiple components
to avoid circular dependencies.
"""

from datetime import datetime
from typing import Any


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
    ):
        self.entity_id = entity_id
        self.issue_type = issue_type
        self.detected_at = detected_at
        self.details = details or {}
        self.is_cloud = is_cloud
        self.friendly_name = friendly_name
        self.integration_url = integration_url

    def __repr__(self) -> str:
        return (
            f"HealthIssue(entity_id={self.entity_id!r}, "
            f"issue_type={self.issue_type!r}, "
            f"detected_at={self.detected_at!r})"
        )
