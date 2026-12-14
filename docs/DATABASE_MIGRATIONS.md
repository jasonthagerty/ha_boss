# Database Migrations

HA Boss stores its data in one SQLite file (`database.path`, `/data/ha_boss.db` in
Docker). This page covers how its schema is versioned and upgraded.

**Current schema version:** v13

## What the database holds

The ORM models in `ha_boss/core/database.py` are the whole schema:

| Table | Contents |
|-------|----------|
| `health_events` | Alert history (pruned after `database.retention_days`) |
| `automations`, `scenes`, `scripts` | Auto-discovery registry |
| `automation_entities`, `scene_entities`, `script_entities` | Which entities each one references |
| `discovery_refreshes` | Discovery run history |
| `runtime_config` | Runtime configuration overrides |
| `schema_version` | One row per schema version applied |

Discovery data is rebuilt from Home Assistant at startup, so deleting the database
loses only the alert history.

## Startup

`Database.init_db()` reads the newest `schema_version` row:

| Database | What happens |
|----------|--------------|
| Empty (no tables, or only an empty `schema_version`) | Tables created from the ORM models, stamped `CURRENT_DB_VERSION` |
| Tables but no `schema_version` row | Startup fails without changing it (it can't be stamped or upgraded) |
| At `CURRENT_DB_VERSION` | Nothing |
| Older, at least `OLDEST_UPGRADABLE_DB_VERSION` (v12) | Backed up to `<name>_v<N>_backup_<YYYYMMDD_HHMMSS>.db` next to it, then migrated |
| Older than v12 | Startup fails with a `DatabaseError` explaining the options below |
| Newer than this release | Startup fails ("too new") without changing it |

## v13: the schema squash

v13 replaced the v3–v12 migration chain with one migration
(`core/migrations/v13_rebuild_schema.py`) that rebuilds a v12 database to the ORM
schema in a single transaction:

1. Every table the ORM doesn't model (other than `schema_version`) is dropped, with its
   indexes: the data of removed features (`entities`, `integrations`, `state_history`,
   healing, automation tracking, `out_of_scope_audit_status`, ...). The log names each.
2. Each ORM table is renamed aside, recreated from the ORM metadata (with its indexes)
   and refilled from the columns the old and new table share. When the old table has an
   `instance_id` column (multi-instance support, removed), only rows under `default` are
   kept. A NOT NULL column with no counterpart in the old table is filled from its scalar
   ORM default, or the migration fails.
3. A `schema_version` row for v13 is added.

If any step fails, the transaction rolls back and the database is left at v12; the
backup taken before is named in the log. Dropping tables doesn't shrink the file. To
reclaim the space, stop HA Boss and VACUUM it. On the host, if `sqlite3` is installed:

```bash
docker compose stop haboss
sqlite3 ./data/ha_boss.db VACUUM
docker compose start haboss
```

The image has no `sqlite3` binary, but its Python can do it:

```bash
docker compose stop haboss
docker compose run --rm --no-deps --entrypoint python haboss \
  -c "import sqlite3; sqlite3.connect('/data/ha_boss.db').execute('VACUUM')"
docker compose start haboss
```

### Databases older than v12

This release can't upgrade them. Either:

- run the previous release (commit `f63bc3c`) once; it upgrades any older database to
  v12. Then start this release, which rebuilds it to v13; or
- delete the database file. HA Boss creates a new one and rediscovers everything; the
  alert history is lost.

## Adding a migration

1. Change the models in `ha_boss/core/database.py` and bump `CURRENT_DB_VERSION`.
2. Add `ha_boss/core/migrations/v<N>_<description>.py` with
   `async def migrate_v<N-1>_to_v<N>(session: AsyncSession) -> None`. It changes the
   schema and inserts its own `schema_version` row.
3. Register it in `_load_migrations()` in `ha_boss/core/migrations/__init__.py`.
4. Make it a no-op for changes already present. The v13 rebuild creates the *current*
   ORM tables, so a v12 database being upgraded already has your change when your
   migration runs (check `PRAGMA table_info` before `ALTER TABLE ... ADD COLUMN`, use
   `CREATE ... IF NOT EXISTS`).
5. Test it: a fresh install, an upgrade from the previous version, and an upgrade from
   the v12 fixtures in `tests/core/fixtures/` (see `tests/core/test_migrations.py`).

SQLite notes: the `sqlite3` driver doesn't open a transaction before DDL, so a migration
that must be atomic issues `BEGIN` itself (as v13 does). `PRAGMA foreign_keys` has no
effect inside a transaction. No HA Boss table has a foreign key.
