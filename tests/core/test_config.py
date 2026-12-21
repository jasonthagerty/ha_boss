"""Tests for configuration management."""

import os
import typing
from pathlib import Path
from typing import Any, Literal
from unittest.mock import patch

import pytest
import yaml
from pydantic import BaseModel
from pydantic.fields import FieldInfo

from ha_boss.core.config import (
    Config,
    DatabaseConfig,
    HomeAssistantConfig,
    LoggingConfig,
    MonitoringConfig,
    RESTConfig,
    load_config,
    resolve_config_path,
)
from ha_boss.core.exceptions import ConfigurationError


def test_config_defaults():
    """Test configuration with default values."""
    config_data = {
        "home_assistant": {
            "url": "http://homeassistant.local:8123",
            "token": "test_token_123",
        }
    }

    config = Config(**config_data)

    assert config.home_assistant.url == "http://homeassistant.local:8123"
    assert config.home_assistant.token == "test_token_123"
    assert config.mode == "production"
    assert config.monitoring.grace_period_seconds == 300
    assert config.is_dry_run is False


def test_config_url_trailing_slash():
    """Test that URL trailing slash is removed."""
    config_data = {
        "home_assistant": {
            "url": "http://homeassistant.local:8123/",
            "token": "test_token",
        }
    }

    config = Config(**config_data)
    assert config.home_assistant.url == "http://homeassistant.local:8123"


def test_config_placeholder_token_ignored():
    """An unsubstituted env var placeholder is treated as unset."""
    config = Config(
        home_assistant={
            "url": "http://homeassistant.local:8123",
            "token": "${HA_TOKEN}",  # Not substituted - will be ignored
        }
    )
    # URL is valid so it's kept, token placeholder is cleared
    assert config.home_assistant.url == "http://homeassistant.local:8123"
    assert config.home_assistant.token is None


def test_config_both_placeholders_ignored():
    """Test that both placeholders are treated as unset."""
    config = Config(
        home_assistant={
            "url": "${HA_URL}",
            "token": "${HA_TOKEN}",
        }
    )
    # Both are placeholders, so both get cleared
    assert config.home_assistant.url is None
    assert config.home_assistant.token is None


def test_config_custom_values():
    """Test configuration with custom values."""
    config_data = {
        "home_assistant": {
            "url": "http://localhost:8123",
            "token": "custom_token",
        },
        "mode": "dry_run",
        "monitoring": {
            "grace_period_seconds": 600,
        },
        "healing": {
            "enabled": False,
            "max_attempts": 5,
        },
    }

    config = Config(**config_data)

    assert config.mode == "dry_run"
    assert config.is_dry_run is True
    assert config.monitoring.grace_period_seconds == 600


def test_load_config_success(tmp_path):
    """Test loading configuration from YAML file."""
    config_file = tmp_path / "config.yaml"
    config_data = {
        "home_assistant": {
            "url": "http://homeassistant.local:8123",
            "token": "test_token",
        },
        "mode": "testing",
    }

    with open(config_file, "w") as f:
        yaml.dump(config_data, f)

    config = load_config(config_file)

    assert config.home_assistant.url == "http://homeassistant.local:8123"
    assert config.mode == "testing"


def test_load_config_env_substitution(tmp_path):
    """Test environment variable substitution in config."""
    config_file = tmp_path / "config.yaml"
    config_data = {
        "home_assistant": {
            "url": "${TEST_HA_URL}",
            "token": "${TEST_HA_TOKEN}",
        }
    }

    with open(config_file, "w") as f:
        yaml.dump(config_data, f)

    with patch.dict(
        os.environ,
        {"TEST_HA_URL": "http://test:8123", "TEST_HA_TOKEN": "env_token"},
    ):
        config = load_config(config_file)

        assert config.home_assistant.url == "http://test:8123"
        assert config.home_assistant.token == "env_token"


def _mobile_push_config(tmp_path):
    """Write a config whose mobile_push_services references ${HABOSS_MOBILE_PUSH_SERVICE}."""
    config_file = tmp_path / "config.yaml"
    config_data = {
        "home_assistant": {"url": "http://test:8123", "token": "tok"},
        "notifications": {"mobile_push_services": ["${HABOSS_MOBILE_PUSH_SERVICE}"]},
    }
    with open(config_file, "w") as f:
        yaml.dump(config_data, f)
    return config_file


def test_mobile_push_service_from_env(tmp_path):
    """A set env var is substituted into mobile_push_services."""
    config_file = _mobile_push_config(tmp_path)
    with patch.dict(os.environ, {"HABOSS_MOBILE_PUSH_SERVICE": "notify.mobile_app_phone"}):
        config = load_config(config_file)
    assert config.notifications.mobile_push_services == ["notify.mobile_app_phone"]


