"""Generate the v12 database fixtures used by tests/core/test_migrations.py.

The fixtures are plain-SQL snapshots of databases written by HA Boss before the schema
was squashed into v13. The code that wrote them (create_all against the v12 ORM, and
the v3-v12 migration chain) no longer exists in this tree, so this script must run
against the last commit that still has it, f63bc3c::

    git worktree add /tmp/ha_boss_v12 f63bc3c
    PYTHONPATH=/tmp/ha_boss_v12 TZ=UTC python tests/core/fixtures/generate_v12_fixtures.py

It writes, next to itself:

- db_v12_fresh.sql: a fresh install (init_database: create_all + stamp v12).
- db_v12_upgraded.sql: a database created with the v2 schema (the oldest schema the
  old migration tests could construct; DDL below, from the v2 ORM at d95088b^), seeded,
  then upgraded by init_database through migrations v3-v12. It keeps every legacy
  table the chain created and the v3 table shapes (AUTOINCREMENT, DEFAULT 'default').

Both are seeded with rows in every table the v13 schema keeps, under instance 'default'
and under a second instance 'upstairs' (some with the same entity ids, which the old
(instance_id, entity_id) unique indexes allowed), plus rows in legacy tables.
"""

import asyncio
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

from ha_boss.core.database import CURRENT_DB_VERSION, init_database

