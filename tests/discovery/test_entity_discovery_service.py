"""Tests for EntityDiscoveryService config fetching and relationship persistence.

Regression tests for the scenes-only discovery bug: automation and script entity
references must come from the REST config API (state attributes never carry
triggers/conditions/actions/sequence), and the junction tables must actually get
rows when automations/scripts reference entities.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select

from ha_boss.core.config import Config
from ha_boss.core.database import (
    AutomationEntity,
    DiscoveryRefresh,
    ScriptEntity,
    init_database,
)
from ha_boss.core.exceptions import HomeAssistantNotReadyError
from ha_boss.core.types import EntityUser
from ha_boss.discovery.entity_discovery import EntityDiscoveryService


@pytest.fixture
def config() -> Config:
    """Minimal config for discovery tests."""
    return Config(home_assistant={"url": "http://localhost:8123", "token": "test_token"})


@pytest.fixture
def ha_client() -> MagicMock:
    """Mock HA client with async API methods."""
    client = MagicMock()
    client.get_states = AsyncMock(return_value=[])
    client.get_config = AsyncMock(return_value={"state": "RUNNING"})
    client.get_automation_config = AsyncMock()
    client.get_script_config = AsyncMock()
    client.get_entity_registry = AsyncMock(return_value=[])
    return client


AUTOMATION_STATE = {
    "entity_id": "automation.family_room_display_control",
    "state": "on",
    "attributes": {
        "id": "1747334278571",
        "friendly_name": "Family Room - Display Control",
        "mode": "restart",
    },
}

MODERN_AUTOMATION_CONFIG = {
    "id": "1747334278571",
    "alias": "Family Room - Display Control",
    "mode": "restart",
    "triggers": [
        {"trigger": "state", "entity_id": "media_player.family_room_appletv", "to": "playing"},
    ],
    "conditions": [
        {"condition": "state", "entity_id": "sensor.sync_box_hdmi4_status", "state": "linked"},
    ],
    "actions": [
        {"action": "light.turn_off", "target": {"entity_id": "light.family_room"}},
    ],
}


@pytest.mark.asyncio
async def test_process_automation_fetches_config_and_persists_relationships(
    tmp_path, config, ha_client
) -> None:
    """Automation entity refs come from the fetched config, not state attributes."""
    db = await init_database(tmp_path / "test.db")
    try:
        ha_client.get_states = AsyncMock(return_value=[AUTOMATION_STATE])
        ha_client.get_automation_config = AsyncMock(return_value=MODERN_AUTOMATION_CONFIG)

        service = EntityDiscoveryService(ha_client, db, config)
        count = await service._fetch_and_process_automations()

        assert count == 1
        ha_client.get_automation_config.assert_awaited_once_with("1747334278571")

        async with db.async_session() as session:
            result = await session.execute(select(AutomationEntity.entity_id).distinct())
            entity_ids = {row[0] for row in result.all()}

        assert entity_ids == {
            "media_player.family_room_appletv",
            "sensor.sync_box_hdmi4_status",
            "light.family_room",
        }
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_process_automation_without_config_id_persists_nothing(
    tmp_path, config, ha_client
) -> None:
    """An automation without an 'id' attribute cannot be config-fetched."""
    db = await init_database(tmp_path / "test.db")
    try:
        state = {
            "entity_id": "automation.yaml_no_id",
            "state": "on",
            "attributes": {"friendly_name": "YAML automation"},
        }
        ha_client.get_states = AsyncMock(return_value=[state])

        service = EntityDiscoveryService(ha_client, db, config)
        count = await service._fetch_and_process_automations()

        assert count == 1
        ha_client.get_automation_config.assert_not_awaited()

        async with db.async_session() as session:
            result = await session.execute(select(AutomationEntity))
            assert result.scalars().all() == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_process_automation_survives_config_fetch_error(tmp_path, config, ha_client) -> None:
    """A failed config fetch degrades to no relationships without aborting the refresh."""
    db = await init_database(tmp_path / "test.db")
    try:
        ha_client.get_states = AsyncMock(return_value=[AUTOMATION_STATE])
        ha_client.get_automation_config = AsyncMock(side_effect=RuntimeError("boom"))

        service = EntityDiscoveryService(ha_client, db, config)
        count = await service._fetch_and_process_automations()

        assert count == 1
        async with db.async_session() as session:
            result = await session.execute(select(AutomationEntity))
            assert result.scalars().all() == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_process_script_fetches_config_and_persists_relationships(
    tmp_path, config, ha_client
) -> None:
    """Script entity refs come from the fetched config's sequence."""
    db = await init_database(tmp_path / "test.db")
    try:
        state = {
            "entity_id": "script.family_room_tv_on",
            "state": "off",
            "attributes": {"friendly_name": "Family Room - TV On", "mode": "single"},
        }
        script_config = {
            "alias": "Family Room - TV On",
            "mode": "single",
            "sequence": [
                {
                    "if": [
                        {
                            "condition": "state",
                            "entity_id": "media_player.lg_webos_tv_oled65c8pua",
                            "state": ["off", "unavailable"],
                        }
                    ],
                    "then": [{"action": "wake_on_lan.send_magic_packet", "data": {"mac": "x"}}],
                }
            ],
        }
        ha_client.get_states = AsyncMock(return_value=[state])
        ha_client.get_script_config = AsyncMock(return_value=script_config)

        service = EntityDiscoveryService(ha_client, db, config)
        count = await service._fetch_and_process_scripts()

        assert count == 1
        ha_client.get_script_config.assert_awaited_once_with("family_room_tv_on")

        async with db.async_session() as session:
            result = await session.execute(select(ScriptEntity.entity_id).distinct())
            entity_ids = {row[0] for row in result.all()}

        assert entity_ids == {"media_player.lg_webos_tv_oled65c8pua"}
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_process_script_uses_registry_unique_id_for_renamed_script(
    tmp_path, config, ha_client
) -> None:
    """A renamed script's config lives under its registry unique_id, not its entity_id."""
    db = await init_database(tmp_path / "test.db")
    try:
        state = {
            "entity_id": "script.run_the_vacuum",
            "state": "off",
            "attributes": {"friendly_name": "Cleaning - Run All Vacuums"},
        }
        ha_client.get_states = AsyncMock(return_value=[state])
        ha_client.get_entity_registry = AsyncMock(
            return_value=[
                {"entity_id": "script.run_the_vacuum", "unique_id": "run_the_vacume"},
                {"entity_id": "light.unrelated", "unique_id": "xyz"},
            ]
        )
        ha_client.get_script_config = AsyncMock(
            return_value={
                "sequence": [{"action": "vacuum.start", "target": {"entity_id": "vacuum.roo"}}]
            }
        )

        service = EntityDiscoveryService(ha_client, db, config)
        count = await service._fetch_and_process_scripts()

        assert count == 1
        ha_client.get_script_config.assert_awaited_once_with("run_the_vacume")

        async with db.async_session() as session:
            result = await session.execute(select(ScriptEntity.entity_id).distinct())
            entity_ids = {row[0] for row in result.all()}

        assert entity_ids == {"vacuum.roo"}
    finally:
        await db.close()


