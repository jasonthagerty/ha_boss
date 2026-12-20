"""Tests for the IntegrationClassifier (cloud vs local entity detection)."""

from unittest.mock import AsyncMock

import pytest

from ha_boss.core.config import Config, HomeAssistantConfig
from ha_boss.discovery.integration_classifier import IntegrationClassifier


def _config(**cloud_kwargs) -> Config:
    cfg = Config(
        home_assistant=HomeAssistantConfig(url="http://homeassistant.local:8123", token="t"),
        mode="production",
    )
    for k, v in cloud_kwargs.items():
        setattr(cfg.monitoring.cloud_handling, k, v)
    return cfg


def _make_classifier(*, manifests, registry, config=None) -> IntegrationClassifier:
    ha_client = AsyncMock()
    ha_client.get_integration_manifests = AsyncMock(return_value=manifests)
    ha_client.get_entity_registry = AsyncMock(return_value=registry)
    return IntegrationClassifier(
        ha_client=ha_client,
        config=config or _config(),
    )


_MANIFESTS = [
    {"domain": "playstation_network", "iot_class": "cloud_polling"},
    {"domain": "plex", "iot_class": "cloud_polling"},
    {"domain": "hue", "iot_class": "local_push"},
    {"domain": "zwave_js", "iot_class": "local_push"},
    {"domain": "no_class"},  # missing iot_class -> ignored
]

_REGISTRY = [
    {"entity_id": "sensor.jasonthagerty_online_id", "platform": "playstation_network"},
    {"entity_id": "media_player.plex_tv", "platform": "plex"},
    {"entity_id": "light.kitchen", "platform": "hue"},
    {"entity_id": "lock.front", "platform": "zwave_js"},
    {"entity_id": "sensor.orphan", "platform": "no_class"},  # no iot_class
    {"entity_id": "sensor.no_platform"},  # missing platform -> skipped
]


@pytest.mark.asyncio
async def test_refresh_builds_entity_iot_class_map() -> None:
    classifier = _make_classifier(manifests=_MANIFESTS, registry=_REGISTRY)
    count = await classifier.refresh()

    # 4 entities resolve to a known iot_class (orphan + no_platform excluded)
    assert count == 4
    assert classifier.iot_class_for("sensor.jasonthagerty_online_id") == "cloud_polling"
    assert classifier.iot_class_for("light.kitchen") == "local_push"
    assert classifier.iot_class_for("sensor.orphan") is None
    assert classifier.iot_class_for("sensor.no_platform") is None


@pytest.mark.asyncio
async def test_is_cloud_classification() -> None:
    classifier = _make_classifier(manifests=_MANIFESTS, registry=_REGISTRY)
    await classifier.refresh()

    assert classifier.is_cloud("sensor.jasonthagerty_online_id") is True
    assert classifier.is_cloud("media_player.plex_tv") is True
    assert classifier.is_cloud("light.kitchen") is False  # local_push
    assert classifier.is_cloud("lock.front") is False
    assert classifier.is_cloud("sensor.unknown_entity") is False  # not classified


@pytest.mark.asyncio
async def test_is_cloud_false_when_disabled() -> None:
    classifier = _make_classifier(
        manifests=_MANIFESTS, registry=_REGISTRY, config=_config(enabled=False)
    )
    await classifier.refresh()
    assert classifier.is_cloud("sensor.jasonthagerty_online_id") is False


@pytest.mark.asyncio
async def test_custom_iot_classes_respected() -> None:
    # Treat local_push as "cloud" via config override; cloud_polling no longer counts.
    classifier = _make_classifier(
        manifests=_MANIFESTS, registry=_REGISTRY, config=_config(iot_classes=["local_push"])
    )
    await classifier.refresh()
    assert classifier.is_cloud("light.kitchen") is True
    assert classifier.is_cloud("sensor.jasonthagerty_online_id") is False


@pytest.mark.asyncio
async def test_is_cloud_before_refresh_is_false() -> None:
    classifier = _make_classifier(manifests=_MANIFESTS, registry=_REGISTRY)
    # No refresh() called yet -> nothing classified
    assert classifier.is_cloud("sensor.jasonthagerty_online_id") is False


