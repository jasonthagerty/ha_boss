"""Configuration management with Pydantic."""

import fnmatch
import logging
import os
from pathlib import Path
from typing import Any, ClassVar, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from ha_boss.core.exceptions import ConfigurationError

logger = logging.getLogger(__name__)

# Dotted paths of removed config keys already warned about in this process.
_warned_removed_keys: set[str] = set()


class RemovedKeysMixin:
    """Let existing config files keep loading after a setting is removed.

    A config model maps the keys of its removed settings to a short reason (may be
    empty) in ``REMOVED_KEYS`` and gives its location in the config file in
    ``CONFIG_PATH``. A removed key is dropped before validation and logged once per
    process as deprecated, with its reason. Any other unknown
    key is still rejected by models that forbid extras, so typos are still caught.
    """

    CONFIG_PATH: ClassVar[str] = ""
    REMOVED_KEYS: ClassVar[dict[str, str]] = {}

    @model_validator(mode="before")
    @classmethod
    def drop_removed_keys(cls, data: Any) -> Any:
        """Drop removed keys from the raw input, warning once per key."""
        if not isinstance(data, dict):
            return data
        removed = sorted(key for key in data if key in cls.REMOVED_KEYS)
        if not removed:
            return data
        for key in removed:
            path = f"{cls.CONFIG_PATH}.{key}" if cls.CONFIG_PATH else key
            if path not in _warned_removed_keys:
                _warned_removed_keys.add(path)
                reason = cls.REMOVED_KEYS[key]
                logger.warning(
                    "Config key %s is deprecated and ignored%s. You can delete it from your config.",
                    path,
                    f" ({reason})" if reason else "",
                )
        return {k: v for k, v in data.items() if k not in cls.REMOVED_KEYS}


class ConfigSection(BaseModel):
    """Base for the sections of ``Config`` (``monitoring``, ``database``, ...).

    Sections are plain models, not ``BaseSettings``: a ``BaseSettings`` section reads
    bare environment variables named after its fields, so ``$PATH`` became
    ``database.path`` and ``LEVEL`` became ``logging.level``. Environment overrides
    come only through ``Config`` (``SECTION__FIELD``, e.g. ``DATABASE__PATH``) and
    ``${VAR}`` placeholders in config.yaml. Unknown keys are rejected so typos are caught.
    """

    model_config = ConfigDict(extra="forbid", validate_default=True)


def _is_set(value: Any) -> bool:
    """Whether a config value is set: non-empty and not an unresolved ``${VAR}`` placeholder."""
    if not value:
        return False
    return not (isinstance(value, str) and value.startswith("${") and value.endswith("}"))


