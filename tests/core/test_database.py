"""Tests for database management."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from ha_boss.core.database import (
    INSTANCE_ID,
    HealthEvent,
    init_database,
)


def test_instance_id_matches_legacy_url_token_rows():
    """INSTANCE_ID is the id url/token configs were always stored under.

    The removed multi-instance config converted home_assistant.url/token into an
    instance named "default"; rows in deployed databases carry it, so the constant
    must stay "default" for them to keep matching.
    """
    assert INSTANCE_ID == "default"


@pytest.mark.asyncio
async def test_init_database(tmp_path):
    """Test database initialization."""
    db_path = tmp_path / "test.db"
    db = await init_database(db_path)

    assert db.db_path == db_path
    assert db_path.exists()

    await db.close()


@pytest.mark.asyncio
async def test_create_health_event(tmp_path):
    """Test creating health event."""
    db_path = tmp_path / "test.db"
    db = await init_database(db_path)

    async with db.async_session() as session:
        event = HealthEvent(
            entity_id="sensor.test",
            event_type="unavailable",
            details={"reason": "connection_timeout"},
        )
        session.add(event)
        await session.commit()

        # Verify event was created
        assert event.id is not None
        assert event.event_type == "unavailable"

    await db.close()


@pytest.mark.asyncio
async def test_cleanup_old_records(tmp_path):
    """Test cleanup of old records."""
    db_path = tmp_path / "test.db"
    db = await init_database(db_path)

    # Create old and recent records
    old_timestamp = datetime.now(UTC) - timedelta(days=60)
    recent_timestamp = datetime.now(UTC) - timedelta(days=5)

    async with db.async_session() as session:
        # Old health event
        old_event = HealthEvent(
            entity_id="sensor.test",
            event_type="unavailable",
            timestamp=old_timestamp,
        )
        # Recent health event
        recent_event = HealthEvent(
            entity_id="sensor.test2",
            event_type="unavailable",
            timestamp=recent_timestamp,
        )
        session.add_all([old_event, recent_event])
        await session.commit()

    # Clean up records older than 30 days
    deleted = await db.cleanup_old_records(retention_days=30)

    assert deleted["health_events"] == 1

    # Verify only recent record remains
    async with db.async_session() as session:
        from sqlalchemy import select

        result = await session.execute(select(HealthEvent))
        events = result.scalars().all()
        assert len(events) == 1
        assert events[0].entity_id == "sensor.test2"

    await db.close()


_LEGACY_TABLES = ("entities", "integrations", "state_history")


async def _table_names(db) -> set[str]:
    async with db.async_session() as session:
        result = await session.execute(text("SELECT name FROM sqlite_master WHERE type = 'table'"))
        return {row[0] for row in result}


@pytest.mark.asyncio
async def test_fresh_install_does_not_create_legacy_tables(tmp_path):
    """entities, integrations and state_history are no longer modelled or created."""
    db = await init_database(tmp_path / "test.db")

    assert not set(_LEGACY_TABLES) & await _table_names(db)

    # Cleanup copes with the table being absent.
    deleted = await db.cleanup_old_records(retention_days=30)
    assert "state_history" not in deleted

    await db.close()


@pytest.mark.asyncio
async def test_cleanup_prunes_legacy_state_history(tmp_path):
    """An upgraded database keeps its state_history table; old rows still age out."""
    db = await init_database(tmp_path / "test.db")

    # The v3+ state_history schema, as left in place on upgraded databases.
    async with db.async_session() as session:
        await session.execute(text("""
                CREATE TABLE state_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    instance_id VARCHAR(255) NOT NULL DEFAULT 'default',
                    entity_id VARCHAR(255) NOT NULL,
                    old_state VARCHAR(255),
                    new_state VARCHAR(255) NOT NULL,
                    timestamp DATETIME NOT NULL,
                    context JSON
                )
                """))
        # Timestamps in SQLAlchemy's SQLite DATETIME format, as the old ORM wrote them.
        for entity_id, age_days in (("sensor.old", 60), ("sensor.recent", 5)):
            stamp = (datetime.now(UTC) - timedelta(days=age_days)).strftime("%Y-%m-%d %H:%M:%S.%f")
            await session.execute(
                text(
                    "INSERT INTO state_history (entity_id, old_state, new_state, timestamp) "
                    "VALUES (:entity_id, 'on', 'off', :stamp)"
                ),
                {"entity_id": entity_id, "stamp": stamp},
            )
        await session.commit()

    deleted = await db.cleanup_old_records(retention_days=30)

    assert deleted["state_history"] == 1
    async with db.async_session() as session:
        remaining = (await session.execute(text("SELECT entity_id FROM state_history"))).all()
    assert [row[0] for row in remaining] == ["sensor.recent"]

    await db.close()


# Tests for Outcome Validation Models (Schema v7)
