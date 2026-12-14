"""Database migration system for HA Boss.

Migrations upgrade an existing database's schema, one version at a time; fresh
installs get the current schema from the ORM models directly and run none.

v13 squashed the old v3-v12 chain: its single migration rebuilds a v12 database to
the ORM schema, and databases older than v12 are refused (see
``OLDEST_UPGRADABLE_DB_VERSION`` in ``ha_boss.core.database``).

Adding a new migration:
    1. Bump CURRENT_DB_VERSION and change the ORM models in core/database.py.
    2. Create v{N}_description.py with an async migrate_v{N-1}_to_v{N}(session)
       that changes the schema and inserts its own schema_version row.
    3. Register it in _load_migrations() below.

    The v13 rebuild creates tables from the *current* ORM models, so a v12 database
    upgraded later gets the newest schema before your migration runs: make it a no-op
    for changes already present (e.g. check PRAGMA table_info before ADD COLUMN).
"""

import logging
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


@dataclass
class Migration:
    """Represents a database migration."""

    target_version: int
    migrate_func: Callable[[AsyncSession], Coroutine[Any, Any, None]]
    description: str


class MigrationRegistry:
    """Registry of migrations, queried for the path between two versions."""

    def __init__(self) -> None:
        self._migrations: dict[int, Migration] = {}

    def register(
        self,
        target_version: int,
        migrate_func: Callable[[AsyncSession], Coroutine[Any, Any, None]],
        description: str,
    ) -> None:
        """Register a migration.

        Args:
            target_version: The version this migration upgrades TO
            migrate_func: Async function that performs the migration
            description: Human-readable description of the migration
        """
        if target_version in self._migrations:
            logger.warning(f"Overwriting existing migration for version {target_version}")

        self._migrations[target_version] = Migration(
            target_version=target_version,
            migrate_func=migrate_func,
            description=description,
        )

    def get_migrations_for_upgrade(self, from_version: int, to_version: int) -> list[Migration]:
        """Get all migrations needed to upgrade from one version to another.

        Args:
            from_version: Current database version
            to_version: Target database version

        Returns:
            Migrations with from_version < target_version <= to_version, in order
        """
        return sorted(
            (m for v, m in self._migrations.items() if from_version < v <= to_version),
            key=lambda m: m.target_version,
        )

    @property
    def latest_version(self) -> int:
        """Get the latest version available in the registry."""
        return max(self._migrations, default=0)


# Global migration registry
MIGRATION_REGISTRY = MigrationRegistry()


def _load_migrations() -> None:
    """Load and register all migration modules."""
    from ha_boss.core.migrations.v13_rebuild_schema import migrate_v12_to_v13

    MIGRATION_REGISTRY.register(
        target_version=13,
        migrate_func=migrate_v12_to_v13,
        description="Rebuild schema: drop legacy tables and instance_id columns",
    )


_load_migrations()
