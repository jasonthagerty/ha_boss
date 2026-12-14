"""Database models and management for HA Boss."""

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, Float, Index, Integer, String, Text, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from ha_boss.core.exceptions import DatabaseError

logger = logging.getLogger(__name__)

# Current database schema version
CURRENT_DB_VERSION = 13

# The oldest schema version this release can upgrade. v13 squashed the v3-v12
# migration chain into a single v12 -> v13 rebuild, so older databases must first be
# upgraded to v12 by the last release that has that chain (f63bc3c).
OLDEST_UPGRADABLE_DB_VERSION = 12


class Base(DeclarativeBase):
    """Base class for all database models."""

    pass


class DatabaseVersion(Base):
    """Track database schema version for migrations."""

    __tablename__ = "schema_version"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)
    applied_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), nullable=False
    )
    description: Mapped[str | None] = mapped_column(String(255))

    def __repr__(self) -> str:
        return f"<DatabaseVersion(v{self.version}, {self.applied_at})>"


class HealthEvent(Base):
    """Health events for monitored entities."""

    __tablename__ = "health_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    entity_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(
        String(50), nullable=False, index=True
    )  # unavailable, stale, recovered
    timestamp: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), nullable=False, index=True
    )
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON)

    def __repr__(self) -> str:
        return f"<HealthEvent({self.entity_id}, {self.event_type}, {self.timestamp})>"


# Auto-Discovery Models


class Automation(Base):
    """Automation registry from Home Assistant."""

    __tablename__ = "automations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    entity_id: Mapped[str] = mapped_column(String(255), nullable=False, unique=True, index=True)
    friendly_name: Mapped[str | None] = mapped_column(String(255))
    state: Mapped[str] = mapped_column(String(50), nullable=False)  # on/off
    mode: Mapped[str | None] = mapped_column(String(50))  # single/restart/queued/parallel

    # Raw configuration for reference
    trigger_config: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    condition_config: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    action_config: Mapped[dict[str, Any] | None] = mapped_column(JSON)

    # Discovery metadata
    discovered_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), nullable=False
    )
    last_seen: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), nullable=False, index=True
    )
    is_monitored: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    def __repr__(self) -> str:
        return f"<Automation({self.entity_id}, state={self.state})>"


class Scene(Base):
    """Scene registry from Home Assistant."""

    __tablename__ = "scenes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    entity_id: Mapped[str] = mapped_column(String(255), nullable=False, unique=True, index=True)
    friendly_name: Mapped[str | None] = mapped_column(String(255))
    entities_config: Mapped[dict[str, Any] | None] = mapped_column(JSON)

    discovered_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), nullable=False
    )
    last_seen: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), nullable=False, index=True
    )
    is_monitored: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    def __repr__(self) -> str:
        return f"<Scene({self.entity_id})>"


class Script(Base):
    """Script registry from Home Assistant."""

    __tablename__ = "scripts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    entity_id: Mapped[str] = mapped_column(String(255), nullable=False, unique=True, index=True)
    friendly_name: Mapped[str | None] = mapped_column(String(255))
    sequence_config: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    mode: Mapped[str | None] = mapped_column(String(50))

    discovered_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), nullable=False
    )
    last_seen: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), nullable=False, index=True
    )
    is_monitored: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    def __repr__(self) -> str:
        return f"<Script({self.entity_id})>"


class AutomationEntity(Base):
    """Junction table: automation → entities with relationship type."""

    __tablename__ = "automation_entities"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    automation_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    entity_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)

    # Relationship context: trigger/condition/action
    relationship_type: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    context: Mapped[dict[str, Any] | None] = mapped_column(JSON)

    discovered_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), nullable=False
    )

    # Composite indexes for common queries
    __table_args__ = (
        Index("ix_automation_entities_automation", "automation_id", "relationship_type"),
        Index("ix_automation_entities_entity", "entity_id", "relationship_type"),
        Index(
            "ix_automation_entities_unique",
            "automation_id",
            "entity_id",
            "relationship_type",
            unique=True,
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<AutomationEntity({self.automation_id} → {self.entity_id}, {self.relationship_type})>"
        )


class SceneEntity(Base):
    """Junction table: scene → entities."""

    __tablename__ = "scene_entities"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scene_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    entity_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    target_state: Mapped[str | None] = mapped_column(String(255))
    attributes: Mapped[dict[str, Any] | None] = mapped_column(JSON)

    discovered_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), nullable=False
    )

    __table_args__ = (Index("ix_scene_entities_unique", "scene_id", "entity_id", unique=True),)

    def __repr__(self) -> str:
        return f"<SceneEntity({self.scene_id} → {self.entity_id})>"