class HomeAssistantConfig(ConfigSection):
    """Connection to the Home Assistant instance HA Boss monitors."""

    url: str | None = Field(None, description="Home Assistant URL")
    token: str | None = Field(None, description="Long-lived access token")

    @model_validator(mode="before")
    @classmethod
    def _accept_single_legacy_instance(cls, data: Any) -> Any:
        """Read url/token from the removed ``instances`` list when it has one entry.

        Multi-instance support was removed. A config with a single instance still
        loads (with a deprecation warning); several instances, or instances alongside
        url/token, fail validation.
        """
        if not isinstance(data, dict) or "instances" not in data:
            return data
        data = dict(data)
        instances = data.pop("instances")
        path = "home_assistant.instances"
        if not instances:
            if path not in _warned_removed_keys:
                _warned_removed_keys.add(path)
                logger.warning(
                    "Config key %s is deprecated and ignored. You can delete it from your "
                    "config.",
                    path,
                )
            return data
        if not isinstance(instances, list):
            raise ValueError(f"{path} must be a list")
        if len(instances) > 1:
            raise ValueError(
                f"{path} lists {len(instances)} Home Assistant instances, but "
                "multi-instance support was removed. Run one HA Boss container per Home "
                "Assistant, each configured with home_assistant.url and home_assistant.token."
            )
        entry = instances[0]
        if not isinstance(entry, dict):
            raise ValueError(f"{path}[0] must be a mapping with url and token")
        missing = [key for key in ("url", "token") if key not in entry]
        if missing:
            raise ValueError(f"{path}[0] must have url and token (missing: {', '.join(missing)})")
        if _is_set(data.get("url")) or _is_set(data.get("token")):
            raise ValueError(
                f"Both home_assistant.url/token and {path} are set (url/token may come from "
                "the HOME_ASSISTANT__URL / HOME_ASSISTANT__TOKEN environment variables). "
                f"{path} is deprecated: keep url and token and delete instances."
            )
        if path not in _warned_removed_keys:
            _warned_removed_keys.add(path)
            ignored = sorted(key for key in entry if key not in ("url", "token"))
            logger.warning(
                "Config key %s is deprecated: HA Boss monitors a single Home Assistant. "
                "Using its url and token; move them to home_assistant.url and "
                "home_assistant.token and delete instances.%s",
                path,
                f" Ignored: {', '.join(ignored)}." if ignored else "",
            )
        data["url"] = entry["url"]
        data["token"] = entry["token"]
        return data

    @field_validator("url", "token", mode="after")
    @classmethod
    def _unset_placeholders(cls, value: str | None) -> str | None:
        """Treat empty values and unresolved ``${VAR}`` placeholders as unset."""
        return value if _is_set(value) else None

    @field_validator("url", mode="after")
    @classmethod
    def _strip_trailing_slash(cls, value: str | None) -> str | None:
        """Drop a trailing slash so API paths can be appended."""
        return value.rstrip("/") if value else value

    def require_connection(self) -> tuple[str, str]:
        """Return the Home Assistant URL and token.

        Returns:
            (url, token)

        Raises:
            ConfigurationError: url or token is not set
        """
        if not self.url or not self.token:
            raise ConfigurationError(
                "Home Assistant connection is not configured: set home_assistant.url and "
                "home_assistant.token (e.g. via the HA_URL and HA_TOKEN environment variables)"
            )
        return self.url, self.token


class AutoDiscoveryConfig(ConfigSection):
    """Auto-discovery configuration for finding entities in automations/scenes/scripts."""

    enabled: bool = Field(
        default=True,
        description="Enable auto-discovery of entities from automations/scenes/scripts",
    )
    skip_disabled_automations: bool = Field(
        default=True,
        description="Skip disabled automations during discovery",
    )
    include_scenes: bool = Field(
        default=True,
        description="Include entities from scenes",
    )
    include_scripts: bool = Field(
        default=True,
        description="Include entities from scripts",
    )
    refresh_interval_seconds: int = Field(
        default=3600,
        description="Periodic discovery refresh interval (0 = disabled)",
        ge=0,
    )
    refresh_on_automation_reload: bool = Field(
        default=True,
        description="Trigger discovery refresh when automations reload",
    )
    refresh_on_scene_reload: bool = Field(
        default=True,
        description="Trigger discovery refresh when scenes reload",
    )
    refresh_on_script_reload: bool = Field(
        default=True,
        description="Trigger discovery refresh when scripts reload",
    )


class EntityOverride(BaseModel):
    """Per-entity configuration override."""

    grace_period_seconds: int | None = Field(
        None,
        description="Override grace period for this specific entity",
        ge=0,
    )


class CloudHandlingConfig(ConfigSection):
    """Handling for internet-dependent (cloud) integrations.

    Cloud integrations (HA manifest ``iot_class`` of ``cloud_polling`` /
    ``cloud_push``) flap ``unavailable`` based on external availability that HA
    Boss cannot heal, so alerting on them — especially via mobile push — is
    noisy. When enabled, entities belonging to a cloud integration get a longer
    grace period and (optionally) no mobile push; they still alert via HA/CLI.
    """

    enabled: bool = Field(
        default=True,
        description="Enable gentler handling of cloud (internet-dependent) integrations",
    )
    iot_classes: list[str] = Field(
        default_factory=lambda: ["cloud_polling", "cloud_push"],
        description="HA manifest iot_class values treated as 'cloud' / internet-dependent",
    )
    suppress_mobile_push: bool = Field(
        default=True,
        description="Do not send mobile push for cloud-entity issues (HA/CLI only)",
    )
    grace_period_seconds: int | None = Field(
        default=900,
        description=(
            "Grace period for cloud entities before reporting (None = use the default "
            "monitoring grace_period_seconds)"
        ),
        ge=0,
    )