# The v2 schema, as the v2 ORM's create_all wrote it.
V2_SCHEMA = """
CREATE TABLE schema_version (
    id INTEGER NOT NULL,
    version INTEGER NOT NULL,
    applied_at DATETIME NOT NULL,
    description VARCHAR(255),
    PRIMARY KEY (id),
    UNIQUE (version)
);
CREATE TABLE entities (
    entity_id VARCHAR(255) NOT NULL,
    domain VARCHAR(50) NOT NULL,
    friendly_name VARCHAR(255),
    device_id VARCHAR(255),
    integration_id VARCHAR(255),
    last_seen DATETIME NOT NULL,
    last_state VARCHAR(255),
    is_monitored BOOLEAN NOT NULL,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (entity_id)
);
CREATE INDEX ix_entities_domain ON entities (domain);
CREATE INDEX ix_entities_device_id ON entities (device_id);
CREATE INDEX ix_entities_integration_id ON entities (integration_id);
CREATE TABLE health_events (
    id INTEGER NOT NULL,
    entity_id VARCHAR(255) NOT NULL,
    event_type VARCHAR(50) NOT NULL,
    timestamp DATETIME NOT NULL,
    details JSON,
    PRIMARY KEY (id)
);
CREATE INDEX ix_health_events_timestamp ON health_events (timestamp);
CREATE INDEX ix_health_events_event_type ON health_events (event_type);
CREATE INDEX ix_health_events_entity_id ON health_events (entity_id);
CREATE TABLE healing_actions (
    id INTEGER NOT NULL,
    entity_id VARCHAR(255) NOT NULL,
    integration_id VARCHAR(255),
    action VARCHAR(100) NOT NULL,
    attempt_number INTEGER NOT NULL,
    timestamp DATETIME NOT NULL,
    success BOOLEAN NOT NULL,
    error TEXT,
    duration_seconds FLOAT,
    PRIMARY KEY (id)
);
CREATE INDEX ix_healing_actions_timestamp ON healing_actions (timestamp);
CREATE INDEX ix_healing_actions_entity_id ON healing_actions (entity_id);
CREATE INDEX ix_healing_actions_integration_id ON healing_actions (integration_id);
CREATE TABLE integrations (
    entry_id VARCHAR(255) NOT NULL,
    domain VARCHAR(100) NOT NULL,
    title VARCHAR(255) NOT NULL,
    source VARCHAR(50),
    entity_ids TEXT,
    is_discovered BOOLEAN NOT NULL,
    disabled BOOLEAN NOT NULL,
    last_successful_reload DATETIME,
    consecutive_failures INTEGER NOT NULL,
    circuit_breaker_open_until DATETIME,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (entry_id)
);
CREATE INDEX ix_integrations_domain ON integrations (domain);
CREATE TABLE state_history (
    id INTEGER NOT NULL,
    entity_id VARCHAR(255) NOT NULL,
    old_state VARCHAR(255),
    new_state VARCHAR(255) NOT NULL,
    timestamp DATETIME NOT NULL,
    context JSON,
    PRIMARY KEY (id)
);
CREATE INDEX ix_state_history_timestamp ON state_history (timestamp);
CREATE INDEX ix_state_history_entity_id ON state_history (entity_id);
CREATE TABLE integration_reliability (
    id INTEGER NOT NULL,
    integration_id VARCHAR(255) NOT NULL,
    integration_domain VARCHAR(100) NOT NULL,
    timestamp DATETIME NOT NULL,
    event_type VARCHAR(50) NOT NULL,
    entity_id VARCHAR(255),
    details JSON,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id)
);
CREATE INDEX ix_integration_reliability_event_type ON integration_reliability (event_type);
CREATE INDEX ix_integration_reliability_integration_id ON integration_reliability (integration_id);
CREATE INDEX ix_integration_reliability_integration_domain ON integration_reliability (integration_domain);
CREATE INDEX ix_integration_reliability_timestamp ON integration_reliability (timestamp);
CREATE TABLE integration_metrics (
    id INTEGER NOT NULL,
    integration_id VARCHAR(255) NOT NULL,
    integration_domain VARCHAR(100) NOT NULL,
    period_start DATETIME NOT NULL,
    period_end DATETIME NOT NULL,
    total_events INTEGER NOT NULL,
    heal_successes INTEGER NOT NULL,
    heal_failures INTEGER NOT NULL,
    unavailable_events INTEGER NOT NULL,
    success_rate FLOAT,
    PRIMARY KEY (id)
);
CREATE INDEX ix_integration_metrics_integration_id ON integration_metrics (integration_id);
CREATE INDEX ix_integration_metrics_integration_domain ON integration_metrics (integration_domain);
CREATE INDEX ix_integration_metrics_period_start ON integration_metrics (period_start);
CREATE TABLE pattern_insights (
    id INTEGER NOT NULL,
    insight_type VARCHAR(50) NOT NULL,
    period VARCHAR(20) NOT NULL,
    period_start DATETIME NOT NULL,
    data JSON NOT NULL,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id)
);
CREATE INDEX ix_pattern_insights_insight_type ON pattern_insights (insight_type);
CREATE INDEX ix_pattern_insights_period_start ON pattern_insights (period_start);
CREATE TABLE automations (
    entity_id VARCHAR(255) NOT NULL,
    friendly_name VARCHAR(255),
    state VARCHAR(50) NOT NULL,
    mode VARCHAR(50),
    trigger_config JSON,
    condition_config JSON,
    action_config JSON,
    discovered_at DATETIME NOT NULL,
    last_seen DATETIME NOT NULL,
    is_monitored BOOLEAN NOT NULL,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (entity_id)
);
CREATE INDEX ix_automations_last_seen ON automations (last_seen);
CREATE TABLE scenes (
    entity_id VARCHAR(255) NOT NULL,
    friendly_name VARCHAR(255),
    entities_config JSON,
    discovered_at DATETIME NOT NULL,
    last_seen DATETIME NOT NULL,
    is_monitored BOOLEAN NOT NULL,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (entity_id)
);
CREATE INDEX ix_scenes_last_seen ON scenes (last_seen);
CREATE TABLE scripts (
    entity_id VARCHAR(255) NOT NULL,
    friendly_name VARCHAR(255),
    sequence_config JSON,
    mode VARCHAR(50),
    discovered_at DATETIME NOT NULL,
    last_seen DATETIME NOT NULL,
    is_monitored BOOLEAN NOT NULL,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (entity_id)
);
CREATE INDEX ix_scripts_last_seen ON scripts (last_seen);
CREATE TABLE automation_entities (
    id INTEGER NOT NULL,
    automation_id VARCHAR(255) NOT NULL,
    entity_id VARCHAR(255) NOT NULL,
    relationship_type VARCHAR(50) NOT NULL,
    context JSON,
    discovered_at DATETIME NOT NULL,
    PRIMARY KEY (id)
);
CREATE INDEX ix_automation_entities_entity_id ON automation_entities (entity_id);
CREATE INDEX ix_automation_entities_automation ON automation_entities (automation_id, relationship_type);
CREATE INDEX ix_automation_entities_entity ON automation_entities (entity_id, relationship_type);
CREATE UNIQUE INDEX ix_automation_entities_unique ON automation_entities (automation_id, entity_id, relationship_type);
CREATE INDEX ix_automation_entities_relationship_type ON automation_entities (relationship_type);
CREATE INDEX ix_automation_entities_automation_id ON automation_entities (automation_id);
CREATE TABLE scene_entities (
    id INTEGER NOT NULL,
    scene_id VARCHAR(255) NOT NULL,
    entity_id VARCHAR(255) NOT NULL,
    target_state VARCHAR(255),
    attributes JSON,
    discovered_at DATETIME NOT NULL,
    PRIMARY KEY (id)
);
CREATE INDEX ix_scene_entities_entity_id ON scene_entities (entity_id);
CREATE INDEX ix_scene_entities_scene_id ON scene_entities (scene_id);
CREATE INDEX ix_scene_entities_scene ON scene_entities (scene_id);
CREATE INDEX ix_scene_entities_entity ON scene_entities (entity_id);
CREATE UNIQUE INDEX ix_scene_entities_unique ON scene_entities (scene_id, entity_id);
CREATE TABLE script_entities (
    id INTEGER NOT NULL,
    script_id VARCHAR(255) NOT NULL,
    entity_id VARCHAR(255) NOT NULL,
    sequence_step INTEGER,
    action_type VARCHAR(100),
    context JSON,
    discovered_at DATETIME NOT NULL,
    PRIMARY KEY (id)
);
CREATE INDEX ix_script_entities_entity_id ON script_entities (entity_id);
CREATE INDEX ix_script_entities_script ON script_entities (script_id);
CREATE INDEX ix_script_entities_entity ON script_entities (entity_id);
CREATE UNIQUE INDEX ix_script_entities_unique ON script_entities (script_id, entity_id);
CREATE INDEX ix_script_entities_script_id ON script_entities (script_id);
CREATE TABLE discovery_refreshes (
    id INTEGER NOT NULL,
    trigger_type VARCHAR(50) NOT NULL,
    trigger_source VARCHAR(100),
    automations_found INTEGER NOT NULL,
    scenes_found INTEGER NOT NULL,
    scripts_found INTEGER NOT NULL,
    entities_discovered INTEGER NOT NULL,
    duration_seconds FLOAT,
    timestamp DATETIME NOT NULL,
    success BOOLEAN NOT NULL,
    error_message TEXT,
    PRIMARY KEY (id)
);
CREATE INDEX ix_discovery_refreshes_timestamp ON discovery_refreshes (timestamp);
CREATE INDEX ix_discovery_refreshes_trigger_type ON discovery_refreshes (trigger_type);
"""