_URL_REGISTRY = [
    {"entity_id": "light.kitchen", "platform": "hue", "config_entry_id": "01JABCDEF"},
    {"entity_id": "sensor.yaml_only", "platform": "template", "config_entry_id": None},
    {"entity_id": "sensor.odd", "platform": "my integration", "config_entry_id": "a/b&c=d"},
]


@pytest.mark.asyncio
async def test_integration_url_with_config_entry() -> None:
    classifier = _make_classifier(manifests=_MANIFESTS, registry=_URL_REGISTRY)
    await classifier.refresh()
    assert (
        classifier.integration_url_for("light.kitchen")
        == "/config/integrations/integration/hue?config_entry=01JABCDEF"
    )


@pytest.mark.asyncio
async def test_integration_url_without_config_entry() -> None:
    """No config entry (e.g. YAML-configured) → link to the integration page alone."""
    classifier = _make_classifier(manifests=_MANIFESTS, registry=_URL_REGISTRY)
    await classifier.refresh()
    assert (
        classifier.integration_url_for("sensor.yaml_only")
        == "/config/integrations/integration/template"
    )


@pytest.mark.asyncio
async def test_integration_url_unknown_entity_is_none() -> None:
    classifier = _make_classifier(manifests=_MANIFESTS, registry=_REGISTRY)
    assert classifier.integration_url_for("light.kitchen") is None  # before refresh
    await classifier.refresh()
    assert classifier.integration_url_for("sensor.not_in_registry") is None
    assert classifier.integration_url_for("sensor.no_platform") is None


@pytest.mark.asyncio
async def test_integration_url_encodes_components() -> None:
    classifier = _make_classifier(manifests=_MANIFESTS, registry=_URL_REGISTRY)
    await classifier.refresh()
    assert (
        classifier.integration_url_for("sensor.odd")
        == "/config/integrations/integration/my%20integration?config_entry=a%2Fb%26c%3Dd"
    )


@pytest.mark.asyncio
async def test_integration_url_independent_of_cloud_handling() -> None:
    """The link works even when cloud handling is disabled."""
    classifier = _make_classifier(
        manifests=_MANIFESTS, registry=_URL_REGISTRY, config=_config(enabled=False)
    )
    await classifier.refresh()
    assert classifier.integration_url_for("light.kitchen") is not None


@pytest.mark.asyncio
async def test_manifest_failure_still_builds_integration_links() -> None:
    """A manifest failure only loses iot_class; links come from the registry."""
    classifier = _make_classifier(manifests=_MANIFESTS, registry=_URL_REGISTRY)
    classifier.ha_client.get_integration_manifests.side_effect = RuntimeError("ws down")

    await classifier.refresh()

    assert classifier.iot_class_for("light.kitchen") is None
    assert (
        classifier.integration_url_for("light.kitchen")
        == "/config/integrations/integration/hue?config_entry=01JABCDEF"
    )


@pytest.mark.asyncio
async def test_manifest_failure_keeps_last_known_iot_classes() -> None:
    """A later manifest failure doesn't flip known cloud entities back to non-cloud."""
    classifier = _make_classifier(manifests=_MANIFESTS, registry=_REGISTRY)
    await classifier.refresh()
    classifier.ha_client.get_integration_manifests.side_effect = RuntimeError("ws down")

    await classifier.refresh()

    assert classifier.is_cloud("sensor.jasonthagerty_online_id") is True


@pytest.mark.asyncio
async def test_registry_failure_propagates() -> None:
    classifier = _make_classifier(manifests=_MANIFESTS, registry=_REGISTRY)
    classifier.ha_client.get_entity_registry.side_effect = RuntimeError("ws down")

    with pytest.raises(RuntimeError):
        await classifier.refresh()
    assert classifier.integration_url_for("light.kitchen") is None