class ActionVerificationConfig(ConfigSection):
    """Configuration for action (service-call) verification.

    When enabled, HA Boss observes state-changing service calls and checks that
    the target entity reaches the expected state within ``delay_seconds``.  If
    the entity did NOT reach the expected state a WARNING notification is sent.
    """

    enabled: bool = Field(
        default=False,
        description="Enable action verification (check that service calls take effect)",
    )
    delay_seconds: int = Field(
        default=30,
        description="Seconds to wait before checking whether the action took effect",
        gt=0,
    )


class ConfigEntryMonitoringConfig(ConfigSection):
    """Alerts for Home Assistant integrations (config entries) that fail or need reauth.

    Watches every config entry, not only those behind auto-discovered entities: a
    failed integration or expired credentials is worth knowing about either way.
    Disabled entries and ignored discoveries are never flagged.
    """

    enabled: bool = Field(
        default=True,
        description="Alert when a config entry fails to set up or needs re-authentication",
    )
    grace_period_seconds: int = Field(
        default=300,
        description=(
            "How long a config entry must stay failed (or in reauth) before alerting. "
            "Cloud integrations use cloud_handling.grace_period_seconds instead, when set"
        ),
        ge=0,
    )
    ignore: list[str] = Field(
        default_factory=list,
        description="Integration domains or config entry IDs never to alert on (fnmatch)",
    )


class RepairsMonitoringConfig(ConfigSection):
    """Alerts for issues in Home Assistant's Repairs dashboard (Settings -> Repairs)."""

    enabled: bool = Field(
        default=True,
        description="Alert when Home Assistant lists a repair issue",
    )
    min_severity: Literal["warning", "error", "critical"] = Field(
        default="error",
        description=(
            "Least severe repair issue to alert on. Most warnings are deprecation "
            "notices; set 'warning' to be alerted on those too"
        ),
    )
    grace_period_seconds: int = Field(
        default=300,
        description="How long a repair issue must stay listed before alerting",
        ge=0,
    )
    ignore: list[str] = Field(
        default_factory=list,
        description="Integration domains or repair issue IDs never to alert on (fnmatch)",
    )