def test_mobile_push_service_unset_placeholder_dropped(tmp_path, monkeypatch):
    """An unset env var leaves the ${...} placeholder, which is dropped -> mobile off."""
    monkeypatch.delenv("HABOSS_MOBILE_PUSH_SERVICE", raising=False)
    config_file = _mobile_push_config(tmp_path)
    config = load_config(config_file)
    assert config.notifications.mobile_push_services == []


def test_mobile_push_service_empty_env_dropped(tmp_path):
    """An empty env value is dropped too -> mobile off, no bogus notify. call."""
    config_file = _mobile_push_config(tmp_path)
    with patch.dict(os.environ, {"HABOSS_MOBILE_PUSH_SERVICE": ""}):
        config = load_config(config_file)
    assert config.notifications.mobile_push_services == []


def test_heartbeat_defaults():
    """Heartbeat is off by default with sensible target/interval."""
    config = Config(home_assistant={"url": "http://test:8123", "token": "tok"})
    assert config.heartbeat.enabled is False
    assert config.heartbeat.entity_id == "input_datetime.ha_boss_heartbeat"
    assert config.heartbeat.interval_seconds == 300


def test_heartbeat_from_yaml(tmp_path):
    """Heartbeat section loads from config.yaml."""
    config_file = tmp_path / "config.yaml"
    config_data = {
        "home_assistant": {"url": "http://test:8123", "token": "tok"},
        "heartbeat": {"enabled": True, "interval_seconds": 60},
    }
    with open(config_file, "w") as f:
        yaml.dump(config_data, f)

    config = load_config(config_file)
    assert config.heartbeat.enabled is True
    assert config.heartbeat.interval_seconds == 60


def test_load_config_file_not_found():
    """Test error when config file doesn't exist."""
    with pytest.raises(ConfigurationError, match="not found"):
        load_config("/nonexistent/config.yaml")


def _minimal_config(path: Path, mode: str) -> Path:
    path.write_text(yaml.dump({"home_assistant": {"url": "http://h", "token": "t"}, "mode": mode}))
    return path


def test_load_config_uses_config_path_env(tmp_path, monkeypatch):
    """With no explicit path, CONFIG_PATH wins over the search paths."""
    monkeypatch.chdir(tmp_path)
    _minimal_config(tmp_path / "config.yaml", "production")  # what the search would find
    env_file = _minimal_config(tmp_path / "elsewhere.yaml", "testing")
    monkeypatch.setenv("CONFIG_PATH", str(env_file))

    assert load_config().mode == "testing"


def test_load_config_explicit_path_beats_config_path_env(tmp_path, monkeypatch):
    """An explicit path (CLI --config) wins over CONFIG_PATH."""
    explicit = _minimal_config(tmp_path / "explicit.yaml", "dry_run")
    monkeypatch.setenv("CONFIG_PATH", str(_minimal_config(tmp_path / "env.yaml", "testing")))

    assert load_config(explicit).mode == "dry_run"


def test_load_config_config_path_env_missing_file(tmp_path, monkeypatch):
    """A CONFIG_PATH naming a missing file is an error, not a fallback to the search paths."""
    monkeypatch.chdir(tmp_path)
    _minimal_config(tmp_path / "config.yaml", "production")
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "missing.yaml"))

    with pytest.raises(ConfigurationError, match="CONFIG_PATH points to a missing file"):
        load_config()