@pytest.mark.asyncio
async def test_is_cloud_domain() -> None:
    classifier = _make_classifier(manifests=_MANIFESTS, registry=_REGISTRY)
    await classifier.refresh()
    assert classifier.is_cloud_domain("plex") is True
    assert classifier.is_cloud_domain("hue") is False
    assert classifier.is_cloud_domain("unknown_domain") is False

    disabled = _make_classifier(
        manifests=_MANIFESTS, registry=_REGISTRY, config=_config(enabled=False)
    )
    await disabled.refresh()
    assert disabled.is_cloud_domain("plex") is False


@pytest.mark.asyncio
async def test_device_and_config_entry_lookups() -> None:
    registry = [
        {"entity_id": "light.hexa", "platform": "mqtt", "config_entry_id": "e1", "device_id": "d1"},
        {"entity_id": "sensor.loose", "platform": "template", "config_entry_id": None},
    ]
    classifier = _make_classifier(manifests=_MANIFESTS, registry=registry)
    classifier.ha_client.get_device_registry = AsyncMock(
        return_value=[{"id": "d1", "name": "Glide Hexa", "name_by_user": None}]
    )
    classifier.ha_client.get_config_entries = AsyncMock(
        return_value=[{"entry_id": "e1", "domain": "mqtt", "title": "core-mosquitto"}]
    )
    await classifier.refresh()

    assert classifier.device_for("light.hexa") == ("d1", "Glide Hexa")
    assert classifier.config_entry_for("light.hexa") == ("e1", "core-mosquitto")
    assert classifier.device_for("sensor.loose") is None
    assert classifier.config_entry_for("sensor.loose") is None
    assert classifier.device_for("sensor.unknown") is None


@pytest.mark.asyncio
async def test_name_lookups_survive_registry_failures() -> None:
    """Device names / entry titles fall back to the id / domain, and keep last-known."""
    registry = [
        {"entity_id": "light.hexa", "platform": "mqtt", "config_entry_id": "e1", "device_id": "d1"}
    ]
    classifier = _make_classifier(manifests=_MANIFESTS, registry=registry)
    classifier.ha_client.get_device_registry = AsyncMock(side_effect=RuntimeError("boom"))
    classifier.ha_client.get_config_entries = AsyncMock(side_effect=RuntimeError("boom"))
    await classifier.refresh()
    assert classifier.device_for("light.hexa") == ("d1", "d1")
    assert classifier.config_entry_for("light.hexa") == ("e1", "mqtt")

    classifier.ha_client.get_device_registry = AsyncMock(
        return_value=[{"id": "d1", "name": "Hexa", "name_by_user": "Glide Hexa"}]
    )
    await classifier.refresh()
    assert classifier.device_for("light.hexa") == ("d1", "Glide Hexa")
    classifier.ha_client.get_device_registry = AsyncMock(side_effect=RuntimeError("boom"))
    await classifier.refresh()
    assert classifier.device_for("light.hexa") == ("d1", "Glide Hexa")


@pytest.mark.asyncio
async def test_name_lookup_failure_warns_once(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    classifier = _make_classifier(manifests=_MANIFESTS, registry=[])
    classifier.ha_client.get_device_registry = AsyncMock(side_effect=RuntimeError("boom"))
    classifier.ha_client.get_config_entries = AsyncMock(return_value=[])
    caplog.set_level(logging.DEBUG, logger="ha_boss.discovery.integration_classifier")
    await classifier.refresh()
    await classifier.refresh()
    warnings = [r for r in caplog.records if "device registry" in r.getMessage()]
    assert [r.levelno for r in warnings] == [logging.WARNING, logging.DEBUG]

    # Each lookup warns for itself, and again after a success
    classifier.ha_client.get_config_entries = AsyncMock(side_effect=RuntimeError("boom"))
    classifier.ha_client.get_device_registry = AsyncMock(return_value=[])
    await classifier.refresh()
    classifier.ha_client.get_device_registry = AsyncMock(side_effect=RuntimeError("boom"))
    caplog.clear()
    await classifier.refresh()
    assert {
        (r.levelno, "device" in r.getMessage())
        for r in caplog.records
        if "Failed" in r.getMessage()
    } == {
        (logging.WARNING, True),
        (logging.DEBUG, False),
    }