TS = "2026-11-01 12:00:00.000000"
TS2 = "2026-11-02 08:30:00.000000"
OTHER = "upstairs"

# Kept-table rows in the v12 shape. Each table gets rows for 'default' and OTHER.
AUTOMATION = {
    "entity_id": "automation.morning_lights",
    "friendly_name": "Morning lights",
    "state": "on",
    "mode": "single",
    "trigger_config": json.dumps([{"platform": "time", "at": "07:00"}]),
    "condition_config": json.dumps([]),
    "action_config": json.dumps([{"service": "light.turn_on", "target": "light.kitchen"}]),
    "discovered_at": TS,
    "last_seen": TS2,
    "is_monitored": 1,
    "created_at": TS,
    "updated_at": TS2,
}
AUTOMATION_OFF = {
    **AUTOMATION,
    "entity_id": "automation.night_mode",
    "friendly_name": "Night mode",
    "state": "off",
    "mode": "restart",
    "is_monitored": 0,
}
SCENE = {
    "entity_id": "scene.movie",
    "friendly_name": "Movie",
    "entities_config": json.dumps({"light.living_room": {"state": "off"}}),
    "discovered_at": TS,
    "last_seen": TS2,
    "is_monitored": 1,
    "created_at": TS,
    "updated_at": TS2,
}
SCRIPT = {
    "entity_id": "script.goodnight",
    "friendly_name": "Goodnight",
    "sequence_config": json.dumps([{"service": "light.turn_off"}]),
    "mode": "queued",
    "discovered_at": TS,
    "last_seen": TS2,
    "is_monitored": 1,
    "created_at": TS,
    "updated_at": TS2,
}
AUTOMATION_ENTITIES = [
    {
        "automation_id": "automation.morning_lights",
        "entity_id": "light.porch",
        "relationship_type": "trigger",
        "context": json.dumps({"to": "on"}),
        "discovered_at": TS,
    },
    {
        "automation_id": "automation.morning_lights",
        "entity_id": "light.kitchen",
        "relationship_type": "action",
        "context": None,
        "discovered_at": TS,
    },
]
SCENE_ENTITY = {
    "scene_id": "scene.movie",
    "entity_id": "light.living_room",
    "target_state": "off",
    "attributes": json.dumps({"brightness": 0}),
    "discovered_at": TS,
}
SCRIPT_ENTITY = {
    "script_id": "script.goodnight",
    "entity_id": "light.kitchen",
    "sequence_step": 0,
    "action_type": "light.turn_off",
    "context": json.dumps({"transition": 2}),
    "discovered_at": TS,
}
HEALTH_EVENTS = [
    {
        "entity_id": "sensor.kitchen_temp",
        "event_type": "unavailable",
        "timestamp": TS,
        "details": json.dumps({"state": "unavailable", "is_cloud": False}),
    },
    {"entity_id": "sensor.kitchen_temp", "event_type": "recovered", "timestamp": TS2},
    {"entity_id": "light.porch", "event_type": "unknown", "timestamp": TS2, "details": None},
]
DISCOVERY_REFRESHES = [
    {
        "trigger_type": "startup",
        "trigger_source": None,
        "automations_found": 2,
        "scenes_found": 1,
        "scripts_found": 1,
        "entities_discovered": 3,
        "duration_seconds": 0.42,
        "timestamp": TS,
        "success": 1,
        "error_message": None,
    },
    {
        "trigger_type": "periodic",
        "trigger_source": "timer",
        "automations_found": 0,
        "scenes_found": 0,
        "scripts_found": 0,
        "entities_discovered": 0,
        "duration_seconds": None,
        "timestamp": TS2,
        "success": 0,
        "error_message": "Home Assistant not RUNNING",
    },
]
RUNTIME_CONFIG = {
    "key": "monitoring.grace_period_seconds",
    "value": "300",
    "value_type": "int",
    "updated_at": TS,
    "updated_by": "dashboard",
}