def test_load_config_config_path_env_is_trimmed_and_expanded(tmp_path, monkeypatch):
    """Surrounding whitespace (e.g. from a .env line) is ignored and ~ expands."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    _minimal_config(tmp_path / "config.yaml", "production")
    _minimal_config(tmp_path / "chosen.yaml", "testing")
    monkeypatch.setenv("CONFIG_PATH", "  ~/chosen.yaml  ")

    assert load_config().mode == "testing"


def test_load_config_config_path_env_directory_is_rejected(tmp_path, monkeypatch):
    """A CONFIG_PATH naming a directory gets a clear error."""
    monkeypatch.chdir(tmp_path)
    _minimal_config(tmp_path / "config.yaml", "production")
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path))

    with pytest.raises(ConfigurationError, match="CONFIG_PATH is not a file"):
        load_config()


def test_load_config_empty_config_path_env_uses_search_paths(tmp_path, monkeypatch):
    """An empty CONFIG_PATH counts as unset."""
    monkeypatch.chdir(tmp_path)
    _minimal_config(tmp_path / "config.yaml", "testing")
    monkeypatch.setenv("CONFIG_PATH", "")

    assert load_config().mode == "testing"


def test_load_config_invalid_yaml(tmp_path):
    """Test error with invalid YAML."""
    config_file = tmp_path / "config.yaml"
    config_file.write_text("invalid: yaml: syntax [")

    with pytest.raises(ConfigurationError, match="Invalid YAML"):
        load_config(config_file)


def test_load_config_missing_required_fields(tmp_path, monkeypatch):
    """Test error when required fields are missing."""
    # Clear environment variables that might provide defaults
    monkeypatch.delenv("HOME_ASSISTANT__URL", raising=False)
    monkeypatch.delenv("HOME_ASSISTANT__TOKEN", raising=False)

    # Create empty .env file in tmp_path to prevent loading from project root
    env_file = tmp_path / ".env"
    env_file.write_text("")

    # Change to tmp directory so BaseSettings loads the empty .env
    monkeypatch.chdir(tmp_path)

    config_file = tmp_path / "config.yaml"
    config_data = {"mode": "production"}  # Missing home_assistant

    with open(config_file, "w") as f:
        yaml.dump(config_data, f)

    with pytest.raises(ConfigurationError, match="Invalid configuration"):
        load_config(config_file)


def test_is_unavailable_expected_default_empty():
    """By default no entity is treated as expectedly-unavailable."""
    cfg = MonitoringConfig()
    assert cfg.unavailable_ok == []
    assert cfg.is_unavailable_expected("media_player.lg_webos_tv_oled65c8pua") is False


def test_is_unavailable_expected_exact_match():
    """An exact entity_id in unavailable_ok matches."""
    cfg = MonitoringConfig(unavailable_ok=["media_player.lg_webos_tv_oled65c8pua"])
    assert cfg.is_unavailable_expected("media_player.lg_webos_tv_oled65c8pua") is True
    assert cfg.is_unavailable_expected("light.back_patio") is False


def test_is_unavailable_expected_glob_match():
    """Glob patterns in unavailable_ok match by wildcard."""
    cfg = MonitoringConfig(unavailable_ok=["media_player.*"])
    assert cfg.is_unavailable_expected("media_player.kitchen") is True
    assert cfg.is_unavailable_expected("switch.fan") is False


def test_cloud_handling_defaults():
    """Cloud handling is on by default with sensible cloud iot_classes."""
    cfg = MonitoringConfig()
    assert cfg.cloud_handling.enabled is True
    assert cfg.cloud_handling.suppress_mobile_push is True
    assert cfg.cloud_handling.grace_period_seconds == 900
    assert set(cfg.cloud_handling.iot_classes) == {"cloud_polling", "cloud_push"}


def test_grace_period_cloud_vs_default():
    """Cloud entities get the cloud grace; non-cloud get the default."""
    cfg = MonitoringConfig(grace_period_seconds=300)
    assert cfg.get_entity_grace_period("sensor.x", is_cloud=False) == 300
    assert cfg.get_entity_grace_period("sensor.x", is_cloud=True) == 900


def test_grace_period_entity_override_beats_cloud():
    """An explicit per-entity override takes precedence over cloud grace."""
    from ha_boss.core.config import EntityOverride

    cfg = MonitoringConfig(
        grace_period_seconds=300,
        entity_overrides={"sensor.crit": EntityOverride(grace_period_seconds=60)},
    )
    assert cfg.get_entity_grace_period("sensor.crit", is_cloud=True) == 60


def test_grace_period_cloud_disabled_uses_default():
    """When cloud handling is disabled, cloud entities use the default grace."""
    cfg = MonitoringConfig(grace_period_seconds=300)
    cfg.cloud_handling.enabled = False
    assert cfg.get_entity_grace_period("sensor.x", is_cloud=True) == 300


def test_monitoring_shim_env_var_tolerated(tmp_path, monkeypatch):
    """MONITORING__OUT_OF_SCOPE_AUDIT__ENABLED from an old .env does not break loading."""
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        yaml.dump({"home_assistant": {"url": "http://homeassistant.local:8123", "token": "t"}})
    )
    monkeypatch.setenv("MONITORING__OUT_OF_SCOPE_AUDIT__ENABLED", "true")

    config = load_config(config_file)

    assert not hasattr(config.monitoring, "out_of_scope_audit")


def test_monitoring_typo_key_still_rejected(tmp_path):
    """The shim only tolerates the removed key; other unknown keys are still rejected."""
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        yaml.dump(
            {
                "home_assistant": {"url": "http://homeassistant.local:8123", "token": "t"},
                "monitoring": {"out_of_scope_audt": {"enabled": True}},
            }
        )
    )

    with pytest.raises(ConfigurationError):
        load_config(config_file)


def test_load_config_tolerates_removed_out_of_scope_audit(tmp_path, caplog):
    """A config still carrying monitoring.out_of_scope_audit loads (key ignored, warns)."""
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        yaml.dump(
            {
                "home_assistant": {"url": "http://homeassistant.local:8123", "token": "t"},
                "monitoring": {
                    "grace_period_seconds": 120,
                    "out_of_scope_audit": {"enabled": True, "interval_seconds": 3600},
                },
            }
        )
    )

    with caplog.at_level("WARNING", logger="ha_boss.core.config"):
        config = load_config(config_file)

    assert config.monitoring.grace_period_seconds == 120
    assert not hasattr(config.monitoring, "out_of_scope_audit")
    assert "out_of_scope_audit is deprecated" in caplog.text


REMOVED_KEY_CONFIG = {
    "home_assistant": {"url": "http://homeassistant.local:8123", "token": "t"},
    "monitoring": {"health_check_interval_seconds": 60, "out_of_scope_audit": {"enabled": True}},
    "notifications": {"ha_service": "persistent_notification.create"},
    "database": {"echo": False},
    "websocket": {
        "reconnect_delay_seconds": 5,
        "heartbeat_interval_seconds": 30,
        "timeout_seconds": 10,
        "max_reconnect_delay_seconds": 120,
    },
}

REMOVED_KEY_PATHS = [
    "monitoring.health_check_interval_seconds",
    "monitoring.out_of_scope_audit",
    "notifications.ha_service",
    "database.echo",
    "websocket.reconnect_delay_seconds",
    "websocket.heartbeat_interval_seconds",
    "websocket.timeout_seconds",
]


def _removed_key_warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "is deprecated and ignored" in r.getMessage()]


def test_removed_keys_load_with_one_warning_each(tmp_path, caplog):
    """Every removed key is dropped with exactly one warning naming its dotted path."""
    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml.dump(REMOVED_KEY_CONFIG))

    with caplog.at_level("WARNING", logger="ha_boss.core.config"):
        config = load_config(config_file)
        load_config(config_file)  # second load in the same process: no new warnings

    warnings = _removed_key_warnings(caplog)
    assert len(warnings) == len(REMOVED_KEY_PATHS)
    for path in REMOVED_KEY_PATHS:
        assert sum(f"Config key {path} " in w for w in warnings) == 1, path
    assert all("delete it from your config" in w for w in warnings)
    assert any(
        "websocket.timeout_seconds is deprecated and ignored (had no effect)" in w for w in warnings
    )
    assert any("superseded by Home Assistant's per-integration Health view" in w for w in warnings)
    assert config.websocket.max_reconnect_delay_seconds == 120
    assert not hasattr(config.websocket, "heartbeat_interval_seconds")
    assert not hasattr(config.notifications, "ha_service")
    assert not hasattr(config.database, "echo")


def test_removed_key_via_env_var_tolerated(tmp_path, monkeypatch, caplog):
    """A removed key set through an env var (e.g. from an old .env) is dropped with a warning."""
    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml.dump({"home_assistant": REMOVED_KEY_CONFIG["home_assistant"]}))
    monkeypatch.setenv("WEBSOCKET__HEARTBEAT_INTERVAL_SECONDS", "30")
    monkeypatch.setenv("NOTIFICATIONS__HA_SERVICE", "notify.x")

    with caplog.at_level("WARNING", logger="ha_boss.core.config"):
        config = load_config(config_file)

    assert not hasattr(config.websocket, "heartbeat_interval_seconds")
    warnings = _removed_key_warnings(caplog)
    assert any("websocket.heartbeat_interval_seconds" in w for w in warnings)
    assert any("notifications.ha_service" in w for w in warnings)


# --- Legacy home_assistant.instances ---------------------------------------------
# Multi-instance support was removed: one instance is still accepted (deprecated),
# several are rejected.


def _instances_warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "home_assistant.instances" in r.getMessage()]


def test_single_legacy_instance_is_accepted_with_one_warning(tmp_path, caplog):
    """One instances entry supplies url/token; its other keys are dropped with a warning."""
    entry = {
        "instance_id": "home",
        "url": "http://a:8123/",
        "token": "t1",
        "bridge_enabled": True,
    }
    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml.dump({"home_assistant": {"instances": [entry]}}))

    with caplog.at_level("WARNING", logger="ha_boss.core.config"):
        config = load_config(config_file)
        load_config(config_file)  # warned once per process

    assert (config.home_assistant.url, config.home_assistant.token) == ("http://a:8123", "t1")
    assert not hasattr(config.home_assistant, "instances")
    warnings = _instances_warnings(caplog)
    assert len(warnings) == 1
    assert "deprecated" in warnings[0]
    assert "home_assistant.url and home_assistant.token" in warnings[0]
    assert "Ignored: bridge_enabled, instance_id." in warnings[0]


def test_single_legacy_instance_resolves_placeholders(tmp_path, clean_env):
    """${VAR} placeholders in the entry resolve; unset ones are treated as unset."""
    clean_env.setenv("HA_URL", "http://ha.lan:8123")
    config_file = _write_config(
        tmp_path,
        {
            "home_assistant": {
                "url": "${UNSET_URL}",
                "instances": [{"instance_id": "x", "url": "${HA_URL}", "token": "${HA_TOKEN}"}],
            }
        },
    )

    ha = load_config(config_file).home_assistant

    assert (ha.url, ha.token) == ("http://ha.lan:8123", None)


def test_multiple_legacy_instances_are_rejected(tmp_path):
    """Several instances fail validation, pointing at one container per Home Assistant."""
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        yaml.dump(
            {
                "home_assistant": {
                    "instances": [
                        {"instance_id": "home", "url": "http://a:8123", "token": "t1"},
                        {"instance_id": "cabin", "url": "http://b:8123", "token": "t2"},
                    ]
                }
            }
        )
    )

    with pytest.raises(ConfigurationError) as exc_info:
        load_config(config_file)

    message = str(exc_info.value)
    assert "multi-instance support was removed" in message
    assert "one HA Boss container per Home Assistant" in message


@pytest.mark.parametrize(
    "top_level",
    [{"url": "http://a:8123"}, {"token": "t"}, {"url": "http://a:8123", "token": "t"}],
)
def test_url_token_and_legacy_instances_together_are_rejected(top_level):
    """url/token plus a non-empty instances list is ambiguous: fail clearly."""
    with pytest.raises(ValueError, match="Both home_assistant.url/token and"):
        HomeAssistantConfig(
            **top_level, instances=[{"instance_id": "x", "url": "http://b:8123", "token": "u"}]
        )


def test_legacy_instance_without_url_or_token_is_rejected():
    with pytest.raises(
        ValueError, match=r"instances\[0\] must have url and token \(missing: token\)"
    ):
        HomeAssistantConfig(instances=[{"instance_id": "x", "url": "http://b:8123"}])
    with pytest.raises(ValueError, match=r"\(missing: url, token\)"):
        HomeAssistantConfig(instances=[{"instance_id": "x"}])
    with pytest.raises(ValueError, match=r"instances\[0\] must be a mapping"):
        HomeAssistantConfig(instances=["http://b:8123"])


def test_empty_legacy_instances_is_ignored_with_warning(caplog):
    with caplog.at_level("WARNING", logger="ha_boss.core.config"):
        ha = HomeAssistantConfig(url="http://a:8123", token="t", instances=[])

    assert (ha.url, ha.token) == ("http://a:8123", "t")
    assert len(_instances_warnings(caplog)) == 1


def test_require_connection():
    assert HomeAssistantConfig(url="http://a:8123", token="t").require_connection() == (
        "http://a:8123",
        "t",
    )
    with pytest.raises(ConfigurationError, match="home_assistant.url"):
        HomeAssistantConfig(url="${HA_URL}", token="t").require_connection()


def test_helper_entity_defaults_are_unchanged():
    """Helpers users created in Home Assistant are found by these default ids."""
    config = Config(home_assistant={"url": "http://a:8123", "token": "t"})

    assert config.heartbeat.entity_id == "input_datetime.ha_boss_heartbeat"
    assert config.self_test.request_entity_id == "input_boolean.ha_boss_selftest_request"
    assert config.self_test.result_entity_id == "input_text.ha_boss_selftest_result"


@pytest.mark.parametrize(
    "section,typo",
    [
        ("websocket", "heartbeat_interval_second"),
        ("notifications", "ha_servce"),
        ("database", "ecco"),
    ],
)
def test_typo_next_to_removed_key_still_rejected(tmp_path, section, typo):
    """Only registered removed keys are tolerated; near-miss typos still fail."""
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        yaml.dump({"home_assistant": REMOVED_KEY_CONFIG["home_assistant"], section: {typo: 1}})
    )

    with pytest.raises(ConfigurationError):
        load_config(config_file)


def test_unknown_ok_domains_are_lowercased() -> None:
    """Configured domains are normalised to lowercase to match entity IDs."""
    from ha_boss.core.config import MonitoringConfig

    cfg = MonitoringConfig(unknown_ok_domains=["Button", " Scene "])
    assert cfg.unknown_ok_domains == ["button", "scene"]
    assert cfg.is_unknown_expected("button.restart")


# --- Environment variables -------------------------------------------------------
# Only two routes read the environment: ${VAR} placeholders in config.yaml and
# Config's SECTION__FIELD names (plus top-level MODE). Sections must not read bare
# variables named after their fields (PATH -> database.path, LEVEL -> logging.level).

# Bare names that match section fields; several are set on every shell or container.
BARE_ENV = {
    "PATH": "/usr/local/bin:/usr/bin",
    "RETENTION_DAYS": "3",
    "TIMEOUT_SECONDS": "5",
    "LEVEL": "ERROR",
    "FORMAT": "json",
    "FILE": "/tmp/leaked.log",
    "GRACE_PERIOD_SECONDS": "9",
    "ENABLED": "true",
    "URL": "http://leaked:8123",
    "TOKEN": "leaked",
    "INTERVAL_SECONDS": "31",
    "MAX_RECONNECT_DELAY_SECONDS": "6",
    "ON_ISSUE_DETECTED": "false",
}


def _write_config(tmp_path, data):
    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml.dump(data))
    return config_file


@pytest.fixture
def clean_env(tmp_path, monkeypatch):
    """Run from an empty dir (no stray .env) with no HA Boss env vars set."""
    monkeypatch.chdir(tmp_path)
    for var in list(os.environ):
        if "__" in var or var in {"MODE", "HA_URL", "HA_TOKEN"}:
            monkeypatch.delenv(var)
    return monkeypatch


@pytest.mark.parametrize(
    "sections",
    [{}, {"database": {}, "logging": {}, "rest": {}, "monitoring": {}, "heartbeat": {}}],
    ids=["sections_omitted", "sections_empty"],
)
def test_bare_env_vars_do_not_leak_into_sections(tmp_path, clean_env, sections):
    """Regression: $PATH used to become database.path, LEVEL logging.level, etc."""
    for var, value in BARE_ENV.items():
        clean_env.setenv(var, value)
    config_file = _write_config(
        tmp_path, {"home_assistant": {"url": "http://ha:8123", "token": "tok"}, **sections}
    )

    config = load_config(config_file)

    assert config.database.path == Path("/data/ha_boss.db")
    assert config.database.retention_days == 30
    assert config.rest.timeout_seconds == 10
    assert config.logging.level == "INFO"
    assert config.logging.format == "text"
    assert config.logging.file == Path("/data/ha_boss.log")
    assert config.monitoring.grace_period_seconds == 300
    assert config.monitoring.auto_discovery.enabled is True
    assert config.monitoring.action_verification.enabled is False
    assert config.heartbeat.enabled is False
    assert config.heartbeat.interval_seconds == 300
    assert config.websocket.max_reconnect_delay_seconds == 300
    assert config.notifications.on_issue_detected is True
    assert (config.home_assistant.url, config.home_assistant.token) == ("http://ha:8123", "tok")


def test_sections_constructed_directly_ignore_env(monkeypatch):
    """A section built on its own (e.g. as a default) reads no env vars at all."""
    for var, value in BARE_ENV.items():
        monkeypatch.setenv(var, value)

    assert DatabaseConfig().path == Path("/data/ha_boss.db")
    assert DatabaseConfig().retention_days == 30
    assert RESTConfig().timeout_seconds == 10
    assert LoggingConfig().level == "INFO"
    assert HomeAssistantConfig().url is None
    assert HomeAssistantConfig().token is None


def test_ha_url_and_token_placeholders(tmp_path, clean_env):
    """HA_URL / HA_TOKEN reach the config through ${...} placeholders (the template)."""
    clean_env.setenv("HA_URL", "http://ha.lan:8123")
    clean_env.setenv("HA_TOKEN", "env_token")
    config_file = _write_config(
        tmp_path, {"home_assistant": {"url": "${HA_URL}", "token": "${HA_TOKEN}"}}
    )

    ha = load_config(config_file).home_assistant

    assert (ha.url, ha.token) == ("http://ha.lan:8123", "env_token")


def test_home_assistant_nested_env_vars(tmp_path, clean_env):
    """HOME_ASSISTANT__URL / __TOKEN supply the connection when config.yaml omits it."""
    clean_env.setenv("HOME_ASSISTANT__URL", "http://nested:8123")
    clean_env.setenv("HOME_ASSISTANT__TOKEN", "nested_token")
    config_file = _write_config(tmp_path, {"mode": "production"})

    ha = load_config(config_file).home_assistant

    assert (ha.url, ha.token) == ("http://nested:8123", "nested_token")


def test_mode_env_var(tmp_path, clean_env):
    """MODE sets the top-level mode when config.yaml does not."""
    clean_env.setenv("MODE", "dry_run")
    config_file = _write_config(tmp_path, {"home_assistant": {"url": "http://h", "token": "t"}})

    assert load_config(config_file).mode == "dry_run"


def test_config_yaml_mode_wins_over_mode_env_var(tmp_path, clean_env):
    """A mode set in config.yaml beats MODE (env vars only fill unset keys)."""
    clean_env.setenv("MODE", "dry_run")
    config_file = _write_config(
        tmp_path, {"home_assistant": {"url": "http://h", "token": "t"}, "mode": "production"}
    )

    assert load_config(config_file).mode == "production"


SIBLING_KEYS = {
    "monitoring": {"exclude": []},
    "notifications": {"mobile_push_services": []},
    "logging": {"level": "WARNING", "format": "text"},
    "database": {"retention_days": 9, "path": "/data/y.db"},
    "websocket": {"event_staleness_seconds": 900, "max_reconnect_delay_seconds": 300},
    "rest": {"retry_attempts": 3, "timeout_seconds": 10},
}


# Every SECTION__FIELD variable in the docs/wiki/Configuration.md reference table.
@pytest.mark.parametrize(
    "var,value,section,field,expected",
    [
        ("MONITORING__GRACE_PERIOD_SECONDS", "77", "monitoring", "grace_period_seconds", 77),
        ("MONITORING__STALE_THRESHOLD_SECONDS", "78", "monitoring", "stale_threshold_seconds", 78),
        (
            "MONITORING__SNAPSHOT_INTERVAL_SECONDS",
            "79",
            "monitoring",
            "snapshot_interval_seconds",
            79,
        ),
        (
            "NOTIFICATIONS__ON_ISSUE_DETECTED",
            "false",
            "notifications",
            "on_issue_detected",
            False,
        ),
        ("LOGGING__LEVEL", "DEBUG", "logging", "level", "DEBUG"),
        ("LOGGING__FORMAT", "json", "logging", "format", "json"),
        ("LOGGING__FILE", "/data/x.log", "logging", "file", Path("/data/x.log")),
        ("LOGGING__MAX_SIZE_MB", "11", "logging", "max_size_mb", 11),
        ("LOGGING__BACKUP_COUNT", "6", "logging", "backup_count", 6),
        ("DATABASE__PATH", "/data/x.db", "database", "path", Path("/data/x.db")),
        ("DATABASE__RETENTION_DAYS", "7", "database", "retention_days", 7),
        (
            "WEBSOCKET__MAX_RECONNECT_DELAY_SECONDS",
            "60",
            "websocket",
            "max_reconnect_delay_seconds",
            60,
        ),
        (
            "WEBSOCKET__RECONNECT_NOTIFY_AFTER_SECONDS",
            "600",
            "websocket",
            "reconnect_notify_after_seconds",
            600,
        ),
        ("WEBSOCKET__EVENT_STALENESS_SECONDS", "0", "websocket", "event_staleness_seconds", 0),
        (
            "WEBSOCKET__STALENESS_PROBE_TIMEOUT_SECONDS",
            "5",
            "websocket",
            "staleness_probe_timeout_seconds",
            5,
        ),
        ("REST__TIMEOUT_SECONDS", "42", "rest", "timeout_seconds", 42),
        ("REST__RETRY_ATTEMPTS", "1", "rest", "retry_attempts", 1),
        ("REST__RETRY_BASE_DELAY_SECONDS", "2.5", "rest", "retry_base_delay_seconds", 2.5),
    ],
)
@pytest.mark.parametrize("section_in_yaml", [False, True], ids=["no_section", "other_keys_set"])
def test_documented_nested_env_vars(
    tmp_path, clean_env, var, value, section, field, expected, section_in_yaml
):
    """SECTION__FIELD sets a setting config.yaml leaves out, alongside the section's YAML keys."""
    clean_env.setenv(var, value)
    data: dict = {"home_assistant": {"url": "http://h", "token": "t"}}
    if section_in_yaml:
        # Other keys of the same section in YAML: the env value must merge into them.
        data[section] = {k: v for k, v in SIBLING_KEYS[section].items() if k != field}

    config = load_config(_write_config(tmp_path, data))

    assert getattr(getattr(config, section), field) == expected