class MonitoringConfig(RemovedKeysMixin, ConfigSection):
    """Entity monitoring configuration."""

    CONFIG_PATH: ClassVar[str] = "monitoring"
    REMOVED_KEYS: ClassVar[dict[str, str]] = {
        "health_check_interval_seconds": "had no effect",
        "out_of_scope_audit": (
            "the out-of-scope audit was superseded by Home Assistant's per-integration "
            "Health view"
        ),
    }

    include: list[str] = Field(
        default_factory=list,
        description=(
            "Entity patterns to ADD to auto-discovered entities (matched against all "
            "current HA entities on every discovery refresh). With auto-discovery off, "
            "where every entity is monitored, a non-empty include instead limits "
            "monitoring to matching entities. exclude always wins."
        ),
    )
    exclude: list[str] = Field(
        default_factory=lambda: [
            "sensor.time*",
            "sensor.date*",
            "sensor.uptime*",
            "sun.sun",
        ],
        description="Entity patterns to exclude from monitoring (wins over include)",
    )
    unavailable_ok: list[str] = Field(
        default_factory=list,
        description=(
            "Entity patterns for which the 'unavailable' state is expected/normal "
            "(e.g. a TV or media player that reports unavailable when powered off). "
            "Matching entities are not flagged as unavailable, unknown, or stale by the "
            "health monitor, and a turn_off that leaves them unavailable is treated as "
            "success by the action verifier."
        ),
    )
    unknown_ok_domains: list[str] = Field(
        default_factory=lambda: [
            "button",
            "input_button",
            "scene",
            "event",
            "notify",
            "conversation",
            "tts",
            "stt",
            "wake_word",
            "ai_task",
        ],
        description=(
            "Entity domains whose normal state is 'unknown'. Their state is the "
            "timestamp of the last press/activation/use, so it stays 'unknown' until "
            "first used. An 'unknown' entity in these domains is not an issue; "
            "'unavailable' still is."
        ),
    )

    @field_validator("unknown_ok_domains", mode="after")
    @classmethod
    def _lowercase_unknown_ok_domains(cls, domains: list[str]) -> list[str]:
        """Entity IDs are lowercase, so normalise configured domains to match."""
        return [d.strip().lower() for d in domains]

    grace_period_seconds: int = Field(
        default=300,
        description="Default grace period before entity considered unavailable",
        ge=0,
    )
    stale_threshold_seconds: int = Field(
        default=3600,
        description="Seconds without a state change before a stale_entities match is stale",
        ge=0,
    )
    stale_entities: list[str] = Field(
        default_factory=list,
        description=(
            "Entity patterns to check for staleness (no state change within "
            "stale_threshold_seconds). Empty = stale detection off. Home Assistant only "
            "updates last_updated when the state changes, so a light left on or an idle "
            "scene looks 'stale' — list only entities expected to change regularly "
            "(e.g. a sensor that reports every few minutes)."
        ),
    )
    snapshot_interval_seconds: int = Field(
        default=300,
        description="REST API snapshot interval for validation",
        ge=60,
    )
    reconnect_settle_seconds: int = Field(
        default=120,
        description=(
            "Suppress issue reporting for this long after each WebSocket connect, "
            "including the first one at startup. "
            "A Home Assistant restart briefly blanks every entity; without a settling "
            "window that reads as a house-wide outage and alerts on everything "
            "(0 disables)"
        ),
        ge=0,
    )
    # Auto-discovery configuration
    auto_discovery: AutoDiscoveryConfig = Field(
        default_factory=AutoDiscoveryConfig,
        description="Auto-discovery configuration",
    )

    # Action verification configuration
    action_verification: ActionVerificationConfig = Field(
        default_factory=ActionVerificationConfig,
        description="Verify that service calls produce the expected entity state",
    )

    # Integration (config entry) failure / reauth alerts
    config_entries: ConfigEntryMonitoringConfig = Field(
        default_factory=ConfigEntryMonitoringConfig,
        description="Alerts for failed integrations (config entries) and reauth requests",
    )
    # Home Assistant Repairs dashboard alerts
    repairs: RepairsMonitoringConfig = Field(
        default_factory=RepairsMonitoringConfig,
        description="Alerts for issues in Home Assistant's Repairs dashboard",
    )
    # Cloud (internet-dependent) integration handling
    cloud_handling: CloudHandlingConfig = Field(
        default_factory=CloudHandlingConfig,
        description="Gentler handling of cloud/internet-dependent integrations",
    )

    # Per-entity overrides
    entity_overrides: dict[str, EntityOverride] = Field(
        default_factory=dict,
        description="Per-entity configuration overrides",
    )

    def get_entity_grace_period(self, entity_id: str, is_cloud: bool = False) -> int:
        """Get grace period for entity, checking overrides first.

        Precedence: explicit per-entity override > cloud grace (when ``is_cloud``
        and cloud handling enabled with a configured cloud grace) > default.

        Args:
            entity_id: Entity to get grace period for
            is_cloud: Whether the entity belongs to a cloud integration

        Returns:
            Grace period in seconds
        """
        override = self.entity_overrides.get(entity_id)
        if override and override.grace_period_seconds is not None:
            return override.grace_period_seconds
        if (
            is_cloud
            and self.cloud_handling.enabled
            and self.cloud_handling.grace_period_seconds is not None
        ):
            return self.cloud_handling.grace_period_seconds
        return self.grace_period_seconds

    def is_unavailable_expected(self, entity_id: str) -> bool:
        """Check if 'unavailable' is an expected/normal state for an entity.

        Used to suppress false-positive alerts for devices that report
        ``unavailable`` (or ``unknown``) when they are simply powered off (e.g. TVs).

        Args:
            entity_id: Entity to check against the ``unavailable_ok`` patterns.

        Returns:
            True if the entity matches any ``unavailable_ok`` pattern.
        """
        return any(fnmatch.fnmatch(entity_id, pattern) for pattern in self.unavailable_ok)

    def is_unknown_expected(self, entity_id: str) -> bool:
        """Check if 'unknown' is a normal state for an entity's domain.

        Args:
            entity_id: Entity whose domain is checked against ``unknown_ok_domains``.

        Returns:
            True if the entity's domain is in ``unknown_ok_domains``.
        """
        return entity_id.partition(".")[0] in self.unknown_ok_domains

    def is_stale_check_enabled(self, entity_id: str) -> bool:
        """Check if an entity is opted in to stale detection.

        Args:
            entity_id: Entity to check against the ``stale_entities`` patterns.

        Returns:
            True if the entity matches any ``stale_entities`` pattern.
        """
        return any(fnmatch.fnmatch(entity_id, pattern) for pattern in self.stale_entities)