def insert(conn: sqlite3.Connection, table: str, row: dict[str, object]) -> None:
    cols = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", list(row.values()))


def insert_filler(conn: sqlite3.Connection, table: str) -> None:
    """Insert one row into a legacy table, filling its NOT NULL columns by type."""
    row: dict[str, object] = {}
    for _cid, name, ctype, notnull, default, pk in conn.execute(f"PRAGMA table_info({table})"):
        ctype = ctype.upper()
        if (pk and ctype == "INTEGER") or not (notnull or pk) or default is not None:
            continue
        if ctype.startswith(("INT", "BOOL")):
            row[name] = 1
        elif ctype.startswith(("FLOAT", "REAL")):
            row[name] = 1.0
        elif ctype.startswith("DATETIME"):
            row[name] = TS
        elif ctype.startswith("JSON"):
            row[name] = "{}"
        else:
            row[name] = f"legacy {name}"
    insert(conn, table, row)


def seed_kept(conn: sqlite3.Connection, instance_id: str | None) -> None:
    """Seed every kept table; instance_id=None writes the v2 shape (no instance_id)."""
    extra = {} if instance_id is None else {"instance_id": instance_id}
    for row in HEALTH_EVENTS:
        insert(conn, "health_events", {**extra, **row})
    insert(conn, "automations", {**extra, **AUTOMATION})
    if instance_id != OTHER:
        insert(conn, "automations", {**extra, **AUTOMATION_OFF})
    insert(conn, "scenes", {**extra, **SCENE})
    insert(conn, "scripts", {**extra, **SCRIPT})
    for row in AUTOMATION_ENTITIES:
        insert(conn, "automation_entities", {**extra, **row})
    insert(conn, "scene_entities", {**extra, **SCENE_ENTITY})
    insert(conn, "script_entities", {**extra, **SCRIPT_ENTITY})
    for row in DISCOVERY_REFRESHES:
        insert(conn, "discovery_refreshes", {**extra, **row})


