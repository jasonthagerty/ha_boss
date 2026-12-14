"""Tests for database management."""

from datetime import UTC, datetime, timedelta

import pytest

from ha_boss.core.database import HealthEvent, init_database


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