class AlertGroupingConfig(ConfigSection):
    """Grouping of entity alerts by device and integration."""

    enabled: bool = Field(
        default=True,
        description=(
            "One alert per device for its unhealthy entities, rolled up to one alert per "
            "integration (config entry) when several of its devices are unhealthy"
        ),
    )
    integration_min_devices: int = Field(
        default=3,
        description=(
            "Roll a config entry's alerts up into one once this many of its devices (or "
            "device-less entities) are unhealthy at the same time"
        ),
        ge=2,
    )


class NotificationsConfig(RemovedKeysMixin, ConfigSection):
    """Notification configuration."""

    CONFIG_PATH: ClassVar[str] = "notifications"
    REMOVED_KEYS: ClassVar[dict[str, str]] = {"ha_service": "had no effect"}

    on_issue_detected: bool = Field(
        default=True,
        description="Notify when a monitored entity goes unavailable, unknown, or stale",
    )
    mobile_push_services: list[str] = Field(
        default_factory=list,
        description=(
            "notify services (e.g. 'notify.mobile_app_your_phone') to also send mobile "
            "push alerts to; empty = mobile push disabled. May be supplied via a "
            "${ENV_VAR} placeholder so the value can live in .env"
        ),
    )
    grouping: AlertGroupingConfig = Field(
        default_factory=AlertGroupingConfig,
        description="Group entity alerts by device and integration",
    )

    @field_validator("mobile_push_services", mode="after")
    @classmethod
    def _drop_unset_push_services(cls, services: list[str]) -> list[str]:
        """Drop empty and unsubstituted ``${ENV_VAR}`` placeholder entries.

        Lets the config template carry ``${HABOSS_MOBILE_PUSH_SERVICE}``; when the
        env var is unset (placeholder left intact) or empty, the entry is removed,
        leaving mobile push disabled instead of calling a bogus ``notify.`` service.
        """
        return [s for s in services if s and not (s.startswith("${") and s.endswith("}"))]


class LoggingConfig(ConfigSection):
    """Logging configuration."""

    level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = Field(
        default="INFO",
        description="Log level",
    )
    format: Literal["json", "text"] = Field(
        default="text",
        description="Log format",
    )
    file: Path = Field(
        default=Path("/data/ha_boss.log"),
        description="Log file path",
    )
    max_size_mb: int = Field(
        default=10,
        description="Max log file size in MB",
        ge=1,
    )
    backup_count: int = Field(
        default=5,
        description="Number of backup log files to keep",
        ge=0,
    )


class DatabaseConfig(RemovedKeysMixin, ConfigSection):
    """Database configuration."""

    CONFIG_PATH: ClassVar[str] = "database"
    REMOVED_KEYS: ClassVar[dict[str, str]] = {"echo": "had no effect"}

    path: Path = Field(
        default=Path("/data/ha_boss.db"),
        description="SQLite database path",
    )
    retention_days: int = Field(
        default=30,
        description="History retention in days",
        ge=1,
    )


