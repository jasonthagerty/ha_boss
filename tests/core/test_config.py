"""Tests for configuration management."""

import os
from unittest.mock import patch

import pytest
import yaml

from ha_boss.core.config import Config, MonitoringConfig, load_config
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

    # Legacy url/token should be converted to instances
    assert len(config.home_assistant.instances) == 1
    assert config.home_assistant.instances[0].url == "http://homeassistant.local:8123"
    assert config.home_assistant.instances[0].token == "test_token_123"
    assert config.home_assistant.instances[0].instance_id == "default"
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
    assert config.home_assistant.instances[0].url == "http://homeassistant.local:8123"


def test_config_placeholder_token_ignored():
    """Test that placeholder token results in empty instances list.

    When env var placeholders aren't substituted, they're treated as
    unset - allowing instances to be configured via the dashboard instead.
    """
    config = Config(
        home_assistant={
            "url": "http://homeassistant.local:8123",
            "token": "${HA_TOKEN}",  # Not substituted - will be ignored
        }
    )
    # Placeholder token is ignored, resulting in empty instances
    # (both url AND token must be valid to create an instance)
    assert config.home_assistant.instances == []
    # URL is valid so it's kept, token placeholder is cleared
    assert config.home_assistant.url == "http://homeassistant.local:8123"
    assert config.home_assistant.token is None


def test_config_both_placeholders_ignored():
    """Test that both placeholders result in empty instances list."""
    config = Config(
        home_assistant={
            "url": "${HA_URL}",
            "token": "${HA_TOKEN}",
        }
    )
    # Both are placeholders, so both get cleared
    assert config.home_assistant.instances == []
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

    assert config.home_assistant.instances[0].url == "http://homeassistant.local:8123"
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

        assert config.home_assistant.instances[0].url == "http://test:8123"
        assert config.home_assistant.instances[0].token == "env_token"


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


def test_removed_instance_key_loads_with_one_warning(tmp_path, caplog):
    """bridge_enabled inside home_assistant.instances[] is dropped with a single warning."""
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        yaml.dump(
            {
                "home_assistant": {
                    "instances": [
                        {"instance_id": "home", "url": "http://a:8123", "token": "t1"},
                        {
                            "instance_id": "cabin",
                            "url": "http://b:8123",
                            "token": "t2",
                            "bridge_enabled": False,
                        },
                        {
                            "instance_id": "parents",
                            "url": "http://c:8123",
                            "token": "t3",
                            "bridge_enabled": True,
                        },
                    ]
                }
            }
        )
    )

    with caplog.at_level("WARNING", logger="ha_boss.core.config"):
        config = load_config(config_file)

    assert [i.instance_id for i in config.home_assistant.instances] == ["home", "cabin", "parents"]
    assert not hasattr(config.home_assistant.instances[1], "bridge_enabled")
    warnings = _removed_key_warnings(caplog)
    assert len(warnings) == 1
    assert "Config key home_assistant.instances[].bridge_enabled " in warnings[0]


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
