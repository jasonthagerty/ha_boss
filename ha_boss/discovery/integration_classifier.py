"""Classify entities by their integration's IoT class (cloud vs local).

Builds an ``entity_id -> iot_class`` map by combining two WS-only Home Assistant
APIs:

* ``manifest/list``            -> integration ``domain -> iot_class``
* ``config/entity_registry/list`` -> ``entity_id -> platform`` (integration domain)

This lets HA Boss recognise internet-dependent (cloud) integrations — e.g.
PlayStation Network, Plex, Life360 — which flap ``unavailable`` based on
external availability that HA Boss cannot heal, and treat them more gently
(longer grace, no mobile push) instead of paging on every blip.

Degrades safely: if the refresh fails, the classifier simply reports every
entity as non-cloud, so callers fall back to default behaviour.
"""

import logging
from typing import Any
from urllib.parse import quote

from ha_boss.core.config import Config
from ha_boss.core.ha_client import HomeAssistantClient

logger = logging.getLogger(__name__)


class IntegrationClassifier:
    """Maps entities to their integration's IoT class and flags cloud entities."""

    def __init__(
        self,
        ha_client: HomeAssistantClient,
        config: Config,
    ) -> None:
        """Initialise the classifier.

        Args:
            ha_client: HA client used for the manifest / entity-registry WS calls.
            config: HA Boss configuration (reads ``monitoring.cloud_handling``).
        """
        self.ha_client = ha_client
        self.config = config

        # entity_id -> iot_class (e.g. "cloud_polling"); only populated entries kept
        self._entity_iot_class: dict[str, str] = {}
        # integration domain -> iot_class
        self._domain_iot_class: dict[str, str] = {}
        # entity_id -> (integration domain, config_entry_id or None)
        self._entity_integration: dict[str, tuple[str, str | None]] = {}
        # entity_id -> device_id (entities attached to a device only)
        self._entity_device: dict[str, str] = {}
        # device_id -> display name; config entry id -> title (for grouped alerts)
        self._device_names: dict[str, str] = {}
        self._entry_titles: dict[str, str] = {}
        self._names_warned: set[str] = set()  # lookups whose failure was warned about

    async def refresh(self) -> int:
        """Rebuild the entity→iot_class map from HA manifests + entity registry.

        The two calls are independent: if the manifest call fails, the last-known
        domain→iot_class map is reused (empty on the first refresh) and the
        entity→integration map, used for notification links, is still rebuilt.

        Returns:
            Number of entities with a resolved iot_class.

        Raises:
            Exception: Propagates entity-registry WS/transport errors so the caller
                can decide whether to continue without classification.
        """
        manifests: list[dict[str, Any]] | None
        try:
            manifests = await self.ha_client.get_integration_manifests()
        except Exception as e:
            manifests = None
            logger.warning(
                "Failed to fetch integration manifests; "
                f"keeping last-known iot_class values: {e}"
            )

        domain_iot: dict[str, str] = {}
        if manifests is not None:
            for manifest in manifests:
                domain = manifest.get("domain")
                iot_class = manifest.get("iot_class")
                if domain and iot_class:
                    domain_iot[domain] = iot_class
        else:
            domain_iot = dict(self._domain_iot_class)

        registry = await self.ha_client.get_entity_registry()
        entity_iot: dict[str, str] = {}
        entity_integration: dict[str, tuple[str, str | None]] = {}
        entity_device: dict[str, str] = {}
        for entry in registry:
            entity_id = entry.get("entity_id")
            platform = entry.get("platform")
            if entity_id and entry.get("device_id"):
                entity_device[entity_id] = entry["device_id"]
            if entity_id and platform:
                entity_integration[entity_id] = (platform, entry.get("config_entry_id"))
                iot_class = domain_iot.get(platform)
                if iot_class:
                    entity_iot[entity_id] = iot_class

        self._domain_iot_class = domain_iot
        self._entity_iot_class = entity_iot
        self._entity_integration = entity_integration
        self._entity_device = entity_device
        await self._refresh_names()

        cloud_classes = set(self.config.monitoring.cloud_handling.iot_classes)
        cloud_count = sum(1 for c in entity_iot.values() if c in cloud_classes)
        logger.info(
            f"Integration classifier: {len(entity_iot)} entities "
            f"classified across {len(domain_iot)} integrations ({cloud_count} cloud)"
        )

        return len(entity_iot)

    async def _refresh_names(self) -> None:
        """Refresh device names and config entry titles (best effort, keeps last-known)."""
        try:
            self._device_names = {
                d["id"]: d.get("name_by_user") or d.get("name") or d["id"]
                for d in await self.ha_client.get_device_registry()
                if d.get("id")
            }
            self._names_warned.discard("devices")
        except Exception as e:
            self._warn_names("devices", f"Failed to fetch the device registry: {e}")
        try:
            self._entry_titles = {
                e["entry_id"]: e.get("title") or e.get("domain") or e["entry_id"]
                for e in await self.ha_client.get_config_entries()
                if e.get("entry_id")
            }
            self._names_warned.discard("entries")
        except Exception as e:
            self._warn_names("entries", f"Failed to fetch config entries: {e}")

    def _warn_names(self, lookup: str, message: str) -> None:
        """Warn when a name lookup starts failing, then log at debug until it succeeds."""
        message += " (keeping the last-known names)"
        if lookup in self._names_warned:
            logger.debug(message)
        else:
            self._names_warned.add(lookup)
            logger.warning(message)

    def device_for(self, entity_id: str) -> tuple[str, str] | None:
        """Return (device_id, device name) for an entity attached to a device, else None."""
        device_id = self._entity_device.get(entity_id)
        if device_id is None:
            return None
        return device_id, self._device_names.get(device_id, device_id)

    def config_entry_for(self, entity_id: str) -> tuple[str, str] | None:
        """Return (config entry id, entry title) for an entity's config entry, else None."""
        integration = self._entity_integration.get(entity_id)
        if integration is None or integration[1] is None:
            return None
        entry_id = integration[1]
        return entry_id, self._entry_titles.get(entry_id, integration[0])

    def iot_class_for(self, entity_id: str) -> str | None:
        """Return the iot_class for an entity, or None if unknown."""
        return self._entity_iot_class.get(entity_id)

    def integration_url_for(self, entity_id: str) -> str | None:
        """Return a relative Home Assistant frontend URL for an entity's integration.

        Points at the integration page with the entity's config entry highlighted
        (``/config/integrations/integration/<domain>?config_entry=<entry_id>``), where
        the entry's ⋮ menu offers "Health". Independent of ``cloud_handling.enabled``.

        The domain comes from the entity registry's ``platform``, which matches the
        integration domain for virtually all integrations; if one ever differs, HA shows
        its "integration not found" page rather than the entry.

        Args:
            entity_id: Entity to look up.

        Returns:
            The URL, without the ``config_entry`` query when the entity has no config
            entry, or None when the entity's integration is unknown.
        """
        integration = self._entity_integration.get(entity_id)
        if integration is None:
            return None
        platform, config_entry_id = integration
        url = f"/config/integrations/integration/{quote(platform, safe='')}"
        if config_entry_id:
            url += f"?config_entry={quote(config_entry_id, safe='')}"
        return url

    def is_cloud_domain(self, domain: str) -> bool:
        """Whether an integration domain is a cloud (internet-dependent) one.

        Same rules as :meth:`is_cloud`, keyed by integration domain instead of entity.
        """
        if not self.config.monitoring.cloud_handling.enabled:
            return False
        iot_class = self._domain_iot_class.get(domain)
        return iot_class in set(self.config.monitoring.cloud_handling.iot_classes)

    def is_cloud(self, entity_id: str) -> bool:
        """Whether an entity belongs to a cloud (internet-dependent) integration.

        Returns False when cloud handling is disabled or the entity's iot_class is
        unknown / not in the configured cloud set.
        """
        if not self.config.monitoring.cloud_handling.enabled:
            return False
        iot_class = self._entity_iot_class.get(entity_id)
        return iot_class in set(self.config.monitoring.cloud_handling.iot_classes)
