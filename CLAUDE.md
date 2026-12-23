# CLAUDE.md

Guidance for Claude Code when working in this repository.

## What HA Boss is (and is not)

HA Boss is a small, **headless monitor-and-notify watchdog** for Home Assistant.
It connects over WebSocket, scopes itself (via auto-discovery) to the entities
referenced in your automations/scenes/scripts, and **notifies** you when one goes
`unavailable`/`unknown` or stale. It is intentionally **read-only**: it does not
modify Home Assistant.

It runs as a single Docker container (SQLite, no HTTP server, process-based
healthcheck).

**Removed and gone — do not reintroduce or assume these exist:**
- ❌ Auto-healing / integration reload (cascade, healers, healing plans)
- ❌ AI / LLM layer (Ollama, Claude, anomaly detection, weekly summaries, pattern
  collection, reliability analysis, AI-enhanced notifications)
- ❌ REST API + web dashboard (FastAPI/uvicorn)
- ❌ MCP server
- ❌ Automation analysis + usage tracking
- ❌ Out-of-scope audit (periodic digest of unavailable entities no automation uses) —
  superseded by Home Assistant's per-integration Health view
- ❌ `IntegrationDiscovery` (`discovery/integration_manager.py`) and entity/state
  persistence: the `entities`, `integrations` and `state_history` tables are no longer
  written or modelled. `IntegrationClassifier` is the entity→integration map;
  `StateTracker` is in-memory only

> `core/config_service.py` was removed in Phase 6. `HealingConfig`,
> `IntelligenceConfig`, and `OutcomeValidationConfig` no longer exist in
> `core/config.py`. The ORM models for the removed features are gone too, and so are
> their tables: the v13 migration drops every table the ORM doesn't model. The ORM
> in `core/database.py` is the whole schema; there is no `instance_id` column (HA Boss
> monitors one Home Assistant).

## Architecture (current packages under `ha_boss/`)

- `core/` — config (Pydantic), database (SQLAlchemy async + migrations), ha_client
  (REST + a one-shot WS helper for manifests/entity-registry), types, exceptions.
- `monitoring/` — `state_tracker` (in-memory cache, **scoped by discovery**),
  `health_monitor` (detects unavailable/unknown/stale + cloud-aware grace),
  `websocket_client` (events + reload-triggered discovery refresh + config entry/flow
  subscriptions + repairs events), `config_entry_monitor` (integration failure/reauth
  alerts), `repairs_monitor` (Home Assistant Repairs issue alerts),
  `action_verifier`.
- `discovery/` — `entity_discovery` (auto-discovery from automations/scenes/scripts;
  `used_by()` names what references an entity, for alerts),
  `integration_classifier` (entity → integration domain/config entry/device + `iot_class`
  via HA entity/device registries, config entries + manifests: cloud detection, alert
  integration links and alert grouping).
- `notifications/` — `manager` (HA persistent + CLI + mobile-push channels),
  `templates`, `escalation` (`NotificationEscalator`, the notify facade), `alert_groups`
  (`AlertGrouper`: entity alerts grouped per device, rolled up per config entry).
- `service/` — `main.py` orchestration (`HABossService`).
- `cli/` — Typer CLI (`haboss`): `start`, `status`, `init`, `config`, `db`.

Flow: WebSocket → StateTracker (discovery-scoped) → HealthMonitor → (after grace, with
the classifier's device/config entry and discovery's `used_by`)
NotificationEscalator → AlertGrouper (queues; a 5 s periodic flush sends one alert per
device / rolled-up config entry, updated in place) → HA persistent notification +
optional mobile push. `HealthIssue.is_cloud` (set by the classifier) makes the monitor
use a longer grace and drops mobile push for all-cloud groups.
Integrations: WebSocket `config_entries/subscribe` + `config_entries/flow/subscribe`
→ ConfigEntryMonitor (failed states + reauth flows, checked every 30 s) → (after
grace) NotificationEscalator. Both subscriptions resend a snapshot on reconnect.
While an integration alert is up, AlertGrouper holds back mobile push for entity alerts
whose entities all belong to integrations whose alert pushed (released if still
unhealthy 2 min after recovery).
Repairs: `repairs_issue_registry_updated` events (and every reconnect, and every
5 min) → RepairsMonitor lists `repairs/list_issues` (titles via
`frontend/get_translations`; checked every 30 s, grace, `min_severity`) →
NotificationEscalator.

## Development

Python **3.12 only** (CI and all tooling target 3.12).

```bash
uv venv --python 3.12 && source .venv/bin/activate
uv pip install -e ".[dev]"

# before pushing:
black --check . && ruff check . && mypy ha_boss && pytest
```

CLI entry point: `haboss = ha_boss.cli.commands:app`.

### Conventions

- Async for all I/O; complete type hints; Google-style docstrings on public APIs.
- Line length 100 (black + ruff).
- New config → Pydantic models in `core/config.py`. New tables/columns → change
  the ORM, plus a migration in `core/migrations/` (register it + bump
  `CURRENT_DB_VERSION`; each migration inserts its own `schema_version` row). Schema
  v13 squashed v3–v12: only v12 databases upgrade (one rebuild to the ORM schema),
  older ones are refused. That rebuild creates the *current* ORM tables, so a later
  migration must be a no-op for changes a v12 → v13 upgrade already made (e.g. check
  `PRAGMA table_info` before `ADD COLUMN`). Upgrade tests load the v12 SQL fixtures
  in `tests/core/fixtures/`.
- Tests mirror source layout under `tests/`; keep coverage high; new behavior
  needs tests.
- Keep PRs small and focused.

### Known pre-existing test wart

`tests/notifications/test_templates.py::test_format_time_ago_naive_datetime` is
DST-sensitive: it fails on a non-UTC host (e.g. America/Chicago in CDT) but passes
in UTC CI. Not caused by current changes.

## Deployment

Production runs in Docker on host `blackbox` (container `ha-boss`), using the
published image `ghcr.io/jasonthagerty/ha-boss:latest` from the plain
`docker-compose.yml` (`pull_policy: always`), not a local build. CI's "Docker Build
and Publish" workflow pushes `:latest` after each merge to `main`, so deploying is a
pull and restart:

```bash
docker tag ghcr.io/jasonthagerty/ha-boss:latest ha-boss:rollback-$(date +%Y%m%d)
docker compose pull haboss
docker image inspect ghcr.io/jasonthagerty/ha-boss:latest \
  --format '{{index .Config.Labels "org.opencontainers.image.revision"}}'  # = main's SHA?
docker compose up -d haboss
```

The deployed `docker-compose.yml` has a **local, uncommitted edit** that uncomments
the `HA_URL`/`HA_TOKEN` `environment:` lines so the container receives them (the
repo template keeps them commented). **Never overwrite blackbox's
`docker-compose.yml`, `.env`, or `config/config.yaml`** — they are
deployment-local. The dev overlay (`docker-compose.dev.yml`, image `ha-boss:dev`)
builds from source for local testing only.

## Workflow

Work on a feature/fix branch off `main`; open a PR; CI (`test (3.12)` +
`claude-review`) must pass; squash-merge. `main` is protected.