def _state(entity_id: str) -> dict[str, object]:
    return {"entity_id": entity_id, "state": "on", "attributes": {}}


@pytest.mark.asyncio
async def test_include_adds_unreferenced_entities_and_exclude_wins(tmp_path, ha_client) -> None:
    """monitored = (auto_discovered ∪ include matches) − exclude matches."""
    config = Config(
        home_assistant={"url": "http://localhost:8123", "token": "test_token"},
        monitoring={
            "include": ["input_boolean.*", "sensor.manual"],
            "exclude": ["input_boolean.noisy", "sensor.sync_box_*"],
        },
    )
    db = await init_database(tmp_path / "test.db")
    try:
        ha_client.get_states = AsyncMock(
            return_value=[
                AUTOMATION_STATE,
                _state("input_boolean.guest_mode"),
                _state("input_boolean.noisy"),
                _state("sensor.manual"),
                _state("sensor.unreferenced"),
            ]
        )
        ha_client.get_automation_config = AsyncMock(return_value=MODERN_AUTOMATION_CONFIG)

        service = EntityDiscoveryService(ha_client, db, config)
        await service.discover_and_refresh(trigger_type="startup")

        assert service.get_monitored_entities() == {
            # auto-discovered from the automation
            "media_player.family_room_appletv",
            "light.family_room",
            # added by include although no automation references them
            "input_boolean.guest_mode",
            "sensor.manual",
        }
        # exclude beats both include (input_boolean.noisy) and discovery (sync box)
        assert not service.is_entity_monitored("input_boolean.noisy")
        assert not service.is_entity_monitored("sensor.sync_box_hdmi4_status")
        assert not service.is_entity_monitored("sensor.unreferenced")
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_include_picks_up_new_matching_entities_on_refresh(tmp_path, ha_client) -> None:
    """An entity created after startup that matches include joins on the next refresh."""
    config = Config(
        home_assistant={"url": "http://localhost:8123", "token": "test_token"},
        monitoring={"include": ["input_boolean.*"]},
    )
    db = await init_database(tmp_path / "test.db")
    try:
        ha_client.get_states = AsyncMock(return_value=[_state("input_boolean.a")])
        service = EntityDiscoveryService(ha_client, db, config)
        await service.discover_and_refresh(trigger_type="startup")
        assert service.get_monitored_entities() == {"input_boolean.a"}

        ha_client.get_states = AsyncMock(
            return_value=[_state("input_boolean.a"), _state("input_boolean.b")]
        )
        await service.discover_and_refresh(trigger_type="periodic")
        assert service.get_monitored_entities() == {"input_boolean.a", "input_boolean.b"}
    finally:
        await db.close()