@pytest.mark.parametrize(
    "var,value,read,expected",
    [
        (
            "MONITORING__AUTO_DISCOVERY__ENABLED",
            "false",
            lambda c: c.monitoring.auto_discovery.enabled,
            False,
        ),
        (
            "MONITORING__EXCLUDE",
            '["sensor.a*", "sun.sun"]',
            lambda c: c.monitoring.exclude,
            ["sensor.a*", "sun.sun"],
        ),
    ],
    ids=["two_level_nested", "json_list"],
)
def test_nested_env_var_shapes(tmp_path, clean_env, var, value, read, expected):
    """SECTION__SUB__FIELD reaches nested sections; list settings take JSON."""
    clean_env.setenv(var, value)
    config_file = _write_config(tmp_path, {"home_assistant": {"url": "http://h", "token": "t"}})

    assert read(load_config(config_file)) == expected


def test_unknown_nested_env_var_rejected(tmp_path, clean_env):
    """A SECTION__FIELD variable for a setting that does not exist aborts loading."""
    clean_env.setenv("MONITORING__GRACE_PERIOD", "60")
    config_file = _write_config(tmp_path, {"home_assistant": {"url": "http://h", "token": "t"}})

    with pytest.raises(ConfigurationError, match="grace_period"):
        load_config(config_file)