class WebSocketConfig(RemovedKeysMixin, ConfigSection):
    """WebSocket client configuration."""

    CONFIG_PATH: ClassVar[str] = "websocket"
    REMOVED_KEYS: ClassVar[dict[str, str]] = {
        "heartbeat_interval_seconds": "had no effect",
        "reconnect_delay_seconds": "had no effect",
        "timeout_seconds": "had no effect",
    }

    max_reconnect_delay_seconds: int = Field(
        default=300,
        description="Maximum delay between reconnect attempts (exponential backoff cap)",
        ge=5,
    )
    reconnect_notify_after_seconds: int = Field(
        default=1800,
        description=(
            "Fire the on_connect_lost notification callback after being disconnected "
            "for this many seconds (default: 30 minutes)"
        ),
        ge=60,
    )
    event_staleness_seconds: int = Field(
        default=900,
        description=(
            "Force a reconnect when no WebSocket message has arrived for this many "
            "seconds and a liveness ping goes unanswered. Catches a half-open socket "
            "that still looks connected but delivers nothing (0 disables the watchdog)"
        ),
        ge=0,
    )
    staleness_probe_timeout_seconds: int = Field(
        default=15,
        description=(
            "How long to wait for a reply to the liveness ping before declaring the "
            "event stream dead"
        ),
        ge=1,
    )


class RESTConfig(ConfigSection):
    """REST API client configuration."""

    timeout_seconds: int = Field(
        default=10,
        description="Request timeout",
        ge=1,
    )
    retry_attempts: int = Field(
        default=3,
        description="Retry attempts for failed requests",
        ge=0,
    )
    retry_base_delay_seconds: float = Field(
        default=1.0,
        description="Base delay for exponential backoff",
        ge=0.1,
    )


class HeartbeatConfig(ConfigSection):
    """Dead-man's-switch heartbeat configuration.

    When enabled, HA Boss periodically stamps an ``input_datetime`` helper in
    Home Assistant. A Home Assistant automation alerts when the stamp goes
    stale, so HA itself watches the watchdog — catching a dead container,
    crash loop, or hung process that HA Boss cannot report on its own.
    """

    enabled: bool = Field(
        default=False,
        description="Send a periodic heartbeat timestamp to Home Assistant",
    )
    entity_id: str = Field(
        default="input_datetime.ha_boss_heartbeat",
        description="input_datetime helper to stamp with each heartbeat",
    )
    interval_seconds: int = Field(
        default=300,
        description="Seconds between heartbeats",
        ge=30,
    )
    require_websocket: bool = Field(
        default=True,
        description=(
            "Only beat while the WebSocket event stream is live. The heartbeat is "
            "sent over REST, so without this it keeps beating happily while HA Boss "
            "is blind — reporting healthy is worse than reporting nothing"
        ),
    )


class SelfTestConfig(ConfigSection):
    """Deep self-test configuration.

    The deep self-test validates HA Boss end-to-end against the live instance:
    WebSocket connectivity, REST reachability, discovery integrity (each source
    that found objects must also have extracted entity references), monitored-set
    sanity, and the notification pipeline. It runs at startup, whenever the
    Home Assistant version changes (i.e. after an HA update), and on demand when
    an ``input_boolean`` request helper in HA is turned on. The verdict is
    written to an ``input_text`` helper so HA-side automations can alert on a
    failed or stale result.
    """

    enabled: bool = Field(
        default=False,
        description="Enable the deep self-test (startup, HA version change, on demand)",
    )
    request_entity_id: str = Field(
        default="input_boolean.ha_boss_selftest_request",
        description="input_boolean watched for on-demand self-test requests",
    )
    result_entity_id: str = Field(
        default="input_text.ha_boss_selftest_result",
        description="input_text helper the self-test verdict is written to",
    )
    version_poll_interval_seconds: int = Field(
        default=3600,
        description=(
            "How often to poll the Home Assistant version over REST to detect an "
            "update. Version detection must not depend on the WebSocket reconnect "
            "hook — if the WebSocket is what broke, that hook never fires "
            "(0 disables polling)"
        ),
        ge=0,
    )