async def _related(db, table) -> set[str]:
    async with db.async_session() as session:
        result = await session.execute(select(table.entity_id).distinct())
        return {row[0] for row in result.all()}


OTHER_AUTOMATION_STATE = {
    "entity_id": "automation.other",
    "state": "on",
    "attributes": {"id": "other"},
}

MODERN_AUTOMATION_ENTITIES = {
    "media_player.family_room_appletv",
    "sensor.sync_box_hdmi4_status",
    "light.family_room",
}


@pytest.mark.asyncio
async def test_failed_automation_fetch_keeps_previous_relationships(
    tmp_path, config, ha_client
) -> None:
    """One timed-out config fetch must not drop (and so evict) that automation's entities."""
    db = await init_database(tmp_path / "test.db")
    try:
        ha_client.get_states = AsyncMock(return_value=[AUTOMATION_STATE])
        ha_client.get_automation_config = AsyncMock(return_value=MODERN_AUTOMATION_CONFIG)
        service = EntityDiscoveryService(ha_client, db, config)
        await service._fetch_and_process_automations()

        ha_client.get_automation_config = AsyncMock(side_effect=TimeoutError("slow HA"))
        assert await service._fetch_and_process_automations() == 1  # still counted

        assert await _related(db, AutomationEntity) == MODERN_AUTOMATION_ENTITIES
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_automation_relationships_follow_config_and_removal(
    tmp_path, config, ha_client
) -> None:
    """A changed config replaces the automation's rows; a removed automation's rows go."""
    db = await init_database(tmp_path / "test.db")
    try:
        ha_client.get_states = AsyncMock(return_value=[AUTOMATION_STATE])
        ha_client.get_automation_config = AsyncMock(return_value=MODERN_AUTOMATION_CONFIG)
        service = EntityDiscoveryService(ha_client, db, config)
        await service._fetch_and_process_automations()

        ha_client.get_automation_config = AsyncMock(
            return_value={
                "id": "1747334278571",
                "triggers": [{"trigger": "state", "entity_id": "light.family_room"}],
            }
        )
        await service._fetch_and_process_automations()
        assert await _related(db, AutomationEntity) == {"light.family_room"}

        # Automation deleted (another one remains)
        ha_client.get_states = AsyncMock(return_value=[OTHER_AUTOMATION_STATE])
        ha_client.get_automation_config = AsyncMock(return_value={"triggers": []})
        await service._fetch_and_process_automations()
        assert await _related(db, AutomationEntity) == set()
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_failed_script_fetch_keeps_previous_relationships(
    tmp_path, config, ha_client
) -> None:
    db = await init_database(tmp_path / "test.db")
    try:
        state = {"entity_id": "script.vacuum", "state": "off", "attributes": {}}
        ha_client.get_states = AsyncMock(return_value=[state])
        ha_client.get_script_config = AsyncMock(
            return_value={
                "sequence": [{"action": "vacuum.start", "target": {"entity_id": "vacuum.roo"}}]
            }
        )
        service = EntityDiscoveryService(ha_client, db, config)
        await service._fetch_and_process_scripts()

        ha_client.get_script_config = AsyncMock(side_effect=TimeoutError("slow HA"))
        assert await service._fetch_and_process_scripts() == 1  # still counted
        assert await _related(db, ScriptEntity) == {"vacuum.roo"}

        # Script deleted (another one remains)
        ha_client.get_states = AsyncMock(
            return_value=[{"entity_id": "script.other", "state": "off", "attributes": {}}]
        )
        ha_client.get_script_config = AsyncMock(return_value={"sequence": []})
        await service._fetch_and_process_scripts()
        assert await _related(db, ScriptEntity) == set()
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_refresh_deferred_while_ha_is_starting(tmp_path, ha_client) -> None:
    """A partial /api/states during an HA restart must not shrink the monitored set."""
    config = Config(
        home_assistant={"url": "http://localhost:8123", "token": "test_token"},
        monitoring={"include": ["input_boolean.*"]},
    )
    db = await init_database(tmp_path / "test.db")
    try:
        on_refreshed = AsyncMock()
        ha_client.get_states = AsyncMock(return_value=[_state("input_boolean.a")])
        service = EntityDiscoveryService(ha_client, db, config, on_refreshed=on_refreshed)
        await service.discover_and_refresh(trigger_type="startup")
        assert service.get_monitored_entities() == {"input_boolean.a"}

        ha_client.get_config = AsyncMock(return_value={"state": "STARTING"})
        ha_client.get_states = AsyncMock(return_value=[])  # not loaded yet
        with pytest.raises(HomeAssistantNotReadyError, match="not running"):
            await service.discover_and_refresh(trigger_type="periodic")

        assert service.get_monitored_entities() == {"input_boolean.a"}
        on_refreshed.assert_awaited_once()  # only for the successful refresh
        # Deferred, not recorded as a failed refresh
        async with db.async_session() as session:
            result = await session.execute(select(DiscoveryRefresh.success))
            assert [row[0] for row in result.all()] == [True]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_empty_automation_and_script_lists_keep_relationships(
    tmp_path, config, ha_client, caplog
) -> None:
    """HA reporting NO automations/scripts is treated as a glitch, not a mass deletion."""
    db = await init_database(tmp_path / "test.db")
    try:
        script = {"entity_id": "script.vacuum", "state": "off", "attributes": {}}
        ha_client.get_states = AsyncMock(return_value=[AUTOMATION_STATE, script])
        ha_client.get_automation_config = AsyncMock(return_value=MODERN_AUTOMATION_CONFIG)
        ha_client.get_script_config = AsyncMock(
            return_value={
                "sequence": [{"action": "vacuum.start", "target": {"entity_id": "vacuum.roo"}}]
            }
        )
        service = EntityDiscoveryService(ha_client, db, config)
        await service.discover_and_refresh(trigger_type="startup")
        before = service.get_monitored_entities()

        ha_client.get_states = AsyncMock(return_value=[])
        with caplog.at_level("WARNING"):
            await service.discover_and_refresh(trigger_type="periodic")

        assert await _related(db, AutomationEntity) == MODERN_AUTOMATION_ENTITIES
        assert await _related(db, ScriptEntity) == {"vacuum.roo"}
        assert service.get_monitored_entities() == before
        assert "reported no automations" in caplog.text
        assert "reported no scripts" in caplog.text
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_no_warning_when_there_never_were_scripts(
    tmp_path, config, ha_client, caplog
) -> None:
    db = await init_database(tmp_path / "test.db")
    try:
        service = EntityDiscoveryService(ha_client, db, config)
        with caplog.at_level("WARNING"):
            await service.discover_and_refresh(trigger_type="periodic")

        assert "reported no" not in caplog.text
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_empty_scene_list_keeps_relationships(tmp_path, config, ha_client, caplog) -> None:
    from ha_boss.core.database import SceneEntity

    db = await init_database(tmp_path / "test.db")
    try:
        scene = {
            "entity_id": "scene.movie",
            "state": "scening",
            "attributes": {"entity_id": ["light.tv_backlight"]},
        }
        ha_client.get_states = AsyncMock(return_value=[scene])
        service = EntityDiscoveryService(ha_client, db, config)
        await service._fetch_and_process_scenes()
        before = await _related(db, SceneEntity)
        assert before  # the scene's light was discovered

        ha_client.get_states = AsyncMock(return_value=[])
        with caplog.at_level("WARNING"):
            await service._fetch_and_process_scenes()

        assert await _related(db, SceneEntity) == before
        assert "reported no scenes" in caplog.text
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_periodic_refresh_not_ready_logs_no_error(
    tmp_path, config, ha_client, caplog
) -> None:
    """The periodic loop leaves the not-RUNNING deferral at the WARNING it logs itself."""
    import asyncio

    from ha_boss.core.exceptions import HomeAssistantNotReadyError

    db = await init_database(tmp_path / "test.db")
    try:
        service = EntityDiscoveryService(ha_client, db, config)
        calls = 0

        async def not_ready(**_kwargs: object) -> None:
            nonlocal calls
            calls += 1
            raise HomeAssistantNotReadyError("Home Assistant is not running yet")

        service.discover_and_refresh = not_ready  # type: ignore[method-assign]
        with caplog.at_level("DEBUG"):
            await service.start_periodic_refresh(1)
            while calls < 1:
                await asyncio.sleep(0.05)
            await service.stop_periodic_refresh()

        assert not [r for r in caplog.records if r.levelname == "ERROR" or r.exc_info]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_entity_dropped_from_scene_leaves_monitored_set(tmp_path, config, ha_client) -> None:
    """A scene that still exists but no longer includes an entity stops monitoring it."""
    db = await init_database(tmp_path / "test.db")
    try:
        scene = {
            "entity_id": "scene.movie",
            "state": "scening",
            "attributes": {"entity_id": ["light.tv_backlight", "light.lamp"]},
        }
        ha_client.get_states = AsyncMock(return_value=[scene])
        service = EntityDiscoveryService(ha_client, db, config)
        await service.discover_and_refresh(trigger_type="startup")
        assert {"light.tv_backlight", "light.lamp"} <= service.get_monitored_entities()

        scene = {**scene, "attributes": {"entity_id": ["light.tv_backlight"]}}
        ha_client.get_states = AsyncMock(return_value=[scene])
        await service.discover_and_refresh(trigger_type="event")

        assert "light.lamp" not in service.get_monitored_entities()
        assert "light.tv_backlight" in service.get_monitored_entities()
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_used_by_names_the_automations_and_scenes_using_an_entity(
    tmp_path, config, ha_client
) -> None:
    db = await init_database(tmp_path / "test.db")
    try:
        scene = {
            "entity_id": "scene.movie_night",
            "state": "scening",
            "attributes": {"entity_id": ["light.family_room"]},  # no friendly_name
        }
        # A renamed script: its config is fetched by registry unique_id
        script = {
            "entity_id": "script.run_the_vacuum",
            "state": "off",
            "attributes": {"friendly_name": "Cleaning - Run All Vacuums"},
        }
        ha_client.get_states = AsyncMock(return_value=[AUTOMATION_STATE, scene, script])
        ha_client.get_automation_config = AsyncMock(return_value=MODERN_AUTOMATION_CONFIG)
        ha_client.get_entity_registry = AsyncMock(
            return_value=[{"entity_id": "script.run_the_vacuum", "unique_id": "run_the_vacume"}]
        )
        ha_client.get_script_config = AsyncMock(
            return_value={
                "sequence": [
                    {"action": "light.turn_on", "target": {"entity_id": "light.family_room"}}
                ]
            }
        )
        service = EntityDiscoveryService(ha_client, db, config)
        await service.discover_and_refresh(trigger_type="startup")

        display = EntityUser(
            "automation", "automation.family_room_display_control", "Family Room - Display Control"
        )
        assert set(service.used_by("light.family_room")) == {
            display,
            EntityUser("script", "script.run_the_vacuum", "Cleaning - Run All Vacuums"),
            EntityUser("scene", "scene.movie_night", "Movie Night"),
        }
        # Trigger, condition and action uses of one automation count once
        assert service.used_by("media_player.family_room_appletv") == (display,)
        assert service.used_by("light.unused") == ()

        scene = {**scene, "attributes": {"entity_id": ["light.lamp"]}}
        ha_client.get_states = AsyncMock(return_value=[AUTOMATION_STATE, scene, script])
        await service.discover_and_refresh(trigger_type="event")
        assert "scene" not in {u.kind for u in service.used_by("light.family_room")}
    finally:
        await db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["scenes", "scripts"])