def test_config_yaml_wins_over_nested_env_var(tmp_path, clean_env):
    """A key set in config.yaml is not overridden by its SECTION__FIELD variable."""
    clean_env.setenv("LOGGING__LEVEL", "DEBUG")
    config_file = _write_config(
        tmp_path,
        {"home_assistant": {"url": "http://h", "token": "t"}, "logging": {"level": "INFO"}},
    )

    assert load_config(config_file).logging.level == "INFO"


def _section_leaves(model: type[BaseModel], prefix: str = "") -> list[tuple[str, FieldInfo]]:
    """(dotted path, field) for every leaf setting under ``model``, recursing into sections."""
    leaves: list[tuple[str, FieldInfo]] = []
    for name, field in model.model_fields.items():
        ann = field.annotation
        if isinstance(ann, type) and issubclass(ann, BaseModel):
            leaves += _section_leaves(ann, f"{prefix}{name}.")
        elif prefix:  # top-level scalars (mode) are read from env on purpose
            leaves.append((prefix + name, field))
    return leaves


def _valid_non_default(field: FieldInfo) -> str:
    """An env value of the field's type that differs from its default, so a leak shows."""
    default = field.get_default(call_default_factory=True)
    if typing.get_origin(field.annotation) is Literal:
        return next(str(c) for c in typing.get_args(field.annotation) if c != default)
    if isinstance(default, bool):
        return str(not default).lower()
    if isinstance(default, int | float):
        return str(default + 7)
    if isinstance(default, Path):
        return "/leaked/path"
    if isinstance(default, list):
        return '["leaked"]'
    if isinstance(default, dict):
        return '{"leaked": {}}'
    if default is None:
        return "7"
    return "leaked"


