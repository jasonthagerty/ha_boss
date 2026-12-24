"""Entity discovery service for automations, scenes, and scripts."""

import asyncio
import fnmatch
import logging
import time
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, select

from ha_boss.core.config import Config
from ha_boss.core.database import (
    Automation,
    AutomationEntity,
    Database,
    DiscoveryRefresh,
    Scene,
    SceneEntity,
    Script,
    ScriptEntity,
)
from ha_boss.core.exceptions import HomeAssistantNotReadyError
from ha_boss.core.ha_client import HomeAssistantClient
from ha_boss.core.types import EntityUser

logger = logging.getLogger(__name__)


class EntityExtractor:
    """Extract entity references from Home Assistant automation/scene/script configurations.

    This class provides pure functions for extracting entity_id references from
    automation triggers/conditions/actions, scene entity lists, and script sequences.
    """

    @staticmethod
    def extract_from_automation(
        attrs: dict[str, Any],
    ) -> dict[str, list[tuple[str, dict[str, Any]]]]:
        """Extract entity references from automation configuration.

        Args:
            attrs: Automation attributes from Home Assistant state

        Returns:
            Dictionary mapping relationship types to (entity_id, context) tuples:
            {
                "trigger": [(entity_id, context), ...],
                "condition": [(entity_id, context), ...],
                "action": [(entity_id, context), ...]
            }
        """
        result: dict[str, list[tuple[str, dict[str, Any]]]] = {
            "trigger": [],
            "condition": [],
            "action": [],
        }

        # Extract from triggers (modern configs use plural "triggers", legacy "trigger")
        triggers = attrs.get("triggers", attrs.get("trigger", []))
        if isinstance(triggers, dict):
            triggers = [triggers]
        elif not isinstance(triggers, list):
            triggers = []

        for trigger in triggers:
            if not isinstance(trigger, dict):
                continue
            entity_ids = EntityExtractor._extract_entity_ids_recursive(trigger)
            platform = trigger.get("platform") or trigger.get("trigger") or "unknown"
            for entity_id in entity_ids:
                context = {"platform": platform, "config": trigger}
                result["trigger"].append((entity_id, context))

        # Extract from conditions (modern "conditions", legacy "condition")
        conditions = attrs.get("conditions", attrs.get("condition", []))
        if isinstance(conditions, dict):
            conditions = [conditions]
        elif not isinstance(conditions, list):
            conditions = []

        for condition in conditions:
            if not isinstance(condition, dict):
                continue
            entity_ids = EntityExtractor._extract_entity_ids_recursive(condition)
            condition_type = condition.get("condition", "unknown")
            for entity_id in entity_ids:
                context = {"condition_type": condition_type, "config": condition}
                result["condition"].append((entity_id, context))

        # Extract from actions (modern "actions", legacy "action"; steps name their
        # service under "action" in modern configs, "service" in legacy ones)
        actions = attrs.get("actions", attrs.get("action", []))
        if isinstance(actions, dict):
            actions = [actions]
        elif not isinstance(actions, list):
            actions = []

        for idx, action in enumerate(actions):
            if not isinstance(action, dict):
                continue
            entity_ids = EntityExtractor._extract_entity_ids_recursive(action)
            service = action.get("service") or action.get("action") or "unknown"
            for entity_id in entity_ids:
                context = {"service": service, "step": idx, "config": action}
                result["action"].append((entity_id, context))

        return result

    @staticmethod
    def extract_from_scene(attrs: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        """Extract entity references from scene configuration.

        Args:
            attrs: Scene attributes from Home Assistant state

        Returns:
            List of (entity_id, context) tuples
        """
        result: list[tuple[str, dict[str, Any]]] = []

        # Scenes have entity_id list in attributes
        # Also check entities_config for nested configuration
        entity_ids_attr = attrs.get("entity_id", [])
        if isinstance(entity_ids_attr, str):
            entity_ids_attr = [entity_ids_attr]

        for entity_id in entity_ids_attr:
            if isinstance(entity_id, str) and entity_id:
                result.append((entity_id, {"source": "entity_id_list"}))

        # Also extract from entities configuration if present
        entities_config = attrs.get("entities", {})
        if isinstance(entities_config, dict):
            for entity_id, entity_config in entities_config.items():
                if isinstance(entity_id, str) and entity_id:
                    context = {"source": "entities_config", "config": entity_config}
                    result.append((entity_id, context))

        return result

    @staticmethod
    def extract_from_script(attrs: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        """Extract entity references from script configuration.

        Args:
            attrs: Script attributes from Home Assistant state

        Returns:
            List of (entity_id, context) tuples
        """
        result: list[tuple[str, dict[str, Any]]] = []

        # Extract from sequence
        sequence = attrs.get("sequence", [])
        if isinstance(sequence, dict):
            sequence = [sequence]
        elif not isinstance(sequence, list):
            sequence = []

        for idx, step in enumerate(sequence):
            if not isinstance(step, dict):
                continue
            entity_ids = EntityExtractor._extract_entity_ids_recursive(step)
            service = step.get("service", step.get("action", "unknown"))
            for entity_id in entity_ids:
                context = {
                    "sequence_step": idx,
                    "service": service,
                    "config": step,
                }
                result.append((entity_id, context))

        return result

    @staticmethod
    def _extract_entity_ids_recursive(item: Any) -> set[str]:
        """Recursively extract entity_id values from nested dict/list structures.

        This handles all the various places entity_id can appear:
        - Direct "entity_id" field (string or list)
        - Nested "target.entity_id"
        - Nested "data.entity_id"
        - Other nested structures

        Args:
            item: Configuration item to search (dict, list, or primitive)

        Returns:
            Set of entity_id strings found
        """
        entity_ids: set[str] = set()

        if isinstance(item, dict):
            for key, value in item.items():
                if key == "entity_id":
                    # Direct entity_id field
                    if isinstance(value, str) and value:
                        entity_ids.add(value)
                    elif isinstance(value, list):
                        for entity_id in value:
                            if isinstance(entity_id, str) and entity_id:
                                entity_ids.add(entity_id)
                else:
                    # Recurse into nested structures
                    entity_ids.update(EntityExtractor._extract_entity_ids_recursive(value))

        elif isinstance(item, list):
            # Recurse into list items
            for sub_item in item:
                entity_ids.update(EntityExtractor._extract_entity_ids_recursive(sub_item))

        # Filter out invalid entity IDs (must contain a domain separator)
        return {eid for eid in entity_ids if "." in eid}


class EntityDiscoveryService:
    """Service for discovering and tracking entities from automations, scenes, and scripts.

    This service scans Home Assistant automations, scenes, and scripts to automatically
    build a monitored entity set. It extracts entity references, stores relationships
    in the database, and merges with config.yaml patterns.
    """

    def __init__(
        self,
        ha_client: HomeAssistantClient,
        database: Database,
        config: Config,
        on_refreshed: Callable[[list[dict[str, Any]]], Coroutine[Any, Any, None]] | None = None,
    ) -> None:
        """Initialize entity discovery service.

        Args:
            ha_client: Home Assistant API client
            database: Database manager
            config: HA Boss configuration
            on_refreshed: Optional callback run after every successful refresh, with
                the HA state snapshot the monitored set was built from. Used to
                reconcile the state tracker with the new monitored set.
        """
        self.ha_client = ha_client
        self.database = database
        self.config = config
        self.on_refreshed = on_refreshed

        # In-memory state
        self._monitored_set: set[str] = set()
        self._auto_discovered_entities: set[str] = set()
        # Entity -> the automations/scripts/scenes referencing it
        self._used_by: dict[str, tuple[EntityUser, ...]] = {}
        self._refresh_lock = asyncio.Lock()
        self._periodic_task: asyncio.Task[None] | None = None

    async def discover_and_refresh(
        self, trigger_type: str, trigger_source: str | None = None
    ) -> dict[str, int]:
        """Perform full discovery cycle with database persistence.

        Args:
            trigger_type: Type of trigger (startup/manual/periodic/event)
            trigger_source: Source of trigger (optional details)

        Returns:
            Statistics dictionary with counts
        """
        async with self._refresh_lock:
            logger.info(f"Starting discovery refresh (trigger={trigger_type})")
            start_time = time.time()
            stats = {
                "automations_found": 0,
                "scenes_found": 0,
                "scripts_found": 0,
                "entities_discovered": 0,
            }

            try:
                # While HA is starting, /api/states is partial: automations or include
                # matches missing from it would be dropped from the monitored set (and
                # their alerts dismissed). Defer until HA reports RUNNING. A missing
                # 'state' key (older HA versions) is treated as RUNNING.
                ha_state = (await self.ha_client.get_config()).get("state")
                if ha_state is not None and ha_state != "RUNNING":
                    raise HomeAssistantNotReadyError(
                        f"Home Assistant is not running yet (state={ha_state})"
                    )

                # Fetch and process automations, scenes, scripts
                if self.config.monitoring.auto_discovery.enabled:
                    stats["automations_found"] = await self._fetch_and_process_automations()

                    if self.config.monitoring.auto_discovery.include_scenes:
                        stats["scenes_found"] = await self._fetch_and_process_scenes()

                    if self.config.monitoring.auto_discovery.include_scripts:
                        stats["scripts_found"] = await self._fetch_and_process_scripts()

                # Build monitored entity set. The snapshot is also handed to
                # on_refreshed so newly monitored entities start from a current state.
                states = await self.ha_client.get_states()
                await self._build_monitored_set(states)
                stats["entities_discovered"] = len(self._auto_discovered_entities)

                # Record successful refresh
                duration = time.time() - start_time
                await self._record_refresh(
                    trigger_type=trigger_type,
                    trigger_source=trigger_source,
                    stats=stats,
                    duration=duration,
                    success=True,
                )

                logger.info(
                    f"Discovery refresh completed: {stats['automations_found']} automations, "
                    f"{stats['scenes_found']} scenes, {stats['scripts_found']} scripts, "
                    f"{stats['entities_discovered']} entities discovered ({duration:.2f}s)"
                )

            except HomeAssistantNotReadyError as e:
                # Expected while HA restarts: deferred, not a failed refresh
                logger.warning(f"Discovery refresh deferred: {e}")
                raise

            except Exception as e:
                duration = time.time() - start_time
                logger.error(f"Discovery refresh failed: {e}", exc_info=True)

                # Record failed refresh
                await self._record_refresh(
                    trigger_type=trigger_type,
                    trigger_source=trigger_source,
                    stats=stats,
                    duration=duration,
                    success=False,
                    error=str(e),
                )

                raise

            # Still under the lock, so reconciles apply in refresh order. A failing
            # callback doesn't make the refresh itself a failure.
            if self.on_refreshed:
                try:
                    await self.on_refreshed(states)
                except Exception as e:
                    logger.error(f"Error in discovery on_refreshed callback: {e}", exc_info=True)

            return stats

    async def _fetch_and_process_automations(self) -> int:
        """Fetch automations from HA and store in database.

        Returns:
            Number of automations processed
        """
        logger.debug("Fetching automations from Home Assistant")
        states = await self.ha_client.get_states()
        automations = [s for s in states if s.get("entity_id", "").startswith("automation.")]

        # Filter disabled automations if configured
        if self.config.monitoring.auto_discovery.skip_disabled_automations:
            automations = [a for a in automations if a.get("state") == "on"]

        logger.debug(f"Processing {len(automations)} automations")

        # Drop relationships of automations that are gone (or now skipped as disabled).
        # Each remaining automation replaces its own rows in _process_automation, so
        # one whose config fetch fails keeps its previous relationships.
        await self._prune_relationships(
            AutomationEntity,
            AutomationEntity.automation_id,
            [a.get("entity_id", "") for a in automations],
            "automations",
        )

        # Process each automation
        for auto_state in automations:
            await self._process_automation(auto_state)

        return len(automations)

    async def _process_automation(self, auto_state: dict[str, Any]) -> None:
        """Process a single automation and store in database.

        Args:
            auto_state: Automation state from Home Assistant
        """
        entity_id = auto_state.get("entity_id", "")
        if not entity_id:
            return

        attrs = auto_state.get("attributes", {})
        state = auto_state.get("state", "off")

        # State attributes don't carry triggers/conditions/actions — fetch the real
        # config via the REST config API using the automation's config id. Fall back
        # to attributes (empty extraction) if the config can't be fetched.
        config: dict[str, Any] = attrs
        config_id = attrs.get("id")
        if config_id:
            try:
                config = await self.ha_client.get_automation_config(str(config_id))
            except Exception as e:
                # Likely transient: keep its previously discovered entities rather than
                # evicting them (and dismissing their alerts) for one failed fetch.
                logger.warning(
                    f"Could not fetch config for {entity_id} (id={config_id}); keeping its "
                    f"previously discovered entities: {e}"
                )
                # A new automation gets no Automation row until a fetch succeeds; nothing
                # reads that row (monitoring, stats and self-test use the relationships)
                return
        else:
            logger.warning(
                f"{entity_id} has no 'id' attribute; cannot fetch config for entity extraction"
            )

        # Extract entity references
        entity_refs = EntityExtractor.extract_from_automation(config)

        async with self.database.async_session() as session:
            # Query for existing automation by unique key (entity_id)
            result = await session.execute(
                select(Automation).where(
                    Automation.entity_id == entity_id,
                )
            )
            existing = result.scalar_one_or_none()

            # Replace this automation's relationships with the freshly extracted ones
            await session.execute(
                delete(AutomationEntity).where(
                    AutomationEntity.automation_id == entity_id,
                )
            )

            trigger_config = config.get("triggers", config.get("trigger"))
            condition_config = config.get("conditions", config.get("condition"))
            action_config = config.get("actions", config.get("action"))

            if existing:
                # Update existing record
                existing.friendly_name = attrs.get("friendly_name")
                existing.state = state
                existing.mode = attrs.get("mode")
                existing.trigger_config = trigger_config
                existing.condition_config = condition_config
                existing.action_config = action_config
                existing.last_seen = datetime.now(UTC)
            else:
                # Insert new record
                automation = Automation(
                    entity_id=entity_id,
                    friendly_name=attrs.get("friendly_name"),
                    state=state,
                    mode=attrs.get("mode"),
                    trigger_config=trigger_config,
                    condition_config=condition_config,
                    action_config=action_config,
                    discovered_at=datetime.now(UTC),
                    last_seen=datetime.now(UTC),
                )
                session.add(automation)

            # Upsert automation-entity relationships
            for relationship_type, entities in entity_refs.items():
                for entity_ref_id, context in entities:
                    # Query for existing relationship
                    rel_result = await session.execute(
                        select(AutomationEntity).where(
                            AutomationEntity.automation_id == entity_id,
                            AutomationEntity.entity_id == entity_ref_id,
                            AutomationEntity.relationship_type == relationship_type,
                        )
                    )
                    existing_rel = rel_result.scalar_one_or_none()

                    if not existing_rel:
                        relationship = AutomationEntity(
                            automation_id=entity_id,
                            entity_id=entity_ref_id,
                            relationship_type=relationship_type,
                            context=context,
                            discovered_at=datetime.now(UTC),
                        )
                        session.add(relationship)

            await session.commit()

    async def _fetch_and_process_scenes(self) -> int:
        """Fetch scenes from HA and store in database.

        Returns:
            Number of scenes processed
        """
        logger.debug("Fetching scenes from Home Assistant")
        states = await self.ha_client.get_states()
        scenes = [s for s in states if s.get("entity_id", "").startswith("scene.")]

        logger.debug(f"Processing {len(scenes)} scenes")

        # Drop relationships of scenes that are gone; each remaining scene replaces its
        # own rows in _process_scene (scenes carry their entities in their state
        # attributes, so there is no per-scene fetch to fail). An empty list while
        # rows exist is treated as a glitch and keeps them.
        await self._prune_relationships(
            SceneEntity, SceneEntity.scene_id, [s.get("entity_id", "") for s in scenes], "scenes"
        )

        # Process each scene
        for scene_state in scenes:
            await self._process_scene(scene_state)

        return len(scenes)

    async def _process_scene(self, scene_state: dict[str, Any]) -> None:
        """Process a single scene and store in database.

        Args:
            scene_state: Scene state from Home Assistant
        """
        entity_id = scene_state.get("entity_id", "")
        if not entity_id:
            return

        attrs = scene_state.get("attributes", {})

        # Extract entity references
        entity_refs = EntityExtractor.extract_from_scene(attrs)

        async with self.database.async_session() as session:
            # Query for existing scene by unique key (entity_id)
            result = await session.execute(
                select(Scene).where(
                    Scene.entity_id == entity_id,
                )
            )
            existing = result.scalar_one_or_none()

            # Replace this scene's relationships with the freshly extracted ones
            await session.execute(
                delete(SceneEntity).where(
                    SceneEntity.scene_id == entity_id,
                )
            )

            if existing:
                # Update existing record
                existing.friendly_name = attrs.get("friendly_name")
                existing.entities_config = attrs.get("entities")
                existing.last_seen = datetime.now(UTC)
            else:
                # Insert new record
                scene = Scene(
                    entity_id=entity_id,
                    friendly_name=attrs.get("friendly_name"),
                    entities_config=attrs.get("entities"),
                    discovered_at=datetime.now(UTC),
                    last_seen=datetime.now(UTC),
                )
                session.add(scene)

            # Upsert scene-entity relationships
            for entity_ref_id, context in entity_refs:
                # Query for existing relationship
                rel_result = await session.execute(
                    select(SceneEntity).where(
                        SceneEntity.scene_id == entity_id,
                        SceneEntity.entity_id == entity_ref_id,
                    )
                )
                existing_rel = rel_result.scalar_one_or_none()

                if existing_rel:
                    # Update existing
                    existing_rel.target_state = context.get("config", {}).get("state")
                    existing_rel.attributes = context.get("config", {}).get("attributes")
                else:
                    relationship = SceneEntity(
                        scene_id=entity_id,
                        entity_id=entity_ref_id,
                        target_state=context.get("config", {}).get("state"),
                        attributes=context.get("config", {}).get("attributes"),
                        discovered_at=datetime.now(UTC),
                    )
                    session.add(relationship)

            await session.commit()

    async def _fetch_and_process_scripts(self) -> int:
        """Fetch scripts from HA and store in database.

        Returns:
            Number of scripts processed
        """
        logger.debug("Fetching scripts from Home Assistant")
        states = await self.ha_client.get_states()
        scripts = [s for s in states if s.get("entity_id", "").startswith("script.")]

        logger.debug(f"Processing {len(scripts)} scripts")

        # A script's config-store object_id is its registry unique_id, which can
        # differ from the entity_id suffix after a registry rename. Build the map
        # once per refresh so renamed scripts still resolve to their config.
        object_id_map: dict[str, str] = {}
        try:
            registry = await self.ha_client.get_entity_registry()
            object_id_map = {
                entry["entity_id"]: entry["unique_id"]
                for entry in registry
                if entry.get("entity_id", "").startswith("script.") and entry.get("unique_id")
            }
        except Exception as e:
            logger.warning(f"Could not fetch entity registry for script object_ids: {e}")

        # Drop relationships of scripts that are gone; each remaining script replaces
        # its own rows in _process_script (keeping them if its config fetch fails).
        await self._prune_relationships(
            ScriptEntity,
            ScriptEntity.script_id,
            [s.get("entity_id", "") for s in scripts],
            "scripts",
        )

        # Process each script
        for script_state in scripts:
            await self._process_script(script_state, object_id_map)

        return len(scripts)

    async def _prune_relationships(
        self,
        table: type[AutomationEntity] | type[SceneEntity] | type[ScriptEntity],
        item_column: Any,
        item_ids: list[str],
        kind: str,
    ) -> None:
        """Delete the relationship rows for items not in ``item_ids``.

        An empty ``item_ids`` while rows exist is treated as a glitch (a partial or
        empty state list) rather than every item having been deleted: pruning would
        evict all their entities and dismiss their alerts. The rows are kept, with a
        warning.

        Args:
            table: Relationship table (AutomationEntity, SceneEntity or ScriptEntity)
            item_column: Its automation/scene/script id column
            item_ids: Entity IDs of the automations/scenes/scripts HA reported
            kind: "automations", "scenes" or "scripts", for the log
        """
        async with self.database.async_session() as session:
            if not item_ids:
                result = await session.execute(select(table.id).limit(1))
                if result.first() is not None:
                    logger.warning(
                        f"Home Assistant reported no {kind}; keeping the entities discovered "
                        f"from {kind} before (an empty list is more likely a glitch)"
                    )
                return
            await session.execute(delete(table).where(item_column.not_in(item_ids)))
            await session.commit()

    async def _process_script(
        self, script_state: dict[str, Any], object_id_map: dict[str, str] | None = None
    ) -> None:
        """Process a single script and store in database.

        Args:
            script_state: Script state from Home Assistant
            object_id_map: entity_id → config-store object_id (registry unique_id);
                falls back to the entity_id suffix when absent
        """
        entity_id = script_state.get("entity_id", "")
        if not entity_id:
            return

        attrs = script_state.get("attributes", {})

        # State attributes don't carry the sequence — fetch the real config via the
        # REST config API using the script's object id. Fall back to attributes
        # (empty extraction) if the config can't be fetched.
        config: dict[str, Any] = attrs
        object_id = (object_id_map or {}).get(entity_id) or (
            entity_id.split(".", 1)[1] if "." in entity_id else ""
        )
        if object_id:
            try:
                config = await self.ha_client.get_script_config(object_id)
            except Exception as e:
                logger.warning(
                    f"Could not fetch config for {entity_id}; keeping its previously "
                    f"discovered entities: {e}"
                )
                # A new script gets no Script row until a fetch succeeds; nothing reads
                # that row (monitoring, stats and self-test use the relationships)
                return

        # Extract entity references
        entity_refs = EntityExtractor.extract_from_script(config)

        async with self.database.async_session() as session:
            # Query for existing script by unique key (entity_id)
            result = await session.execute(
                select(Script).where(
                    Script.entity_id == entity_id,
                )
            )
            existing = result.scalar_one_or_none()

            # Replace this script's relationships with the freshly extracted ones
            await session.execute(
                delete(ScriptEntity).where(
                    ScriptEntity.script_id == entity_id,
                )
            )

            if existing:
                # Update existing record
                existing.friendly_name = attrs.get("friendly_name")
                existing.mode = attrs.get("mode")
                existing.sequence_config = config.get("sequence")
                existing.last_seen = datetime.now(UTC)
            else:
                # Insert new record
                script = Script(
                    entity_id=entity_id,
                    friendly_name=attrs.get("friendly_name"),
                    mode=attrs.get("mode"),
                    sequence_config=config.get("sequence"),
                    discovered_at=datetime.now(UTC),
                    last_seen=datetime.now(UTC),
                )
                session.add(script)

            # Upsert script-entity relationships
            for entity_ref_id, context in entity_refs:
                # Query for existing relationship (unique by script_id, entity_id)
                rel_result = await session.execute(
                    select(ScriptEntity).where(
                        ScriptEntity.script_id == entity_id,
                        ScriptEntity.entity_id == entity_ref_id,
                    )
                )
                existing_rel = rel_result.scalar_one_or_none()

                if existing_rel:
                    # Update existing
                    existing_rel.sequence_step = context.get("sequence_step")
                    existing_rel.action_type = context.get("service")
                    existing_rel.context = context
                else:
                    relationship = ScriptEntity(
                        script_id=entity_id,
                        entity_id=entity_ref_id,
                        sequence_step=context.get("sequence_step"),
                        action_type=context.get("service"),
                        context=context,
                        discovered_at=datetime.now(UTC),
                    )
                    session.add(relationship)

            await session.commit()

    async def _build_monitored_set(self, states: list[dict[str, Any]]) -> None:
        """Build final monitored entity set from auto-discovered + config patterns.

        Formula: (auto_discovered ∪ config.include) - config.exclude, auto_discovered
        being the entities referenced by automations, and by scripts and scenes when
        ``include_scripts`` / ``include_scenes`` are on.

        Args:
            states: Current HA state snapshot, matched against config.include
        """
        # Get all auto-discovered entities from database, with what references them
        auto_discovered: set[str] = set()
        used_by: dict[str, set[EntityUser]] = {}
        discovery = self.config.monitoring.auto_discovery
        sources: list[tuple[str, Any, Any, Any]] = [
            ("automation", AutomationEntity.entity_id, AutomationEntity.automation_id, Automation),
        ]
        # A source turned off isn't refreshed, so its rows are left as they were: skip
        # them (they're refreshed when it's turned back on)
        if discovery.include_scripts:
            sources.append(("script", ScriptEntity.entity_id, ScriptEntity.script_id, Script))
        if discovery.include_scenes:
            sources.append(("scene", SceneEntity.entity_id, SceneEntity.scene_id, Scene))

        async with self.database.async_session() as session:
            for kind, entity_column, item_column, item_table in sources:
                result = await session.execute(
                    select(entity_column, item_column, item_table.friendly_name)
                    .outerjoin(item_table, item_table.entity_id == item_column)
                    .distinct()
                )
                for entity_id, item_id, name in result.all():
                    auto_discovered.add(entity_id)
                    # No friendly name: "scene.movie_night" -> "Movie Night"
                    name = name or item_id.split(".", 1)[-1].replace("_", " ").title()
                    used_by.setdefault(entity_id, set()).add(EntityUser(kind, item_id, name))

        self._auto_discovered_entities = auto_discovered
        self._used_by = {entity_id: tuple(users) for entity_id, users in used_by.items()}

        monitored = auto_discovered.copy()

        # Apply config.include patterns (ADD to auto-discovered). Matching needs the
        # current entity list, fetched on every refresh so newly created entities that
        # match a pattern are picked up on the next periodic/reload refresh.
        included: set[str] = set()
        include_patterns = self.config.monitoring.include
        if include_patterns:
            for state in states:
                entity_id = state.get("entity_id")
                if isinstance(entity_id, str) and any(
                    fnmatch.fnmatch(entity_id, pattern) for pattern in include_patterns
                ):
                    included.add(entity_id)
            monitored |= included

        # Apply config.exclude patterns (REMOVE; wins over include)
        excluded: set[str] = set()
        for pattern in self.config.monitoring.exclude:
            excluded.update(
                entity_id for entity_id in monitored if fnmatch.fnmatch(entity_id, pattern)
            )

        monitored -= excluded

        self._monitored_set = monitored
        logger.debug(
            f"Built monitored set: {len(auto_discovered)} auto-discovered, "
            f"{len(included - auto_discovered)} added by include, "
            f"{len(excluded)} excluded, {len(monitored)} final"
        )

    async def _record_refresh(
        self,
        trigger_type: str,
        trigger_source: str | None,
        stats: dict[str, int],
        duration: float,
        success: bool,
        error: str | None = None,
    ) -> None:
        """Record discovery refresh in database.

        Args:
            trigger_type: Type of trigger
            trigger_source: Source of trigger
            stats: Discovery statistics
            duration: Duration in seconds
            success: Whether refresh succeeded
            error: Error message if failed
        """
        async with self.database.async_session() as session:
            refresh = DiscoveryRefresh(
                trigger_type=trigger_type,
                trigger_source=trigger_source,
                automations_found=stats["automations_found"],
                scenes_found=stats["scenes_found"],
                scripts_found=stats["scripts_found"],
                entities_discovered=stats["entities_discovered"],
                duration_seconds=duration,
                timestamp=datetime.now(UTC),
                success=success,
                error_message=error,
            )
            session.add(refresh)
            await session.commit()

    def is_entity_monitored(self, entity_id: str) -> bool:
        """Check if entity is in the monitored set.

        Args:
            entity_id: Entity to check

        Returns:
            True if entity should be monitored
        """
        # If auto-discovery is disabled, return True (defer to StateTracker filtering)
        if not self.config.monitoring.auto_discovery.enabled:
            return True

        return entity_id in self._monitored_set

    def used_by(self, entity_id: str) -> tuple[EntityUser, ...]:
        """The automations, scripts and scenes that reference an entity.

        As of the last discovery refresh; sync, so the health monitor can call it
        when it builds an alert.

        Args:
            entity_id: Entity to look up

        Returns:
            The automations, scripts and scenes referencing it, in no particular order
        """
        return self._used_by.get(entity_id, ())

    def get_monitored_entities(self) -> set[str]:
        """Get current monitored entity set.

        Returns:
            Set of entity IDs to monitor
        """
        return self._monitored_set.copy()

    async def start_periodic_refresh(self, interval_seconds: int) -> None:
        """Start periodic discovery refresh background task.

        Args:
            interval_seconds: Refresh interval (0 = disabled)
        """
        if interval_seconds <= 0:
            logger.info("Periodic discovery refresh disabled (interval=0)")
            return

        if self._periodic_task and not self._periodic_task.done():
            logger.warning("Periodic refresh already running")
            return

        logger.info(f"Starting periodic discovery refresh (interval={interval_seconds}s)")

        async def refresh_loop() -> None:
            while True:
                try:
                    await asyncio.sleep(interval_seconds)
                    await self.discover_and_refresh(
                        trigger_type="periodic", trigger_source="background_task"
                    )
                except asyncio.CancelledError:
                    logger.info("Periodic refresh task cancelled")
                    break
                except HomeAssistantNotReadyError:
                    pass  # discover_and_refresh logged it as a warning; retried next interval
                except Exception as e:
                    logger.error(f"Periodic refresh failed: {e}", exc_info=True)
                    # Continue running despite errors

        self._periodic_task = asyncio.create_task(refresh_loop())

    async def stop_periodic_refresh(self) -> None:
        """Stop periodic discovery refresh background task."""
        if self._periodic_task and not self._periodic_task.done():
            logger.info("Stopping periodic discovery refresh")
            self._periodic_task.cancel()
            try:
                await self._periodic_task
            except asyncio.CancelledError:
                # Swallow the task's own cancellation, not one aimed at the caller
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise
            self._periodic_task = None

    async def get_automations_for_entity(self, entity_id: str) -> list[dict[str, Any]]:
        """Get all automations that use a specific entity.

        Args:
            entity_id: Entity to search for

        Returns:
            List of automation details with relationship info
        """
        results: list[dict[str, Any]] = []

        async with self.database.async_session() as session:
            # Query automation-entity relationships
            query = (
                select(Automation, AutomationEntity)
                .join(AutomationEntity, Automation.entity_id == AutomationEntity.automation_id)
                .where(AutomationEntity.entity_id == entity_id)
            )

            result = await session.execute(query)
            for automation, relationship in result.all():
                results.append(
                    {
                        "automation_id": automation.entity_id,
                        "friendly_name": automation.friendly_name,
                        "state": automation.state,
                        "relationship_type": relationship.relationship_type,
                        "context": relationship.context,
                    }
                )

        return results
