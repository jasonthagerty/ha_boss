"""Tests for database schema versioning and the v12 -> v13 rebuild.

The v12 fixtures are plain-SQL snapshots of databases written by the last release with
the old migration chain (see fixtures/generate_v12_fixtures.py): a fresh install and a
v2 database upgraded through migrations v3-v12. Both hold rows under instance
'default' and under a second instance, and the upgraded one the removed features'
tables.
"""

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select

from ha_boss.core.config import Config
from ha_boss.core.database import (
    CURRENT_DB_VERSION,
    OLDEST_UPGRADABLE_DB_VERSION,
    Automation,
    AutomationEntity,
    Base,
    Database,
    HealthEvent,
    init_database,
)
from ha_boss.core.exceptions import DatabaseError
from ha_boss.core.migrations import MIGRATION_REGISTRY
from ha_boss.discovery.entity_discovery import EntityDiscoveryService
from ha_boss.monitoring.deep_selftest import DeepSelfTest
from ha_boss.monitoring.health_monitor import HealthIssue, HealthMonitor

FIXTURES = Path(__file__).parent / "fixtures"
V12_FIXTURES = ["db_v12_fresh.sql", "db_v12_upgraded.sql"]

# Every table v13 keeps; the fixtures seed each of them.
KEPT_TABLES = {
    "automation_entities",
    "automations",
    "discovery_refreshes",
    "health_events",
    "runtime_config",
    "scene_entities",
    "scenes",
    "script_entities",
    "scripts",
}

# Some of the tables the removed features left in upgraded databases.
LEGACY_TABLES = {
    "entities",
    "integrations",
    "state_history",
    "healing_actions",
    "automation_executions",
    "healing_cascade_executions",
    "out_of_scope_audit_status",
    "stored_instances",
}


