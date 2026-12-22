"""Home Assistant API client wrapper."""

import asyncio
import logging
from typing import Any, cast

import aiohttp

from ha_boss.core.config import Config
from ha_boss.core.exceptions import (
    HomeAssistantAPIError,
    HomeAssistantAuthError,
    HomeAssistantConnectionError,
)

logger = logging.getLogger(__name__)


class HomeAssistantClient:
    """Client for interacting with Home Assistant REST API.

    Provides methods for common HA operations with built-in retry logic,
    error handling, and authentication.
    """

    def __init__(self, config: Config) -> None:
        """Initialize Home Assistant client.

        Args:
            config: HA Boss configuration (Home Assistant connection and REST settings)

        Raises:
            ConfigurationError: home_assistant.url or home_assistant.token is not set
        """
        self.base_url, self.token = config.home_assistant.require_connection()
        self.timeout = config.rest.timeout_seconds
        self.max_retries = config.rest.retry_attempts
        self.retry_base_delay = config.rest.retry_base_delay_seconds

        # Session will be created in async context
        self._session: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> "HomeAssistantClient":
        """Async context manager entry."""
        await self._ensure_session()
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """Async context manager exit."""
        await self.close()

    async def _ensure_session(self) -> None:
        """Ensure aiohttp session exists."""
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Content-Type": "application/json",
                },
                timeout=aiohttp.ClientTimeout(total=self.timeout),
            )

    async def close(self) -> None:
        """Close the aiohttp session."""
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    async def _request(
        self,
        method: str,
        endpoint: str,
        data: dict[str, Any] | None = None,
        retry: bool = True,
    ) -> Any:
        """Make HTTP request to Home Assistant API with retry logic.

        Args:
            method: HTTP method (GET, POST, etc.)
            endpoint: API endpoint path
            data: Optional JSON data for request body
            retry: Whether to retry on failure

        Returns:
            JSON response data

        Raises:
            HomeAssistantConnectionError: Connection failed
            HomeAssistantAuthError: Authentication failed (401)
            HomeAssistantAPIError: API returned error
        """
        await self._ensure_session()
        assert self._session is not None

        url = f"{self.base_url}{endpoint}"
        attempts = self.max_retries if retry else 1

        for attempt in range(1, attempts + 1):
            try:
                async with self._session.request(method, url, json=data) as response:
                    # Handle authentication errors
                    if response.status == 401:
                        raise HomeAssistantAuthError(
                            "Authentication failed. Check HA_TOKEN is valid."
                        )

                    # Handle not found
                    if response.status == 404:
                        raise HomeAssistantAPIError(f"API endpoint not found: {endpoint}")

                    # Raise for other HTTP errors
                    response.raise_for_status()

                    # Parse JSON response
                    if response.content_type == "application/json":
                        return await response.json()
                    else:
                        # Some endpoints return empty responses
                        return None

            except aiohttp.ClientError as e:
                # Connection errors
                if attempt < attempts:
                    delay = self.retry_base_delay * (2 ** (attempt - 1))
                    logger.warning(
                        f"Connection error (attempt {attempt}/{attempts}): {e}. "
                        f"Retrying in {delay}s..."
                    )
                    await asyncio.sleep(delay)
                else:
                    raise HomeAssistantConnectionError(
                        f"Failed to connect to Home Assistant at {self.base_url}: {e}"
                    ) from e

            except aiohttp.ClientResponseError as e:
                # HTTP errors (already handled 401 and 404 above)
                raise HomeAssistantAPIError(f"API request failed ({e.status}): {e.message}") from e

        # Should never reach here due to raises above
        raise HomeAssistantConnectionError("Request failed after all retries")

    async def check_connection(self) -> bool:
        """Check if connection to Home Assistant is working.

        Returns:
            True if connected and authenticated successfully

        Raises:
            HomeAssistantConnectionError: Cannot connect
            HomeAssistantAuthError: Invalid token
        """
        try:
            await self._request("GET", "/api/")
            return True
        except (HomeAssistantConnectionError, HomeAssistantAuthError):
            raise

    async def get_config(self) -> dict[str, Any]:
        """Get Home Assistant configuration.

        Returns:
            Configuration dictionary with version, location_name, etc.
        """
        return cast(dict[str, Any], await self._request("GET", "/api/config"))

    async def get_states(self) -> list[dict[str, Any]]:
        """Get all entity states.

        Returns:
            List of entity state dictionaries
        """
        return cast(list[dict[str, Any]], await self._request("GET", "/api/states"))

    async def get_automation_config(self, automation_id: str) -> dict[str, Any]:
        """Get an automation's full configuration by its config id.

        Automation state attributes do not include triggers/conditions/actions;
        this endpoint returns the stored configuration (modern plural keys:
        ``triggers``/``conditions``/``actions``).

        Args:
            automation_id: The automation's ``id`` attribute (config id, not entity_id)

        Returns:
            Full automation configuration dictionary
        """
        return cast(
            dict[str, Any],
            await self._request("GET", f"/api/config/automation/config/{automation_id}"),
        )

    async def get_script_config(self, object_id: str) -> dict[str, Any]:
        """Get a script's full configuration (including ``sequence``) by object id.

        Args:
            object_id: The script's object id (entity_id without the ``script.`` prefix)

        Returns:
            Full script configuration dictionary
        """
        return cast(
            dict[str, Any],
            await self._request("GET", f"/api/config/script/config/{object_id}"),
        )

    async def _ws_command(self, command: dict[str, Any]) -> Any:
        """Run a single WebSocket request/response command.

        Opens a short-lived authenticated WebSocket connection, sends one
        command, waits for the matching ``result`` message, and closes. Used for
        WS-only APIs that have no REST equivalent (manifests, entity registry).

        Args:
            command: Command payload WITHOUT the ``id`` field (added here).

        Returns:
            The ``result`` field of the response.

        Raises:
            HomeAssistantConnectionError: Connection/transport failure.
            HomeAssistantAuthError: Authentication rejected.
            HomeAssistantAPIError: HA returned ``success: false``.
        """
        ws_url = (
            self.base_url.replace("http://", "ws://").replace("https://", "wss://")
            + "/api/websocket"
        )
        await self._ensure_session()
        assert self._session is not None
        session = self._session

        async def _exchange() -> Any:
            async with session.ws_connect(ws_url) as ws:
                # Auth handshake
                auth_required = await ws.receive_json()
                if auth_required.get("type") != "auth_required":
                    raise HomeAssistantConnectionError(
                        f"Expected auth_required, got: {auth_required.get('type')}"
                    )
                await ws.send_json({"type": "auth", "access_token": self.token})
                auth_result = await ws.receive_json()
                if auth_result.get("type") == "auth_invalid":
                    raise HomeAssistantAuthError(
                        f"WebSocket auth failed: {auth_result.get('message')}"
                    )
                if auth_result.get("type") != "auth_ok":
                    raise HomeAssistantConnectionError(
                        f"Unexpected auth response: {auth_result.get('type')}"
                    )

                # Send the command and wait for the matching result
                msg_id = 1
                await ws.send_json({"id": msg_id, **command})
                while True:
                    response = await ws.receive_json()
                    if response.get("type") == "result" and response.get("id") == msg_id:
                        if not response.get("success", False):
                            raise HomeAssistantAPIError(
                                f"WS command {command.get('type')!r} failed: "
                                f"{response.get('error')}"
                            )
                        return response.get("result")

        try:
            return await asyncio.wait_for(_exchange(), timeout=self.timeout)
        except (HomeAssistantAuthError, HomeAssistantAPIError):
            raise
        except Exception as e:
            raise HomeAssistantConnectionError(
                f"WS command {command.get('type')!r} failed: {e}"
            ) from e

    async def get_integration_manifests(self) -> list[dict[str, Any]]:
        """Fetch all integration manifests (domain → iot_class, name, ...).

        Returns:
            List of manifest dicts, each with at least ``domain`` and ``iot_class``.
        """
        return cast(list[dict[str, Any]], await self._ws_command({"type": "manifest/list"}))

    async def get_entity_registry(self) -> list[dict[str, Any]]:
        """Fetch the entity registry (entity_id → platform/integration, ...).

        Returns:
            List of entity registry entries, each with ``entity_id`` and ``platform``.
        """
        return cast(
            list[dict[str, Any]],
            await self._ws_command({"type": "config/entity_registry/list"}),
        )

    async def get_device_registry(self) -> list[dict[str, Any]]:
        """Fetch the device registry (device id → name, ...).

        Returns:
            List of device registry entries, each with ``id``, ``name`` and
            ``name_by_user``.
        """
        return cast(
            list[dict[str, Any]],
            await self._ws_command({"type": "config/device_registry/list"}),
        )

    async def get_config_entries(self) -> list[dict[str, Any]]:
        """Fetch all config entries (entry id → domain, title, state, ...).

        Returns:
            List of config entries, each with ``entry_id``, ``domain`` and ``title``.
        """
        return cast(list[dict[str, Any]], await self._ws_command({"type": "config_entries/get"}))

    async def get_repair_issues(self) -> list[dict[str, Any]]:
        """Fetch the issues listed in Home Assistant's Repairs dashboard.

        Returns:
            Active issues, each with ``domain``, ``issue_id``, ``severity``,
            ``ignored``, ``translation_key``, ``translation_placeholders``, ...
        """
        result = await self._ws_command({"type": "repairs/list_issues"})
        return cast(list[dict[str, Any]], result["issues"])

    async def get_translations(
        self, category: str, integrations: list[str], language: str = "en"
    ) -> dict[str, str]:
        """Fetch frontend translation strings for some integrations.

        Args:
            category: Translation category (e.g. ``"issues"``)
            integrations: Integration domains
            language: Language code

        Returns:
            Flat key -> string map (e.g. ``component.hue.issues.<key>.title``)
        """
        result = await self._ws_command(
            {
                "type": "frontend/get_translations",
                "language": language,
                "category": category,
                "integration": integrations,
            }
        )
        return cast(dict[str, str], result["resources"])

    async def get_state(self, entity_id: str) -> dict[str, Any]:
        """Get state for specific entity.

        Args:
            entity_id: Entity ID (e.g., "sensor.temperature")

        Returns:
            Entity state dictionary

        Raises:
            HomeAssistantAPIError: Entity not found
        """
        return cast(dict[str, Any], await self._request("GET", f"/api/states/{entity_id}"))

    async def call_service(
        self,
        domain: str,
        service: str,
        service_data: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]] | None:
        """Call a Home Assistant service.

        Args:
            domain: Service domain (e.g., "persistent_notification", "input_datetime").
                HA Boss only targets notification domains and its own helpers; it does
                not change Home Assistant configuration or the entities it monitors.
            service: Service name (e.g., "create", "set_datetime")
            service_data: Optional service_call data

        Returns:
            Service call response (may be None for some services)

        Example:
            # Create notification
            await client.call_service(
                "persistent_notification",
                "create",
                {"title": "HA Boss", "message": "Hello!"}
            )
        """
        endpoint = f"/api/services/{domain}/{service}"
        return cast(
            list[dict[str, Any]] | None, await self._request("POST", endpoint, data=service_data)
        )

    async def get_services(self) -> list[dict[str, Any]]:
        """Get all available services.

        Returns:
            List of ``{"domain": ..., "services": {name: ...}}`` entries,
            one per service domain (the shape ``/api/services`` returns).
        """
        return cast(list[dict[str, Any]], await self._request("GET", "/api/services"))

    async def create_persistent_notification(
        self,
        message: str,
        title: str = "HA Boss",
        notification_id: str | None = None,
    ) -> None:
        """Create a persistent notification in Home Assistant UI.

        Args:
            message: Notification message
            title: Notification title (default: "HA Boss")
            notification_id: Optional notification ID (for updating/dismissing)
        """
        data: dict[str, Any] = {
            "message": message,
            "title": title,
        }
        if notification_id:
            data["notification_id"] = notification_id

        await self.call_service("persistent_notification", "create", data)


async def create_ha_client(config: Config) -> HomeAssistantClient:
    """Create and initialize Home Assistant client.

    Args:
        config: HA Boss configuration

    Returns:
        Initialized HA client

    Raises:
        HomeAssistantConnectionError: Cannot connect to HA
        HomeAssistantAuthError: Invalid token
        ConfigurationError: Home Assistant url or token is not set
    """
    client = HomeAssistantClient(config)

    # Verify connection
    try:
        await client.check_connection()
        logger.info(f"Successfully connected to Home Assistant at {client.base_url}")
    except Exception:
        await client.close()
        raise

    return client