class ScriptEntity(Base):
    """Junction table: script → entities."""

    __tablename__ = "script_entities"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    script_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    entity_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    sequence_step: Mapped[int | None] = mapped_column(Integer)
    action_type: Mapped[str | None] = mapped_column(String(100))
    context: Mapped[dict[str, Any] | None] = mapped_column(JSON)

    discovered_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), nullable=False
    )

    __table_args__ = (Index("ix_script_entities_unique", "script_id", "entity_id", unique=True),)

    def __repr__(self) -> str:
        return f"<ScriptEntity({self.script_id} → {self.entity_id})>"


class DiscoveryRefresh(Base):
    """Track discovery refresh operations for audit and debugging."""

    __tablename__ = "discovery_refreshes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trigger_type: Mapped[str] = mapped_column(
        String(50), nullable=False, index=True
    )  # startup/manual/periodic/event
    trigger_source: Mapped[str | None] = mapped_column(String(100))

    automations_found: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    scenes_found: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    scripts_found: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    entities_discovered: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    duration_seconds: Mapped[float | None] = mapped_column(Float)
    timestamp: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), nullable=False, index=True
    )
    success: Mapped[bool] = mapped_column(Boolean, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text)

    def __repr__(self) -> str:
        status = "success" if self.success else "failed"
        return f"<DiscoveryRefresh({self.trigger_type}, {status}, {self.timestamp})>"


# Configuration Management Models


class RuntimeConfig(Base):
    """Store runtime configuration overrides from dashboard.

    Stores configuration values that override YAML defaults but are
    overridden by environment variables. Values are JSON-serialized.
    """

    __tablename__ = "runtime_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(255), nullable=False, unique=True, index=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)  # JSON serialized
    value_type: Mapped[str] = mapped_column(
        String(50), nullable=False
    )  # string, int, float, bool, list, dict
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), nullable=False
    )
    updated_by: Mapped[str] = mapped_column(String(50), nullable=False, default="dashboard")

    def __repr__(self) -> str:
        return f"<RuntimeConfig({self.key}={self.value[:50]}...)>"


