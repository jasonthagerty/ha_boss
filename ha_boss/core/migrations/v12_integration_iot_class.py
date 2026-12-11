"""Database migration: v11 → v12 - Add iot_class to integrations.

Adds the ``iot_class`` column to the ``integrations`` table so HA Boss can
record each integration's Home Assistant manifest IoT class (e.g.
``cloud_polling``, ``cloud_push``, ``local_push``) and treat internet-dependent
(cloud) integrations more gently when they flap unavailable.
"""

import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


async def migrate_v11_to_v12(session: AsyncSession) -> None:
    """Migrate database from v11 to v12.

    Args:
        session: Database session

    Raises:
        RuntimeError: If migration fails
    """
    logger.info("Starting migration from v11 to v12")

    try:
        connection = await session.connection()

        # Add iot_class column. SQLite has no "ADD COLUMN IF NOT EXISTS", so check
        # first. PRAGMA table_info returns no rows when the table doesn't exist (the
        # integrations table is no longer modelled, so it may be absent): skip then.
        result = await connection.execute(text("PRAGMA table_info(integrations)"))
        columns = [row[1] for row in result.fetchall()]
        if not columns:
            logger.warning("Table integrations does not exist, skipping iot_class column")
        elif "iot_class" in columns:
            logger.info("integrations.iot_class already exists, skipping")
        else:
            await connection.execute(
                text("ALTER TABLE integrations ADD COLUMN iot_class VARCHAR(50)")
            )
            logger.info("Added iot_class column to integrations")

        # Update schema version
        await connection.execute(
            text(
                "INSERT INTO schema_version (version, description, applied_at) "
                "VALUES (12, 'Add iot_class to integrations', datetime('now'))"
            )
        )
        logger.info("Updated schema version to 12")

        await session.commit()
        logger.info("Successfully migrated from v11 to v12")

    except Exception as e:
        await session.rollback()
        logger.error(f"Migration from v11 to v12 failed: {e}")
        raise RuntimeError(f"Migration v11 to v12 failed: {e}") from e