def _get_dotted(obj: Any, path: str) -> Any:
    for part in path.split("."):
        obj = getattr(obj, part)
    return obj


SECTION_LEAVES = _section_leaves(Config)


def test_section_leaf_sweep_covers_every_section():
    """Guard against the sweep below going vacuous."""
    sections = {
        name
        for name, f in Config.model_fields.items()
        if isinstance(f.annotation, type) and issubclass(f.annotation, BaseModel)
    }
    assert {"home_assistant", "monitoring", "database", "logging", "rest"} <= sections
    assert {path.split(".")[0] for path, _ in SECTION_LEAVES} == sections
    assert "database.path" in dict(SECTION_LEAVES)
    assert "monitoring.auto_discovery.enabled" in dict(SECTION_LEAVES)


@pytest.mark.parametrize("path,field", SECTION_LEAVES, ids=[path for path, _ in SECTION_LEAVES])
def test_no_section_field_reads_its_bare_env_var(tmp_path, clean_env, path, field):
    """No section setting reads a bare env var named after it (e.g. a BaseSettings section).

    Covers every field of every section, so a section added later as BaseSettings fails here.
    """
    config_file = _write_config(tmp_path, {"home_assistant": {"url": "http://h", "token": "t"}})
    expected = _get_dotted(load_config(config_file), path)

    clean_env.setenv(path.rsplit(".", 1)[-1].upper(), _valid_non_default(field))

    assert _get_dotted(load_config(config_file), path) == expected


def test_resolve_config_path_precedence(tmp_path, monkeypatch):
    """--config > CONFIG_PATH > search paths; the same answer load_config uses."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CONFIG_PATH", raising=False)
    (tmp_path / "config").mkdir()
    found = _minimal_config(tmp_path / "config" / "config.yaml", "production")
    chosen = _minimal_config(tmp_path / "chosen.yaml", "testing")

    assert resolve_config_path() == found.relative_to(tmp_path)
    monkeypatch.setenv("CONFIG_PATH", str(chosen))
    assert resolve_config_path() == chosen
    assert resolve_config_path("explicit.yaml") == Path("explicit.yaml")


def test_repairs_monitoring_defaults_and_validation() -> None:
    from pydantic import ValidationError

    from ha_boss.core.config import RepairsMonitoringConfig

    repairs = RepairsMonitoringConfig()
    assert repairs.enabled is True
    assert repairs.min_severity == "error"
    assert repairs.grace_period_seconds == 300
    assert repairs.ignore == []
    with pytest.raises(ValidationError):
        RepairsMonitoringConfig(min_severity="info")
    with pytest.raises(ValidationError):
        RepairsMonitoringConfig(grace_period_seconds=-1)