class Database:
    """Database manager for HA Boss."""

    def __init__(self, db_path: Path | str, echo: bool = False) -> None:
        """Initialize database manager.

        Args:
            db_path: Path to SQLite database file
            echo: Enable SQL query logging
        """
        self.db_path = Path(db_path)
        self.echo = echo

        # Create async engine
        db_url = f"sqlite+aiosqlite:///{self.db_path}"
        self.engine = create_async_engine(db_url, echo=echo)

        # Create session factory
        self.async_session = async_sessionmaker(
            self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )

    async def init_db(self) -> None:
        """Initialize the database: create a fresh one, or upgrade an existing one.

        A new, empty database gets the current schema and is stamped
        CURRENT_DB_VERSION. An older one is backed up and migrated first; one older
        than OLDEST_UPGRADABLE_DB_VERSION, one newer than this release, and one with
        tables but no schema version are refused without being changed.

        Raises:
            DatabaseError: If the database can't be upgraded or initialization fails
        """
        try:
            # Create parent directory if it doesn't exist
            self.db_path.parent.mkdir(parents=True, exist_ok=True)

            # Migrate before create_all: the v13 rebuild must see the old tables as
            # they are, not alongside empty ones create_all would add.
            current_version = await self.get_version()
            if current_version is None:
                await self._check_empty()
            elif current_version > CURRENT_DB_VERSION:
                raise DatabaseError(
                    f"Database {self.db_path} is too new (v{current_version}, this HA Boss "
                    f"supports v{CURRENT_DB_VERSION}). Update HA Boss."
                )
            elif current_version < CURRENT_DB_VERSION:
                await self._run_migrations(current_version)

            # Create any missing tables (all of them for a new database)
            async with self.engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)

            # Set initial version if this is a new database
            await self._ensure_version()
        except DatabaseError:
            raise
        except Exception as e:
            raise DatabaseError(f"Failed to initialize database: {e}") from e

    async def _check_empty(self) -> None:
        """Refuse a database that has tables but no schema version.

        create_all would skip its existing tables and the database would be stamped
        current without matching the current schema.

        Raises:
            DatabaseError: If the database has any table besides schema_version
        """
        async with self.engine.connect() as conn:
            result = await conn.execute(
                text(
                    "SELECT name FROM sqlite_master WHERE type = 'table' "
                    "AND name NOT LIKE 'sqlite_%' AND name != :version_table ORDER BY name"
                ),
                {"version_table": DatabaseVersion.__tablename__},
            )
            tables = [name for (name,) in result]
        if tables:
            raise DatabaseError(
                f"Database {self.db_path} has tables ({', '.join(tables)}) but no schema "
                "version, so HA Boss can't tell how to upgrade it. Point database.path at "
                "another file, or delete this one and let HA Boss create a new one."
            )

    async def _ensure_version(self) -> None:
        """Ensure database version is set (initialize if new database)."""
        async with self.async_session() as session:
            # Check if version table has any records
            result = await session.execute(select(DatabaseVersion))
            version_record = result.scalars().first()

            if version_record is None:
                # New database - set current version
                new_version = DatabaseVersion(
                    version=CURRENT_DB_VERSION,
                    description=f"Initial schema v{CURRENT_DB_VERSION}",
                )
                session.add(new_version)
                await session.commit()

    async def _run_migrations(self, current_version: int) -> None:
        """Upgrade the database from current_version to CURRENT_DB_VERSION.

        Uses the migration registry to find the migrations to run, and creates a
        backup before running them.

        Args:
            current_version: The database's schema version (below CURRENT_DB_VERSION)

        Raises:
            DatabaseError: If the database is too old to upgrade, or a migration fails
        """
        from ha_boss.core.migrations import MIGRATION_REGISTRY

        if current_version < OLDEST_UPGRADABLE_DB_VERSION:
            raise DatabaseError(
                f"Database {self.db_path} has schema v{current_version}; this version of "
                f"HA Boss can only upgrade databases from v{OLDEST_UPGRADABLE_DB_VERSION}. "
                "Either run the previous HA Boss release (commit f63bc3c) once to upgrade "
                f"it to v{OLDEST_UPGRADABLE_DB_VERSION}, then start this version again; or delete "
                f"{self.db_path} and let HA Boss create a new one (it only holds alert "
                "history, discovery data that is rebuilt at startup, and runtime state)."
            )

        migrations = MIGRATION_REGISTRY.get_migrations_for_upgrade(
            current_version, CURRENT_DB_VERSION
        )

        logger.info(
            f"Running {len(migrations)} migration(s) from v{current_version} to v{CURRENT_DB_VERSION}"
        )
        for m in migrations:
            logger.info(f"  - v{m.target_version}: {m.description}")

        # Create backup before any migrations
        backup_path = await self._backup_database(current_version)
        logger.info(f"Created database backup at: {backup_path}")

        try:
            # Run migrations sequentially
            for migration in migrations:
                prev_version = migration.target_version - 1
                logger.info(
                    f"Running migration: v{prev_version} → v{migration.target_version} "
                    f"({migration.description})"
                )

                async with self.async_session() as session:
                    await migration.migrate_func(session)

                logger.info(f"Migration to v{migration.target_version} completed successfully")

            # Verify final version
            final_version = await self.get_version()
            if final_version != CURRENT_DB_VERSION:
                raise DatabaseError(
                    f"Migration completed but version mismatch: "
                    f"expected v{CURRENT_DB_VERSION}, got v{final_version}"
                )

            logger.info(f"All migrations completed. Database now at v{CURRENT_DB_VERSION}")

        except Exception as e:
            logger.error(f"Migration failed: {e}", exc_info=True)
            logger.error(f"Database backup available at: {backup_path}")
            raise DatabaseError(f"Failed to run migrations: {e}") from e

    async def _backup_database(self, version: int) -> Path:
        """Create a backup of the database before migration.

        Args:
            version: Current database version (used in backup filename)

        Returns:
            Path to the backup file

        Raises:
            DatabaseError: If backup fails
        """
        import shutil

        timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        stem = f"{self.db_path.stem}_v{version}_backup_{timestamp}"
        backup_path = self.db_path.parent / f"{stem}{self.db_path.suffix}"
        # Never overwrite an earlier backup (e.g. two starts in the same second).
        n = 1
        while backup_path.exists():
            backup_path = self.db_path.parent / f"{stem}_{n}{self.db_path.suffix}"
            n += 1

        try:
            # Close connections before backup to ensure data is flushed
            await self.engine.dispose()

            # Copy the database file
            shutil.copy2(self.db_path, backup_path)

            # Recreate the engine after backup
            self.engine = create_async_engine(
                f"sqlite+aiosqlite:///{self.db_path}",
                echo=False,
            )
            self.async_session = async_sessionmaker(
                self.engine,
                class_=AsyncSession,
                expire_on_commit=False,
            )

            logger.info(f"Database backup created: {backup_path}")
            return backup_path

        except Exception as e:
            raise DatabaseError(f"Failed to create database backup: {e}") from e

    async def get_version(self) -> int | None:
        """Get current database schema version.

        Returns:
            Current version number, or None if schema_version is missing or empty
        """
        async with self.async_session() as session:
            exists = await session.scalar(
                text("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = :name"),
                {"name": DatabaseVersion.__tablename__},
            )
            if not exists:
                return None
            result = await session.execute(
                select(DatabaseVersion).order_by(DatabaseVersion.version.desc())
            )
            version_record = result.scalars().first()
            return version_record.version if version_record else None

    async def validate_version(self) -> tuple[bool, str]:
        """Validate database schema version.

        Returns:
            Tuple of (is_valid, message)
        """
        current_version = await self.get_version()

        if current_version is None:
            return False, "Database not initialized"

        if current_version < CURRENT_DB_VERSION:
            return (
                False,
                f"Database outdated (v{current_version}, need v{CURRENT_DB_VERSION}). Restart HA Boss to upgrade it.",
            )

        if current_version > CURRENT_DB_VERSION:
            return (
                False,
                f"Database too new (v{current_version}, app supports v{CURRENT_DB_VERSION}). Update HA Boss.",
            )

        return True, f"Database version v{current_version} is current"

    async def close(self) -> None:
        """Close database connections."""
        await self.engine.dispose()

    async def __aenter__(self) -> "Database":
        """Enter async context manager."""
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc_val: BaseException | None, exc_tb: object
    ) -> None:
        """Exit async context manager."""
        await self.close()

    async def cleanup_old_records(self, retention_days: int) -> dict[str, int]:
        """Clean up old records based on retention policy.

        Args:
            retention_days: Keep records newer than this many days

        Returns:
            Dictionary with counts of deleted records per table
        """
        cutoff_date = datetime.now(UTC) - timedelta(days=retention_days)
        deleted_counts = {}

        async with self.async_session() as session:
            # Clean up old health events
            result = await session.execute(
                select(HealthEvent).where(HealthEvent.timestamp < cutoff_date)
            )
            old_events = result.scalars().all()
            for event in old_events:
                await session.delete(event)
            deleted_counts["health_events"] = len(old_events)

            await session.commit()

        return deleted_counts


async def init_database(db_path: Path | str, echo: bool = False) -> Database:
    """Initialize database and create tables.

    Args:
        db_path: Path to SQLite database file
        echo: Enable SQL query logging

    Returns:
        Initialized database manager
    """
    db = Database(db_path, echo=echo)
    await db.init_db()
    return db