def _load_fixture(name: str, db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript((FIXTURES / name).read_text())
    finally:
        conn.close()


def _query(db_path: Path, sql: str) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _tables(db_path: Path) -> set[str]:
    rows = _query(
        db_path, "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    )
    return {name for (name,) in rows}


def _columns(db_path: Path, table: str) -> list[str]:
    return [row[1] for row in _query(db_path, f"PRAGMA table_info({table})")]


def _versions(db_path: Path) -> list[int]:
    return [v for (v,) in _query(db_path, "SELECT version FROM schema_version ORDER BY version")]


def _schema(db_path: Path) -> dict[str, Any]:
    """Tables with their columns (name, type, notnull, default, pk) and indexes.

    sqlite_* tables are left out: sqlite_sequence survives in databases that once had
    AUTOINCREMENT tables (it can't be dropped) and holds nothing once they're gone.
    """
    schema: dict[str, Any] = {}
    conn = sqlite3.connect(db_path)
    try:
        for table in sorted(_tables(db_path)):
            columns = [row[1:] for row in conn.execute(f"PRAGMA table_info({table})")]
            indexes = {}
            for _seq, name, unique, origin, partial in conn.execute(f"PRAGMA index_list({table})"):
                cols = tuple(row[2] for row in conn.execute(f"PRAGMA index_info('{name}')"))
                indexes[name] = (unique, origin, partial, cols)
            schema[table] = (columns, indexes)
        schema["views/triggers"] = conn.execute(
            "SELECT type, name FROM sqlite_master WHERE type IN ('view', 'trigger')"
        ).fetchall()
    finally:
        conn.close()
    return schema


def _backups(db_path: Path) -> list[Path]:
    return sorted(db_path.parent.glob(f"{db_path.stem}_v*_backup_*{db_path.suffix}"))


@pytest.fixture
async def fresh_schema(tmp_path: Path) -> dict[str, Any]:
    """Schema of a fresh install by this version."""
    db_path = tmp_path / "reference" / "fresh.db"
    db = await init_database(db_path)
    await db.close()
    return _schema(db_path)


@pytest.fixture(params=V12_FIXTURES)
def v12_db(request: pytest.FixtureRequest, tmp_path: Path) -> tuple[Path, Path]:
    """A v12 database loaded from a fixture, plus an untouched copy of it."""
    db_path = tmp_path / "data" / "ha_boss.db"
    original = tmp_path / "original" / "ha_boss.db"
    for path in (db_path, original):
        path.parent.mkdir(parents=True)
        _load_fixture(request.param, path)
    return db_path, original


@pytest.fixture
def upgraded_v12_db(tmp_path: Path) -> Path:
    """The v12 database upgraded through the old chain (with legacy tables)."""
    db_path = tmp_path / "data" / "ha_boss.db"
    db_path.parent.mkdir()
    _load_fixture("db_v12_upgraded.sql", db_path)
    return db_path


def test_fixtures_are_what_the_tests_assume() -> None:
    """The ORM keeps exactly KEPT_TABLES (+ schema_version); fixtures cover them."""
    assert set(Base.metadata.tables) == KEPT_TABLES | {"schema_version"}


class TestUpgradeFromV12:
    """A v12 database is rebuilt to the v13 schema on first start."""

    async def test_reaches_current_version_with_fresh_schema(
        self, v12_db: tuple[Path, Path], fresh_schema: dict[str, Any]
    ) -> None:
        db_path, original = v12_db
        assert _versions(original)[-1] == 12

        db = await init_database(db_path)
        assert await db.get_version() == CURRENT_DB_VERSION == 13
        assert await db.validate_version() == (True, "Database version v13 is current")
        await db.close()

        assert _schema(db_path) == fresh_schema
        assert _versions(db_path) == [*_versions(original), 13]
        for table in KEPT_TABLES:
            assert "instance_id" not in _columns(db_path, table)

    async def test_keeps_default_rows_with_their_values(self, v12_db: tuple[Path, Path]) -> None:
        db_path, original = v12_db

        db = await init_database(db_path)
        await db.close()

        for table in sorted(KEPT_TABLES):
            columns = ", ".join(c.name for c in Base.metadata.tables[table].columns)
            where = ""
            if "instance_id" in _columns(original, table):
                where = " WHERE instance_id = 'default'"
            expected = _query(original, f"SELECT {columns} FROM {table}{where} ORDER BY id")
            assert expected, f"fixture has no 'default' rows in {table}"
            assert _query(db_path, f"SELECT {columns} FROM {table} ORDER BY id") == expected

        # Spot-check values by name
        rows = _query(
            db_path, "SELECT entity_id, state, mode, is_monitored FROM automations ORDER BY id"
        )
        assert rows == [
            ("automation.morning_lights", "on", "single", 1),
            ("automation.night_mode", "off", "restart", 0),
        ]
        assert _query(db_path, "SELECT key, value, updated_by FROM runtime_config") == [
            ("monitoring.grace_period_seconds", "300", "dashboard")
        ]

    async def test_drops_rows_of_other_instances(self, v12_db: tuple[Path, Path]) -> None:
        db_path, original = v12_db
        scoped = [t for t in sorted(KEPT_TABLES) if "instance_id" in _columns(original, t)]
        assert scoped and all(
            _query(original, f"SELECT COUNT(*) FROM {t} WHERE instance_id = 'upstairs'")[0][0]
            for t in scoped
        )

        db = await init_database(db_path)
        await db.close()

        for table in scoped:
            (default_rows,) = _query(
                original, f"SELECT COUNT(*) FROM {table} WHERE instance_id = 'default'"
            )[0]
            assert _query(db_path, f"SELECT COUNT(*) FROM {table}")[0][0] == default_rows
        # The upstairs copies shared entity ids with the default rows; only one is left
        assert _query(
            db_path,
            "SELECT COUNT(*) FROM automations WHERE entity_id = 'automation.morning_lights'",
        ) == [(1,)]

    async def test_drops_legacy_tables(self, upgraded_v12_db: Path) -> None:
        assert LEGACY_TABLES <= _tables(upgraded_v12_db)

        db = await init_database(upgraded_v12_db)
        await db.close()

        assert _tables(upgraded_v12_db) == KEPT_TABLES | {"schema_version"}
        # Their indexes went with them
        index_tables = _query(
            upgraded_v12_db, "SELECT DISTINCT tbl_name FROM sqlite_master WHERE type = 'index'"
        )
        assert {t for (t,) in index_tables} <= KEPT_TABLES | {"schema_version"}

    async def test_backs_up_the_v12_database_first(self, v12_db: tuple[Path, Path]) -> None:
        db_path, original = v12_db

        db = await init_database(db_path)
        await db.close()

        (backup,) = _backups(db_path)
        assert backup.name.startswith("ha_boss_v12_backup_")
        assert _schema(backup) == _schema(original)
        assert _versions(backup) == _versions(original)

    async def test_service_paths_work_on_the_upgraded_database(
        self, v12_db: tuple[Path, Path]
    ) -> None:
        """Discovery, health-event writes and the self-test integrity check."""
        db_path, _ = v12_db
        db = await init_database(db_path)
        config = Config(
            home_assistant={"url": "http://localhost:8123", "token": "test_token"},
            self_test={"enabled": True},
        )
        try:
            # Discovery: re-discover an automation the database already has
            ha_client = MagicMock()
            ha_client.get_config = AsyncMock(return_value={"state": "RUNNING"})
            ha_client.get_states = AsyncMock(
                return_value=[
                    {
                        "entity_id": "automation.morning_lights",
                        "state": "on",
                        "attributes": {"id": "1", "friendly_name": "Morning lights"},
                    }
                ]
            )
            ha_client.get_automation_config = AsyncMock(
                return_value={
                    "id": "1",
                    "triggers": [{"trigger": "state", "entity_id": "light.porch"}],
                    "actions": [
                        {"action": "light.turn_on", "target": {"entity_id": "light.garage"}}
                    ],
                }
            )
            ha_client.get_script_config = AsyncMock()
            discovery = EntityDiscoveryService(ha_client, db, config)
            await discovery.discover_and_refresh(trigger_type="periodic")

            assert {"light.porch", "light.garage"} <= discovery.get_monitored_entities()
            async with db.async_session() as session:
                automations = (
                    await session.execute(
                        select(Automation).where(
                            Automation.entity_id == "automation.morning_lights"
                        )
                    )
                ).scalars()
                assert len(automations.all()) == 1
                related = await session.execute(
                    select(AutomationEntity.entity_id).where(
                        AutomationEntity.automation_id == "automation.morning_lights"
                    )
                )
                assert set(related.scalars()) == {"light.porch", "light.garage"}

            # Health events
            monitor = HealthMonitor(config, db, MagicMock())
            await monitor._persist_health_event(
                HealthIssue(
                    entity_id="sensor.new", issue_type="unavailable", detected_at=datetime.now(UTC)
                )
            )
            async with db.async_session() as session:
                events = await session.execute(
                    select(HealthEvent.event_type).where(HealthEvent.entity_id == "sensor.new")
                )
                assert events.scalars().all() == ["unavailable"]

            # Deep self-test: the refresh above is the latest successful one
            selftest = DeepSelfTest(
                config=config,
                ha_client=ha_client,
                database=db,
                notification_manager=MagicMock(),
                websocket_client=MagicMock(),
            )
            assert await selftest._check_discovery_integrity() == []
        finally:
            await db.close()

    async def test_second_start_is_a_no_op(self, v12_db: tuple[Path, Path]) -> None:
        db_path, _ = v12_db
        db = await init_database(db_path)
        await db.close()
        schema, versions, backups = _schema(db_path), _versions(db_path), _backups(db_path)

        db = await init_database(db_path)
        await db.close()

        assert _schema(db_path) == schema
        assert _versions(db_path) == versions
        assert _backups(db_path) == backups

    async def test_failed_rebuild_leaves_the_database_untouched(
        self, upgraded_v12_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The rebuild is one transaction: a failure on the last table undoes it all."""
        original = tmp_path / "original.db"
        _load_fixture("db_v12_upgraded.sql", original)

        def fail(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("disk full")

        # scripts is rebuilt last, after the legacy tables are dropped
        monkeypatch.setattr(Base.metadata.tables["scripts"], "create", fail)

        db = Database(upgraded_v12_db)
        with pytest.raises(DatabaseError, match="disk full"):
            await db.init_db()
        await db.close()

        assert _schema(upgraded_v12_db) == _schema(original)
        for table in sorted(KEPT_TABLES | LEGACY_TABLES):
            assert _query(upgraded_v12_db, f"SELECT * FROM {table}") == _query(
                original, f"SELECT * FROM {table}"
            )
        assert _versions(upgraded_v12_db)[-1] == 12

    async def test_missing_not_null_column_fails_loudly(self, tmp_path: Path) -> None:
        db_path = tmp_path / "ha_boss.db"
        _load_fixture("db_v12_fresh.sql", db_path)
        _drop_column(db_path, "automations", "state")
        before = _schema(db_path)

        db = Database(db_path)
        with pytest.raises(DatabaseError, match="automations: NOT NULL column state"):
            await db.init_db()
        await db.close()

        assert _schema(db_path) == before
        assert _versions(db_path) == [12]

    async def test_missing_column_with_a_default_is_filled(self, tmp_path: Path) -> None:
        db_path = tmp_path / "ha_boss.db"
        _load_fixture("db_v12_fresh.sql", db_path)
        _drop_column(db_path, "runtime_config", "updated_by")

        db = await init_database(db_path)
        await db.close()

        assert _query(db_path, "SELECT key, updated_by FROM runtime_config") == [
            ("monitoring.grace_period_seconds", "dashboard")
        ]

    async def test_duplicate_rows_keep_the_lowest_id(
        self, upgraded_v12_db: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Upgraded databases lack some unique indexes v13 adds: copy one row per key."""
        tables = (
            "automation_entities",
            "scene_entities",
            "script_entities",
            "automations",
            "scenes",
            "scripts",
        )
        conn = sqlite3.connect(upgraded_v12_db)
        # The junction tables never had a unique index there; drop the registry
        # tables' (instance_id, entity_id) one too, to cover their entity_id key.
        for table in ("automations", "scenes", "scripts"):
            conn.execute(f"DROP INDEX ix_{table}_instance_entity")
        expected = {}
        for table in tables:
            columns = ", ".join(c.name for c in Base.metadata.tables[table].columns)
            expected[table] = conn.execute(
                f"SELECT {columns} FROM {table} WHERE instance_id = 'default' ORDER BY id"
            ).fetchall()
            # A later copy of every 'default' row, with a different discovered_at
            copied = [c for c in _columns(upgraded_v12_db, table) if c != "id"]
            values = ["datetime()" if c == "discovered_at" else c for c in copied]
            conn.execute(
                f"INSERT INTO {table} ({', '.join(copied)}) "
                f"SELECT {', '.join(values)} FROM {table} WHERE instance_id = 'default'"
            )
        conn.commit()
        conn.close()

        caplog.set_level("INFO", logger="ha_boss.core.migrations.v13_rebuild_schema")
        db = await init_database(upgraded_v12_db)
        await db.close()

        assert _versions(upgraded_v12_db)[-1] == CURRENT_DB_VERSION
        for table in tables:
            columns = ", ".join(c.name for c in Base.metadata.tables[table].columns)
            rows = _query(upgraded_v12_db, f"SELECT {columns} FROM {table} ORDER BY id")
            assert rows == expected[table]  # the originals, not the later copies
            assert any(
                r.message.startswith(f"  rebuilt {table}:")
                and f"{len(expected[table])} duplicates" in r.message
                for r in caplog.records
            ), table


def _drop_column(db_path: Path, table: str, column: str) -> None:
    """Recreate a table without one column (portable to SQLite < 3.35)."""
    conn = sqlite3.connect(db_path)
    try:
        keep = ", ".join(c for c in _columns(db_path, table) if c != column)
        conn.executescript(f"""
            CREATE TABLE {table}_tmp AS SELECT {keep} FROM {table};
            DROP TABLE {table};
            ALTER TABLE {table}_tmp RENAME TO {table};
            """)
    finally:
        conn.close()


@pytest.mark.parametrize("version", [2, 11])
async def test_refuses_databases_older_than_v12(tmp_path: Path, version: int) -> None:
    db_path = tmp_path / "ha_boss.db"
    _load_fixture("db_v12_fresh.sql", db_path)
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE schema_version SET version = ?", (version,))
    conn.commit()
    conn.close()
    before = _schema(db_path)

    db = Database(db_path)
    with pytest.raises(DatabaseError) as excinfo:
        await db.init_db()
    await db.close()

    message = str(excinfo.value)
    assert f"schema v{version}" in message
    assert f"only upgrade databases from v{OLDEST_UPGRADABLE_DB_VERSION}" in message
    assert "f63bc3c" in message  # the release that can upgrade it to v12
    assert f"delete {db_path}" in message
    # Nothing touched, nothing backed up
    assert _schema(db_path) == before
    assert _versions(db_path) == [version]
    assert _backups(db_path) == []


async def test_refuses_database_newer_than_current(tmp_path: Path) -> None:
    """Refused before create_all: a table the newer schema dropped isn't recreated."""
    db_path = tmp_path / "ha_boss.db"
    db = await init_database(db_path)
    await db.close()
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO schema_version (version, applied_at) VALUES (?, '2027-01-01 00:00:00')",
        (CURRENT_DB_VERSION + 1,),
    )
    conn.execute("DROP TABLE runtime_config")
    conn.commit()
    conn.close()
    before = _schema(db_path)

    db = Database(db_path)
    with pytest.raises(DatabaseError, match=f"too new \\(v{CURRENT_DB_VERSION + 1}"):
        await db.init_db()
    await db.close()

    assert _schema(db_path) == before
    assert "runtime_config" not in _tables(db_path)
    assert _backups(db_path) == []


@pytest.mark.parametrize("setup", ["empty_version_table", "no_version_table", "legacy_only"])
async def test_refuses_unversioned_database_with_tables(tmp_path: Path, setup: str) -> None:
    """Tables without a schema version can't be stamped current (or upgraded)."""
    db_path = tmp_path / "ha_boss.db"
    conn = sqlite3.connect(db_path)
    if setup == "legacy_only":
        conn.execute("CREATE TABLE state_history (id INTEGER PRIMARY KEY, entity_id TEXT)")
    else:
        conn.close()
        _load_fixture("db_v12_upgraded.sql", db_path)
        conn = sqlite3.connect(db_path)
        if setup == "empty_version_table":
            conn.execute("DELETE FROM schema_version")
        else:
            conn.execute("DROP TABLE schema_version")
    conn.commit()
    conn.close()
    before = _schema(db_path)

    db = Database(db_path)
    with pytest.raises(DatabaseError, match="no schema version"):
        await db.init_db()
    await db.close()

    assert _schema(db_path) == before
    assert _backups(db_path) == []


async def test_empty_schema_version_table_alone_is_a_fresh_install(
    tmp_path: Path, fresh_schema: dict[str, Any]
) -> None:
    db_path = tmp_path / "ha_boss.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE schema_version (id INTEGER NOT NULL, version INTEGER NOT NULL, "
        "applied_at DATETIME NOT NULL, description VARCHAR(255), PRIMARY KEY (id), "
        "UNIQUE (version))"
    )
    conn.close()

    db = await init_database(db_path)
    await db.close()

    assert _versions(db_path) == [CURRENT_DB_VERSION]
    assert _schema(db_path) == fresh_schema


async def test_fresh_install_stamps_current_version(
    tmp_path: Path, fresh_schema: dict[str, Any]
) -> None:
    db_path = tmp_path / "ha_boss.db"
    db = await init_database(db_path)
    await db.close()

    assert _versions(db_path) == [CURRENT_DB_VERSION]
    assert _tables(db_path) == KEPT_TABLES | {"schema_version"}
    assert _schema(db_path) == fresh_schema
    assert _backups(db_path) == []
    for table in KEPT_TABLES:
        assert "instance_id" not in _columns(db_path, table)


async def test_fresh_install_second_start_is_a_no_op(tmp_path: Path) -> None:
    db_path = tmp_path / "ha_boss.db"
    db = await init_database(db_path)
    await db.close()
    schema = _schema(db_path)

    db = await init_database(db_path)
    await db.close()

    assert _schema(db_path) == schema
    assert _versions(db_path) == [CURRENT_DB_VERSION]
    assert _backups(db_path) == []


def test_registry_upgrades_v12_to_current() -> None:
    assert MIGRATION_REGISTRY.latest_version == CURRENT_DB_VERSION
    migrations = MIGRATION_REGISTRY.get_migrations_for_upgrade(12, CURRENT_DB_VERSION)
    assert [m.target_version for m in migrations] == [13]
    assert MIGRATION_REGISTRY.get_migrations_for_upgrade(13, 13) == []


@pytest.mark.asyncio
async def test_backup_never_overwrites_an_earlier_backup(tmp_path: Path) -> None:
    """Two backups in the same second get distinct files; the first keeps its content."""
    db_path = tmp_path / "ha_boss.db"
    db = Database(db_path)
    await db.init_db()
    frozen = MagicMock(wraps=datetime)
    frozen.now.return_value = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    try:
        with patch("ha_boss.core.database.datetime", frozen):
            first = await db._backup_database(12)
            original = first.read_bytes()
            async with db.engine.begin() as conn:
                await conn.exec_driver_sql("CREATE TABLE marker (x INTEGER)")
            second = await db._backup_database(12)
    finally:
        await db.close()

    assert first != second
    assert first.exists() and second.exists()
    assert first.read_bytes() == original
    assert second.name == "ha_boss_v12_backup_20260101_120000_1.db"
