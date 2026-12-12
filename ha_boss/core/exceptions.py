"""Custom exceptions for HA Boss."""


class HABossError(Exception):
    """Base exception for all HA Boss errors."""

    pass


class ConfigurationError(HABossError):
    """Configuration validation or loading error."""

    pass


class HomeAssistantError(HABossError):
    """Base exception for Home Assistant related errors."""

    pass


class HomeAssistantConnectionError(HomeAssistantError):
    """Failed to connect to Home Assistant."""

    pass


class HomeAssistantAuthError(HomeAssistantError):
    """Home Assistant authentication failed."""

    pass


class HomeAssistantAPIError(HomeAssistantError):
    """Home Assistant API returned an error."""

    pass


class HomeAssistantNotReadyError(HomeAssistantError):
    """Home Assistant is reachable but not RUNNING yet (e.g. still starting)."""

    pass


class IntegrationDiscoveryError(HABossError):
    """Failed to discover integrations through all available methods."""

    pass


class DatabaseError(HABossError):
    """Database operation error."""

    pass