class Config(BaseSettings):
    """Main HA Boss configuration."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_nested_delimiter="__",
        case_sensitive=False,
        extra="ignore",  # Ignore unknown environment variables
    )

    home_assistant: HomeAssistantConfig
    monitoring: MonitoringConfig = Field(default_factory=MonitoringConfig)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    websocket: WebSocketConfig = Field(default_factory=WebSocketConfig)
    rest: RESTConfig = Field(default_factory=RESTConfig)
    heartbeat: HeartbeatConfig = Field(default_factory=HeartbeatConfig)
    self_test: SelfTestConfig = Field(default_factory=SelfTestConfig)

    mode: Literal["production", "dry_run", "testing"] = Field(
        default="production",
        description="Operational mode",
    )

    @property
    def is_dry_run(self) -> bool:
        """Check if running in dry-run mode."""
        return self.mode == "dry_run"


def resolve_config_path(config_path: Path | str | None = None) -> Path:
    """Return the config file to load: --config, else CONFIG_PATH, else the search paths.

    Args:
        config_path: Explicit path (e.g. from --config); wins when given.

    Returns:
        Path of the config file to load (not checked for existence when explicit).

    Raises:
        ConfigurationError: CONFIG_PATH names a missing file or a directory, or no
            config file is found on the search paths.
    """
    if config_path is not None:
        return Path(config_path)
    if env_path := os.environ.get("CONFIG_PATH", "").strip():
        path = Path(env_path).expanduser()
        if not path.exists():
            raise ConfigurationError(f"CONFIG_PATH points to a missing file: {path}")
        if not path.is_file():
            raise ConfigurationError(f"CONFIG_PATH is not a file: {path}")
        return path
    for path in (Path("config.yaml"), Path("config/config.yaml"), Path("/config/config.yaml")):
        if path.exists():
            return path
    raise ConfigurationError("No configuration file found. Create config.yaml or set CONFIG_PATH")


def load_config(config_path: Path | str | None = None) -> Config:
    """Load configuration from YAML file and environment variables.

    Args:
        config_path: Path to config.yaml file. If None, uses the ``CONFIG_PATH``
                    environment variable when it is set (the file must exist),
                    otherwise the first of these that exists:
                    - ./config.yaml
                    - ./config/config.yaml
                    - /config/config.yaml

    Returns:
        Loaded and validated configuration

    Raises:
        ConfigurationError: If configuration is invalid or cannot be loaded
    """
    # Find config file: explicit path > CONFIG_PATH > search paths
    config_path = resolve_config_path(config_path)
    # Only an explicit path can be missing here; resolve_config_path checks the others
    if not config_path.exists():
        raise ConfigurationError(f"Configuration file not found: {config_path}")

    # Load YAML
    try:
        with open(config_path) as f:
            yaml_data = yaml.safe_load(f)
    except yaml.YAMLError as e:
        raise ConfigurationError(f"Invalid YAML in {config_path}: {e}") from e
    except Exception as e:
        raise ConfigurationError(f"Failed to read {config_path}: {e}") from e

    if not isinstance(yaml_data, dict):
        raise ConfigurationError(f"Config file must contain a YAML object: {config_path}")

    # Substitute environment variables in YAML
    yaml_data = _substitute_env_vars(yaml_data)

    # Create config from YAML data
    try:
        config = Config(**yaml_data)
    except Exception as e:
        raise ConfigurationError(f"Invalid configuration: {e}") from e

    return config


def _substitute_env_vars(data: Any) -> Any:
    """Recursively substitute ${ENV_VAR} placeholders with environment variables.

    Args:
        data: Configuration data (dict, list, str, or primitive)

    Returns:
        Data with environment variables substituted
    """
    if isinstance(data, dict):
        return {k: _substitute_env_vars(v) for k, v in data.items()}
    elif isinstance(data, list):
        return [_substitute_env_vars(item) for item in data]
    elif isinstance(data, str):
        # Check if it's an environment variable reference
        if data.startswith("${") and data.endswith("}"):
            env_var = data[2:-1]
            value = os.getenv(env_var)
            if value is None:
                # Keep the placeholder if env var not set
                # Validation will catch required missing values
                return data
            return value
        return data
    else:
        return data