async def test_source_turned_off_stops_monitoring_and_naming_its_entities(
    tmp_path, config, ha_client, source
) -> None:
    """Its rows are left over (the source isn't refreshed any more), so they're skipped."""
    db = await init_database(tmp_path / "test.db")
    try:
        scene = {
            "entity_id": "scene.movie",
            "state": "scening",
            "attributes": {"entity_id": ["light.tv_backlight"]},
        }
        script = {
            "entity_id": "script.vacuum",
            "state": "off",
            "attributes": {"friendly_name": "Vacuum"},
        }
        ha_client.get_states = AsyncMock(return_value=[scene, script])
        ha_client.get_script_config = AsyncMock(
            return_value={"sequence": [{"action": "vacuum.start", "entity_id": "vacuum.roo"}]}
        )
        service = EntityDiscoveryService(ha_client, db, config)
        await service.discover_and_refresh(trigger_type="startup")
        entity = "light.tv_backlight" if source == "scenes" else "vacuum.roo"
        assert entity in service.get_monitored_entities()

        setattr(config.monitoring.auto_discovery, f"include_{source}", False)
        await service.discover_and_refresh(trigger_type="periodic")
        assert entity not in service.get_monitored_entities()
        assert service.used_by(entity) == ()
        # The other source is unaffected
        other = "vacuum.roo" if source == "scenes" else "light.tv_backlight"
        assert other in service.get_monitored_entities()

        setattr(config.monitoring.auto_discovery, f"include_{source}", True)
        await service.discover_and_refresh(trigger_type="periodic")
        assert entity in service.get_monitored_entities()
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_stop_periodic_refresh_propagates_its_own_cancellation(config, ha_client) -> None:
    """stop_periodic_refresh() swallows the loop's CancelledError, not its caller's."""
    service = EntityDiscoveryService(ha_client, MagicMock(), config)
    release = asyncio.Event()

    async def slow_to_die() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await release.wait()
            raise

    service._periodic_task = asyncio.create_task(slow_to_die())
    await asyncio.sleep(0)

    stopper = asyncio.create_task(service.stop_periodic_refresh())
    await asyncio.sleep(0)
    stopper.cancel()
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(stopper, return_exceptions=True)

    assert stopper.cancelled()
