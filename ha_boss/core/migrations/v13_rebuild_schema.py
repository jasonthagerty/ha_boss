"""Database migration: v12 → v13 - rebuild the database to the ORM schema.

v13 replaces the v3-v12 migration chain. v12 databases differ by history: fresh
installs got their tables from the ORM models, upgraded ones from the old
migrations (different column defaults, AUTOINCREMENT, missing indexes) and they still
hold the removed features' tables. Rather than patch each shape, this migration
rebuilds every table to the current ORM models, in one transaction:

- Tables the ORM doesn't model (other than schema_version) are dropped: the removed
  features' data (entities, integrations, state_history, healing, automation
  tracking, out-of-scope audit, ...). Their indexes go with them.
- Each ORM table is renamed aside, recreated from the ORM metadata with its
  indexes, refilled from the columns the old and new table share, and the old copy
  is dropped. If the old table has an instance_id column (multi-instance support,
  removed), only the 'default' rows are kept: every other instance id was orphaned.
  A NOT NULL column the old table lacks is filled from its scalar ORM default, or
  the migration fails (and rolls back) rather than guess. Old tables may lack the
  unique indexes the new ones have (upgraded databases never got some), so for each
  unique key only the row with the lowest id is copied; the rest are logged and
  dropped.
- schema_version is kept as is and gets the v13 row.

No ORM table has a foreign key; the legacy tables that do are dropped first. Foreign
key enforcement is off by default in SQLite and HA Boss never enables it; the
migration switches it off explicitly anyway, so a drop can't cascade or fail on it.
"""

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Connection, Index, Table, UniqueConstraint, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.schema import ScalarElementColumnDefault

from ha_boss.core.database import Base, DatabaseVersion

logger = logging.getLogger(__name__)

TARGET_VERSION = 13

# The instance id HA Boss stored its rows under (the url/token config's id).
KEPT_INSTANCE_ID = "default"

_ASIDE_PREFIX = "_v12_"


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _columns(conn: Connection, table_name: str) -> list[str]:
    return [row[1] for row in conn.exec_driver_sql(f"PRAGMA table_info({_quote(table_name)})")]


def _fill_values(table: Table, old_columns: set[str]) -> dict[str, Any]:
    """Values for NOT NULL columns the old table lacks; raise if one has none."""
    fill: dict[str, Any] = {}
    for col in table.columns:
        if col.name in old_columns or col.nullable or col.primary_key:
            continue
        if col.server_default is not None:
            continue
        if isinstance(col.default, ScalarElementColumnDefault):
            fill[col.name] = col.default.arg
            continue
        raise RuntimeError(
            f"Cannot rebuild {table.name}: NOT NULL column {col.name} has no "
            "counterpart in the v12 table and no default"
        )
    return fill


def _unique_keys(table: Table) -> list[list[str]]:
    """Column lists of the table's unique indexes and constraints (not its primary key)."""
    keys: list[list[str]] = []
    for item in [*table.indexes, *table.constraints]:
        if (isinstance(item, Index) and item.unique) or isinstance(item, UniqueConstraint):
            keys.append([c.name for c in item.columns])
    return keys