def dump(db_path: Path, out: Path, header: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        # rstrip: the DDL SQLAlchemy writes has trailing spaces; no seeded value does.
        body = "\n".join(line.rstrip() for stmt in conn.iterdump() for line in stmt.split("\n"))
    finally:
        conn.close()
    out.write_text(header + body + "\n")


async def make_fresh(work: Path, out: Path) -> None:
    db_path = work / "fresh.db"
    db = await init_database(db_path)
    await db.close()

    conn = sqlite3.connect(db_path)
    seed_kept(conn, "default")
    seed_kept(conn, OTHER)
    insert(conn, "runtime_config", RUNTIME_CONFIG)
    conn.commit()
    conn.close()

    dump(
        db_path,
        out,
        "-- HA Boss v12 database: fresh install (create_all + stamp v12), seeded.\n"
        "-- Generated by tests/core/fixtures/generate_v12_fixtures.py at f63bc3c.\n",
    )


async def make_upgraded(work: Path, out: Path) -> None:
    db_path = work / "upgraded.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(V2_SCHEMA)
    insert(conn, "schema_version", {"version": 2, "applied_at": TS, "description": "v2"})
    seed_kept(conn, None)
    for table in (
        "entities",
        "integrations",
        "state_history",
        "healing_actions",
        "integration_reliability",
        "integration_metrics",
        "pattern_insights",
    ):
        insert_filler(conn, table)
    conn.commit()
    conn.close()

    # Upgrades v2 -> v12 through the old migration chain (and writes a backup).
    db = await init_database(db_path)
    version = await db.get_version()
    await db.close()
    assert version == CURRENT_DB_VERSION == 12, version

    conn = sqlite3.connect(db_path)
    seed_kept(conn, OTHER)
    insert(conn, "runtime_config", RUNTIME_CONFIG)
    for table in (
        "automation_executions",
        "stored_instances",
        "healing_cascade_executions",
        "automation_health_status",
        "out_of_scope_audit_status",
    ):
        insert_filler(conn, table)
    conn.commit()
    conn.close()

    dump(
        db_path,
        out,
        "-- HA Boss v12 database: v2 schema upgraded through migrations v3-v12, seeded.\n"
        "-- Generated by tests/core/fixtures/generate_v12_fixtures.py at f63bc3c.\n",
    )


async def main() -> None:
    here = Path(__file__).parent
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        await make_fresh(work, here / "db_v12_fresh.sql")
        await make_upgraded(work, here / "db_v12_upgraded.sql")


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