def _rebuild(conn: Connection) -> None:
    """Rebuild the schema; runs inside the transaction the caller opened."""
    existing = {
        row[0]
        for row in conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    orm_tables = [t for t in Base.metadata.sorted_tables if t.name != DatabaseVersion.__tablename__]

    # Check every table before changing anything
    old_columns = {t.name: _columns(conn, t.name) for t in orm_tables if t.name in existing}
    fills = {
        name: _fill_values(Base.metadata.tables[name], set(cols))
        for name, cols in old_columns.items()
    }

    legacy = sorted(existing - set(Base.metadata.tables))
    if legacy:
        logger.info(
            f"Dropping {len(legacy)} table(s) no longer used (with their indexes): "
            + ", ".join(legacy)
        )
    for name in legacy:
        rows = conn.exec_driver_sql(f"SELECT COUNT(*) FROM {_quote(name)}").scalar_one()
        conn.exec_driver_sql(f"DROP TABLE {_quote(name)}")
        logger.info(f"  dropped {name} ({rows} rows)")

    for table in orm_tables:
        if table.name not in old_columns:
            table.create(conn)
            logger.info(f"  created {table.name}")
            continue

        aside = _ASIDE_PREFIX + table.name
        conn.exec_driver_sql(f"ALTER TABLE {_quote(table.name)} RENAME TO {_quote(aside)}")
        # The old indexes moved with the table but keep their names; free them
        for (index_name,) in conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = ? "
            "AND sql IS NOT NULL",
            (aside,),
        ).all():
            conn.exec_driver_sql(f"DROP INDEX {_quote(index_name)}")
        table.create(conn)

        cols = [c.name for c in table.columns if c.name in old_columns[table.name]]
        fill = fills[table.name]
        target = ", ".join(_quote(c) for c in [*cols, *fill])
        source = ", ".join([*(_quote(c) for c in cols), *(f":fill_{c}" for c in fill)])
        instance_filter = "1"
        if "instance_id" in old_columns[table.name]:
            instance_filter = f"instance_id = '{KEPT_INSTANCE_ID}'"
        # One row per unique key: the one with the lowest id
        dedup = "".join(
            f" AND id IN (SELECT MIN(id) FROM {_quote(aside)} WHERE {instance_filter} "
            f"GROUP BY {', '.join(_quote(c) for c in key)})"
            for key in _unique_keys(table)
        )
        conn.execute(
            text(
                f"INSERT INTO {_quote(table.name)} ({target}) "
                f"SELECT {source} FROM {_quote(aside)} WHERE {instance_filter}{dedup}"
            ),
            {f"fill_{c}": v for c, v in fill.items()},
        )

        total = conn.exec_driver_sql(f"SELECT COUNT(*) FROM {_quote(aside)}").scalar_one()
        in_scope = conn.exec_driver_sql(
            f"SELECT COUNT(*) FROM {_quote(aside)} WHERE {instance_filter}"
        ).scalar_one()
        kept = conn.exec_driver_sql(f"SELECT COUNT(*) FROM {_quote(table.name)}").scalar_one()
        conn.exec_driver_sql(f"DROP TABLE {_quote(aside)}")
        dropped = set(old_columns[table.name]) - set(cols)
        notes = []
        if total > in_scope:
            notes.append(f"{total - in_scope} under other instance ids")
        if in_scope > kept:
            notes.append(f"{in_scope - kept} duplicates")
        if dropped:
            notes.append(f"columns {', '.join(sorted(dropped))}")
        logger.info(
            f"  rebuilt {table.name}: kept {kept} of {total} rows"
            + (f" (dropped {'; '.join(notes)})" if notes else "")
        )


async def migrate_v12_to_v13(session: AsyncSession) -> None:
    """Migrate database from v12 to v13.

    Args:
        session: Database session

    Raises:
        RuntimeError: If migration fails (nothing is changed)
    """
    logger.info("Starting migration from v12 to v13 (schema rebuild)")
    connection = await session.connection()

    # PRAGMA foreign_keys is a no-op inside a transaction: set it before BEGIN.
    await connection.exec_driver_sql("PRAGMA foreign_keys = OFF")
    try:
        # pysqlite only opens transactions implicitly before DML, so DDL would
        # autocommit statement by statement; open one explicitly to make the
        # rebuild all-or-nothing.
        await connection.exec_driver_sql("BEGIN")
        await connection.run_sync(_rebuild)
        session.add(
            DatabaseVersion(
                version=TARGET_VERSION,
                applied_at=datetime.now(UTC),
                description="Rebuild schema: drop legacy tables and instance_id columns",
            )
        )
        await session.commit()
    except Exception as e:
        await session.rollback()
        logger.error("Migration v12 → v13 failed: %s", e, exc_info=True)
        raise RuntimeError(f"Migration failed: {e}") from e

    logger.info("Migration v12 → v13 completed successfully")
