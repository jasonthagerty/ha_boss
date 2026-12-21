# Configuration

Complete configuration reference for HA Boss, covering all settings, environment variables, and deployment scenarios.

## Table of Contents

- [Overview](#overview)
- [Configuration Files](#configuration-files)
- [Configuration Sections](#configuration-sections)
  - [Home Assistant](#home-assistant)
  - [Monitoring](#monitoring)
  - [Notifications](#notifications)
  - [Database](#database)
  - [Logging](#logging)
  - [WebSocket](#websocket)
  - [REST API](#rest-api)
- [Environment Variables](#environment-variables)
- [Operational Modes](#operational-modes)
- [Example Configurations](#example-configurations)
- [Configuration Validation](#configuration-validation)
- [Best Practices](#best-practices)
- [Troubleshooting](#troubleshooting)

## Overview

HA Boss uses a **hybrid configuration approach**:

1. **YAML Configuration File** (`config/config.yaml`): Primary configuration with all settings
2. **Environment Variables**: Secrets and deployment-specific overrides
3. **Pydantic Validation**: Strong type checking and validation at startup

### Configuration Hierarchy

Settings are loaded in this order (later overrides earlier):
1. Default values (defined in code)
2. YAML configuration file
3. Environment variables (using `__` delimiter for nested fields)

### Quick Start

```bash
# 1. Copy example configuration
cp config/config.yaml.example config/config.yaml

# 2. Copy environment file
cp .env.example .env

# 3. Edit required settings
nano config/config.yaml  # Set Home Assistant URL
nano .env                # Set HA_TOKEN

# 4. Validate configuration
haboss config validate

# 5. Start HA Boss
docker-compose up -d
```

## Configuration Files

### config.yaml Location

HA Boss picks the config file in this order of precedence:

1. `--config /path/to/config.yaml` on the command line
2. The `CONFIG_PATH` environment variable (the file must exist: a `CONFIG_PATH` naming a missing file is an error, not a fallback to the search paths)
3. The first of these that exists:
   1. `./config.yaml` (current directory)
   2. `./config/config.yaml` (config subdirectory)
   3. `/config/config.yaml` (Docker volume mount)

```bash
# Via environment variable
export CONFIG_PATH=/path/to/config.yaml

# Via command line (wins over CONFIG_PATH)
haboss start --config /path/to/config.yaml
```

The Docker image sets the working directory to `/app`, and `docker-compose.yml` sets `CONFIG_PATH=/app/config/config.yaml`, the same file the search paths find there (`./config/config.yaml`).

### Environment File Location

- **Docker**: `.env` in project root (same directory as `docker-compose.yml`)
- **Local development**: `config/.env` or `.env` in project root
- **Production**: Use environment-specific files (`.env.production`, etc.)

### File Structure

```
ha_boss/
├── config/
│   ├── config.yaml          # Main configuration
│   └── .env                 # Local development secrets
├── .env                     # Docker secrets (root level)
├── .env.example             # Example environment file
└── config.yaml.example      # Example configuration
```

## Configuration Sections

### Home Assistant

Connection settings for your Home Assistant instance.

| Setting | Type | Required | Default | Description |
|---------|------|----------|---------|-------------|
| `url` | string | Yes | - | Home Assistant URL |
| `token` | string | Yes | - | Long-lived access token |

**Example**:
```yaml
home_assistant:
  url: "http://homeassistant.local:8123"
  token: "${HA_TOKEN}"  # Load from environment variable
```

HA Boss monitors one Home Assistant. To monitor several, run one HA Boss container per
Home Assistant. The old `instances` list is deprecated: a single entry still loads (with a
warning; move its `url`/`token` up to `home_assistant`), two or more fail validation.

**Environment Variables**:
- `HA_URL` / `HA_TOKEN` through the `"${HA_URL}"` / `"${HA_TOKEN}"` placeholders above
- `HOME_ASSISTANT__URL` / `HOME_ASSISTANT__TOKEN` (only when config.yaml has no `url`/`token`)

**Notes**:
- URL is automatically stripped of trailing slashes
- Token can use `${VAR}` syntax to load from environment
- Create token at: `http://your-ha/profile` → Long-Lived Access Tokens
- Token grants full API access (protect like a password)

**Validation**:
- URL must be valid HTTP/HTTPS endpoint
- Token cannot be empty or placeholder (`${...}`)

---

### Monitoring

Entity monitoring configuration for state tracking and health checks.

| Setting | Type | Default | Range | Description |
|---------|------|---------|-------|-------------|
| `include` | list[string] | `[]` | - | Entity patterns to add to the auto-discovered set, matched against all current HA entities on each discovery refresh (new matches are added and entities that stop matching are dropped at that refresh). With auto-discovery off, a non-empty `include` instead limits monitoring to matches (see [Auto-Discovery](Auto-Discovery)) |
| `exclude` | list[string] | See below | - | Entity patterns to exclude (wins over `include`) |
| `unavailable_ok` | list[string] | `[]` | - | Entity patterns for which `unavailable` is normal (e.g. a TV that reports unavailable when off). Matching entities aren't alerted for `unavailable` or `unknown` |
| `unknown_ok_domains` | list[string] | `button`, `input_button`, `scene`, `event`, `notify`, `conversation`, `tts`, `stt`, `wake_word`, `ai_task` | - | Domains whose normal state is `unknown` (state is the last-used timestamp, `unknown` until first use). `unknown` isn't alerted for them; `unavailable` still is. Setting it replaces the default list |
| `grace_period_seconds` | integer | `300` | ≥ 0 | Grace period before entity considered unavailable |
| `reconnect_settle_seconds` | integer | `120` | ≥ 0 | After every WebSocket connect, including the first at startup, issue reporting waits this long so a Home Assistant restart doesn't alert on everything; an entity alerts a full grace period after its last check in the window. `0` disables |
| `stale_entities` | list | `[]` | glob patterns | Entities to check for staleness. **Empty = stale detection off.** HA only updates `last_updated` on a state change, so list only entities expected to change regularly |
| `stale_threshold_seconds` | integer | `3600` | ≥ 0 | Seconds without a state change before a `stale_entities` match is stale |
| `snapshot_interval_seconds` | integer | `300` | ≥ 60 | REST API snapshot interval for validation |

**Integration (config entry) alerts** (`monitoring.config_entries`): alert when a
Home Assistant integration fails or needs re-authentication. Covers every config
entry, not only those behind auto-discovered entities. Disabled entries and ignored
discoveries are never flagged. Needs an admin token (the commands used are admin-only;
with a non-admin token HA Boss logs a warning and carries on without these alerts).

| Setting | Type | Default | Range | Description |
|---------|------|---------|-------|-------------|
| `enabled` | boolean | `true` | - | Alert on config entries in `setup_error`, `setup_retry`, `migration_error` or `failed_unload`, or with a reauth request open |
| `grace_period_seconds` | integer | `300` | ≥ 0 | How long the problem must last before alerting. A cloud integration's setup failure uses `cloud_handling.grace_period_seconds` instead (when set) and follows `cloud_handling.suppress_mobile_push`; a reauth request always uses this grace and always pushes |
| `ignore` | list[string] | `[]` | glob patterns | Integration domains or config entry IDs never to alert on |

One alert per config entry: a reauth request wins over a failed state, the alert is
replaced if the problem changes (e.g. retrying setup → needs re-authentication), and
it is cleared, without a recovery notification, once the entry is healthy again.

**Repair issue alerts** (`monitoring.repairs`): alert when Home Assistant lists an
issue in its Repairs dashboard (Settings → Repairs), e.g. a device that needs
attention or a setup that breaks in a coming release. HA Boss lists the issues when
Home Assistant reports a change, on every reconnect, and at least every 5 minutes.

| Setting | Type | Default | Range | Description |
|---------|------|---------|-------|-------------|
| `enabled` | boolean | `true` | - | Alert on repair issues |
| `min_severity` | string | `error` | `warning`, `error`, `critical` | Least severe issue to alert on. Most warnings are deprecation notices; set `warning` to be alerted on those too |
| `grace_period_seconds` | integer | `300` | ≥ 0 | How long an issue must stay listed before alerting |
| `ignore` | list[string] | `[]` | glob patterns | Integration domains (the one that raised the issue, or the one it is about) or repair issue IDs never to alert on |

One alert per issue, as a Home Assistant persistent notification and mobile push
that open the Repairs dashboard. It goes out once. Its Home Assistant notification is
cleared, without a recovery notification, when you ignore the issue in Home Assistant,
or 5 minutes after Home Assistant stops listing it (most issues disappear while Home
Assistant restarts until their integration raises them again). Issues you ignored in
Home Assistant are never alerted. An issue still listed when HA Boss restarts is
alerted again.

**Default Exclusions**:
```yaml
monitoring:
  exclude:
    - "sensor.time*"
    - "sensor.date*"
    - "sensor.uptime*"
    - "sun.sun"
```

**Example: Supplementing Auto-Discovery**:
```yaml
monitoring:
  # Add specific entities on top of auto-discovery. include only ever WIDENS the
  # monitored set; to narrow it, use exclude.
  include:
    - "sensor.freezer_temperature"
    - "binary_sensor.water_leak_*"

  # Exclude noisy entities (exclude always wins)
  exclude:
    - "sensor.time*"
    - "sensor.date*"
    - "sensor.uptime*"
    - "sun.sun"
    - "sensor.last_boot"

  # Faster grace period for critical sensors
  grace_period_seconds: 180  # 3 minutes

  # Opt specific, regularly-reporting sensors in to stale detection
  stale_entities:
    - "sensor.outdoor_temperature"
  stale_threshold_seconds: 7200  # 2 hours
```

**Environment Variables**:
- `MONITORING__GRACE_PERIOD_SECONDS`
- `MONITORING__STALE_THRESHOLD_SECONDS`
- `MONITORING__SNAPSHOT_INTERVAL_SECONDS`

**Pattern Matching**:
- Uses glob patterns (shell-style wildcards)
- `*` matches any characters within a domain
- `**` not needed (flat namespace)
- Examples: `sensor.temp_*`, `light.*`, `binary_sensor.door_*`

**Performance Notes**:
- Monitoring is scoped by auto-discovery to entities used in automations/scenes/scripts
- Use `exclude` to reduce monitoring overhead
- Lower intervals increase CPU/network usage
- Typical setup monitors 50-200 entities

---

### Notifications

Notification delivery configuration for alerts.

| Setting | Type | Default | Description |
|---------|------|---------|-------------|
| `on_issue_detected` | boolean | `true` | Notify when a monitored entity goes unavailable, unknown, or stale |
| `mobile_push_services` | list[string] | `[]` | `notify` services (e.g. `notify.mobile_app_your_phone`) to also send mobile push alerts to; empty = disabled |
| `grouping.enabled` | boolean | `true` | One alert per device for its unhealthy entities, rolled up per integration (below); `false` = one alert per entity |
| `grouping.integration_min_devices` | integer (≥2) | `3` | Roll a config entry's alerts up into one once this many of its devices (or device-less entities) are unhealthy at the same time |

Grouped alerts are updated in place as entities join or recover, and dismissed once
all have recovered. An alert pushes to mobile when it first appears, and again only
when new entities join it 30 minutes or more after its last push; other updates go to
the Home Assistant notification only. An integration alert stays one alert until all
its entities recover (it doesn't split back into device alerts). A group made only of
cloud entities follows `cloud_handling.suppress_mobile_push` (a local entity joining it
later still pushes). After the grace period an alert waits until no entity alert has
changed for 5 seconds (at most about 35 seconds; checked every 5 seconds), so entities that
fail together arrive as one alert. While an integration alert is up (see
`monitoring.config_entries`), an entity alert whose entities all belong to integrations
whose alerts pushed to every configured phone doesn't push. Its Home Assistant notification
names the likely cause. The held-back push goes out once the alert is no longer covered:
its entities are still unhealthy 2 minutes after the integration recovers, an entity from
another integration joins it, or integration monitoring becomes unavailable. An alert
acknowledged on the phone stays gone (its held-back push is dropped) until a new entity
joins it; one dismissed in the Home Assistant UI comes back (without a push)
the next time its entities, or their integration's alert, change.

**Example**:
```yaml
notifications:
  on_issue_detected: true
  mobile_push_services:
    - "notify.mobile_app_your_phone"
  grouping:
    enabled: true
    integration_min_devices: 3
```

**Environment Variables**:
- `NOTIFICATIONS__ON_ISSUE_DETECTED`

---

### Database

SQLite database configuration (health events and auto-discovery data).

| Setting | Type | Default | Range | Description |
|---------|------|---------|-------|-------------|
| `path` | Path | `/data/ha_boss.db` | - | SQLite database path |
| `retention_days` | integer | `30` | ≥ 1 | History retention in days |

**Example**:
```yaml
database:
  path: "/data/ha_boss.db"
  retention_days: 30
```

**Docker Volume Mount**:
```yaml
# docker-compose.yml
services:
  haboss:
    volumes:
      - haboss_data:/data  # Database stored here

volumes:
  haboss_data:
```

**Environment Variables**:
- `DATABASE__PATH`
- `DATABASE__RETENTION_DAYS`

**Database Tables**:

| Table | Purpose | Retention |
|-------|---------|-----------|
| `health_events` | Health check results and state changes | Per `retention_days` |

Discovery data (`automations`, `scenes`, `scripts`, their `*_entities` junctions and
`discovery_refreshes`) is rebuilt from Home Assistant at startup. Upgrading a database
from an older version drops the tables of removed features once (see
[Database Migrations](../DATABASE_MIGRATIONS.md)).

**Database Maintenance**:

Automatic cleanup runs once per day to remove records older than `retention_days`:
```bash
# Manual cleanup
haboss db cleanup --days 30

# Preview without deleting
haboss db cleanup --days 30 --dry-run
```

**Database Location Recommendations**:

- **Docker**: Use named volume (as shown above)
- **Local development**: Use `./data/ha_boss.db` (relative path)
- **Production**: Use absolute path on persistent storage
- **Testing**: Use `:memory:` for in-memory database

**Backup Recommendations**:

```bash
# Backup database (while HA Boss running)
docker exec ha-boss sqlite3 /data/ha_boss.db ".backup /data/ha_boss_backup.db"

# Copy backup to host
docker cp haboss:/data/ha_boss_backup.db ./backup/

# Restore from backup
docker cp ./backup/ha_boss_backup.db haboss:/data/ha_boss.db
docker-compose restart haboss
```

---

### Logging

Logging configuration for application logs and debugging.

| Setting | Type | Default | Options | Description |
|---------|------|---------|---------|-------------|
| `level` | string | `"INFO"` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` | Log level |
| `format` | string | `"text"` | `json`, `text` | Log format |
| `file` | Path | `/data/ha_boss.log` | - | Log file path |
| `max_size_mb` | integer | `10` | ≥ 1 | Max log file size in MB |
| `backup_count` | integer | `5` | ≥ 0 | Number of backup log files to keep |

**Example - Development**:
```yaml
logging:
  level: "DEBUG"
  format: "text"
  file: "/data/ha_boss.log"
  max_size_mb: 10
  backup_count: 5
```

**Example - Production**:
```yaml
logging:
  level: "INFO"
  format: "json"  # Structured logging for log aggregation
  file: "/data/ha_boss.log"
  max_size_mb: 50  # Larger files
  backup_count: 10  # More backups
```

**Environment Variables**:
- `LOGGING__LEVEL`
- `LOGGING__FORMAT`
- `LOGGING__FILE`
- `LOGGING__MAX_SIZE_MB`
- `LOGGING__BACKUP_COUNT`

**Log Levels**:

| Level | Use Case | Typical Output |
|-------|----------|----------------|
| `DEBUG` | Development, troubleshooting | All messages including variable values |
| `INFO` | Normal operation | Startup, detected issues, state changes |
| `WARNING` | Potential issues | Configuration warnings, retry attempts |
| `ERROR` | Recoverable errors | Failed API calls, notification failures |
| `CRITICAL` | Unrecoverable errors | Database corruption, configuration errors |

**Log Formats**:

**Text** (human-readable):
```
2024-11-30 10:15:23 INFO [ha_boss.monitoring] Entity sensor.temp_bedroom became unavailable
```

**JSON** (machine-parseable):
```json
{"timestamp": "2024-11-30T10:15:23Z", "level": "INFO", "logger": "ha_boss.monitoring", "message": "Entity sensor.temp_bedroom became unavailable", "entity_id": "sensor.temp_bedroom"}
```

**Log Rotation**:

Logs automatically rotate when reaching `max_size_mb`:
```
/data/ha_boss.log        # Current log
/data/ha_boss.log.1      # Previous log
/data/ha_boss.log.2
...
/data/ha_boss.log.5      # Oldest log (then deleted)
```

**Viewing Logs**:

```bash
# Docker logs (stdout/stderr)
docker-compose logs -f haboss

# File logs
docker exec ha-boss tail -f /data/ha_boss.log

# Search logs
docker exec ha-boss grep "ERROR" /data/ha_boss.log

# View JSON logs
docker exec ha-boss cat /data/ha_boss.log | jq '.'
```

---

### WebSocket

WebSocket client configuration for real-time state monitoring.

| Setting | Type | Default | Range | Description |
|---------|------|---------|-------|-------------|
| `max_reconnect_delay_seconds` | integer | `300` | ≥ 5 | Cap on the exponential reconnect backoff |
| `reconnect_notify_after_seconds` | integer | `1800` | ≥ 60 | Send a connection-lost notification after being disconnected this long |
| `event_staleness_seconds` | integer | `900` | ≥ 0 | Force a reconnect when no message arrived for this long and a liveness ping goes unanswered (0 disables) |
| `staleness_probe_timeout_seconds` | integer | `15` | ≥ 1 | How long to wait for the liveness ping reply |

**Example**:
```yaml
websocket:
  max_reconnect_delay_seconds: 300
  reconnect_notify_after_seconds: 1800
  event_staleness_seconds: 900
  staleness_probe_timeout_seconds: 15
```

**Environment Variables**:
- `WEBSOCKET__MAX_RECONNECT_DELAY_SECONDS`
- `WEBSOCKET__RECONNECT_NOTIFY_AFTER_SECONDS`
- `WEBSOCKET__EVENT_STALENESS_SECONDS`
- `WEBSOCKET__STALENESS_PROBE_TIMEOUT_SECONDS`

**WebSocket Connection Flow**:

1. Connect to `ws://<ha_url>/api/websocket`
2. Receive `auth_required` message
3. Send `auth` with long-lived token
4. Receive `auth_ok` confirmation
5. Subscribe to `state_changed` events
6. If connection lost, retry with exponential backoff (capped at `max_reconnect_delay_seconds`)

**Troubleshooting**:

- **Slow reconnection after a long outage**: Decrease `max_reconnect_delay_seconds`
- **Missed events**: Check Home Assistant WebSocket logs for rate limiting

---

### REST API

REST API client configuration for Home Assistant API calls.

| Setting | Type | Default | Range | Description |
|---------|------|---------|-------|-------------|
| `timeout_seconds` | integer | `10` | ≥ 1 | Request timeout |
| `retry_attempts` | integer | `3` | ≥ 0 | Retry attempts for failed requests |
| `retry_base_delay_seconds` | float | `1.0` | ≥ 0.1 | Base delay for exponential backoff |

**Example**:
```yaml
rest:
  timeout_seconds: 10
  retry_attempts: 3
  retry_base_delay_seconds: 1.0
```

**Slow Network** (high latency):
```yaml
rest:
  timeout_seconds: 30  # Longer timeout
  retry_attempts: 5  # More retries
  retry_base_delay_seconds: 2.0  # Longer delays
```

**Fast Network** (low latency):
```yaml
rest:
  timeout_seconds: 5
  retry_attempts: 2
  retry_base_delay_seconds: 0.5
```

**Environment Variables**:
- `REST__TIMEOUT_SECONDS`
- `REST__RETRY_ATTEMPTS`
- `REST__RETRY_BASE_DELAY_SECONDS`

**Exponential Backoff**:

Retry delays increase exponentially:
- Attempt 1: `retry_base_delay_seconds * 2^0` = 1.0s
- Attempt 2: `retry_base_delay_seconds * 2^1` = 2.0s
- Attempt 3: `retry_base_delay_seconds * 2^2` = 4.0s

**REST API Endpoints Used**:

| Endpoint | Purpose | Frequency |
|----------|---------|-----------|
| `GET /api/states` | Fetch all entity states | Per `snapshot_interval_seconds` |
| `GET /api/states/<entity_id>` | Fetch specific entity | On-demand |
| `POST /api/services/<domain>/<service>` | Send notifications (e.g., `persistent_notification.create`) | On issue |

---

## Environment Variables

HA Boss has two supported routes for configuration from the environment:

1. **`${VAR}` placeholders** in config.yaml (e.g. `token: "${HA_TOKEN}"`), substituted when the file is loaded.
2. **`SECTION__FIELD` variables** (the **nested delimiter** pattern below, any depth, e.g. `MONITORING__AUTO_DISCOVERY__ENABLED`) and the top-level `MODE`. These fill in settings that config.yaml does not set; **a key set in config.yaml wins** over its variable. List settings take JSON, e.g. `MONITORING__EXCLUDE='["sensor.time*"]'`.

Bare field names are **not** read: `PATH`, `LEVEL`, `TIMEOUT_SECONDS` or `RETENTION_DAYS` in the environment do not change `database.path`, `logging.level`, `rest.timeout_seconds` or `database.retention_days`. Use `DATABASE__PATH`, `LOGGING__LEVEL`, and so on.

Caveats:
- Variables are also read from a `.env` file in the working directory.
- A variable named after a whole section (`DATABASE`, `LOGGING`, `MONITORING`, ...) is parsed as JSON for that section, e.g. `DATABASE='{"retention_days": 5}'`. Don't set these by accident.
- A `SECTION__FIELD` variable naming a setting that does not exist (a typo such as `MONITORING__GRACE_PERIOD`) stops HA Boss from starting with an "Extra inputs are not permitted" error, as an unknown key in config.yaml does.

### Nested Field Naming

Use double underscore (`__`) to access nested fields:

```bash
# Section__Field
HOME_ASSISTANT__URL=http://homeassistant.local:8123
HOME_ASSISTANT__TOKEN=your_token_here
MONITORING__GRACE_PERIOD_SECONDS=300
```

### Common Environment Variables

```bash
# Required (substituted into config.yaml's "${HA_URL}" / "${HA_TOKEN}")
HA_URL=http://homeassistant.local:8123
HA_TOKEN=your_long_lived_access_token_here

# Optional (only used when config.yaml does not set logging.level / mode)
LOGGING__LEVEL=INFO
MODE=production

# Development
LOGGING__LEVEL=DEBUG
MODE=dry_run

# Testing
TEST_HA_URL=http://localhost:8123
TEST_HA_TOKEN=test_token
```

### Complete Environment Variable Reference

| Environment Variable | Config Path | Type | Example |
|---------------------|-------------|------|---------|
| `HA_URL` (via `"${HA_URL}"`) or `HOME_ASSISTANT__URL` | `home_assistant.url` | string | `http://homeassistant.local:8123` |
| `HA_TOKEN` (via `"${HA_TOKEN}"`) or `HOME_ASSISTANT__TOKEN` | `home_assistant.token` | string | `eyJ0eXAiOiJKV...` |
| `MONITORING__GRACE_PERIOD_SECONDS` | `monitoring.grace_period_seconds` | integer | `300` |
| `MONITORING__STALE_THRESHOLD_SECONDS` | `monitoring.stale_threshold_seconds` | integer | `3600` |
| `MONITORING__SNAPSHOT_INTERVAL_SECONDS` | `monitoring.snapshot_interval_seconds` | integer | `300` |
| `NOTIFICATIONS__ON_ISSUE_DETECTED` | `notifications.on_issue_detected` | boolean | `true` |
| `LOGGING__LEVEL` | `logging.level` | string | `INFO` |
| `LOGGING__FORMAT` | `logging.format` | string | `json` |
| `LOGGING__FILE` | `logging.file` | Path | `/data/ha_boss.log` |
| `LOGGING__MAX_SIZE_MB` | `logging.max_size_mb` | integer | `10` |
| `LOGGING__BACKUP_COUNT` | `logging.backup_count` | integer | `5` |
| `DATABASE__PATH` | `database.path` | Path | `/data/ha_boss.db` |
| `DATABASE__RETENTION_DAYS` | `database.retention_days` | integer | `30` |
| `WEBSOCKET__MAX_RECONNECT_DELAY_SECONDS` | `websocket.max_reconnect_delay_seconds` | integer | `300` |
| `WEBSOCKET__RECONNECT_NOTIFY_AFTER_SECONDS` | `websocket.reconnect_notify_after_seconds` | integer | `1800` |
| `WEBSOCKET__EVENT_STALENESS_SECONDS` | `websocket.event_staleness_seconds` | integer | `900` |
| `WEBSOCKET__STALENESS_PROBE_TIMEOUT_SECONDS` | `websocket.staleness_probe_timeout_seconds` | integer | `15` |
| `REST__TIMEOUT_SECONDS` | `rest.timeout_seconds` | integer | `10` |
| `REST__RETRY_ATTEMPTS` | `rest.retry_attempts` | integer | `3` |
| `REST__RETRY_BASE_DELAY_SECONDS` | `rest.retry_base_delay_seconds` | float | `1.0` |
| `MODE` | `mode` | string | `production` |

### Environment Variable Substitution in YAML

Use `${VAR_NAME}` syntax in YAML to load from environment:

```yaml
home_assistant:
  url: "${HA_URL}"
  token: "${HA_TOKEN}"
```

If environment variable is not set, the placeholder is kept and validation will fail (for required fields).

---

## Operational Modes

HA Boss supports three operational modes controlled by the `mode` setting (default `production`). The `MODE` environment variable sets it only when config.yaml does not set `mode`; a `mode:` in config.yaml wins. The shipped templates leave `mode` unset so `MODE` works with them (except `config-dev.yaml`, which sets `testing`).

| Mode | Description | Notifications | Use Case |
|------|-------------|---------------|----------|
| `production` | Full operation | Sent | Normal deployment |
| `dry_run` | Test mode | Logged only | Testing configuration |
| `testing` | Like production | Sent | Running against a test HA instance |

### Production Mode

Full operation.

```yaml
mode: "production"
```

```bash
# Or the environment variable (only when config.yaml does not set mode)
MODE=production
```

**Behavior**:
- Monitors all configured entities
- Sends real notifications
- All features enabled

**Use when**: Running in production on your Home Assistant instance.

---

### Dry-Run Mode

Test mode that simulates actions without executing them.

```yaml
mode: "dry_run"
```

```bash
# Or the environment variable (only when config.yaml does not set mode)
MODE=dry_run
```

**Behavior**:
- Monitors entities (real)
- Detects issues (real)
- Logs actions that would be taken
- No notifications sent

**Use when**:
- Testing new configuration
- Validating entity filtering
- Observing detection behavior
- Safe testing on production HA

**Example dry-run log output**:
```
INFO: [DRY-RUN] Would send notification: "HA Boss Alert - Entity unavailable"
```

---

### Testing Mode

Behaves exactly like production (notifications are sent); the label just marks
the deployment as pointed at a test Home Assistant instance.

```yaml
mode: "testing"
```

**Use when**: Running HA Boss against a test/staging Home Assistant instance.

---

## Example Configurations

### Minimal Configuration

Basic setup with defaults:

```yaml
# config/config.yaml
home_assistant:
  url: "http://homeassistant.local:8123"
  token: "${HA_TOKEN}"
```

All other settings use defaults. See sections above for default values.

---

### Home Lab Setup

Typical home lab configuration:

```yaml
home_assistant:
  url: "http://homeassistant.local:8123"
  token: "${HA_TOKEN}"

monitoring:
  grace_period_seconds: 300  # 5 minutes
  stale_threshold_seconds: 3600  # 1 hour

notifications:
  on_issue_detected: true

logging:
  level: "INFO"
  format: "text"

database:
  retention_days: 30

mode: "production"
```

---

### Production Setup

Hardened production configuration:

```yaml
home_assistant:
  url: "${HA_URL}"  # From environment
  token: "${HA_TOKEN}"

monitoring:
  # Also monitor a few entities no automation references (adds to auto-discovery;
  # keep it specific — a broad glob like "light.*" adds every light)
  include:
    - "binary_sensor.water_leak_*"
    - "sensor.freezer_temperature"

  exclude:
    - "sensor.time*"
    - "sensor.date*"
    - "sensor.uptime*"
    - "sun.sun"

  grace_period_seconds: 180  # Faster response

notifications:
  on_issue_detected: true
  mobile_push_services:
    - "notify.mobile_app_your_phone"  # Mobile notifications

logging:
  level: "INFO"
  format: "json"  # Structured logging
  max_size_mb: 50
  backup_count: 10

database:
  path: "/data/ha_boss.db"
  retention_days: 90  # Longer retention

websocket:
  max_reconnect_delay_seconds: 60  # Retry sooner after a long outage

rest:
  timeout_seconds: 15
  retry_attempts: 5

mode: "production"
```

---

### Development Setup

Configuration for local development:

```yaml
home_assistant:
  url: "http://localhost:8123"  # Local HA instance
  token: "${HA_TOKEN}"

monitoring:
  grace_period_seconds: 60  # Faster for testing

notifications:
  on_issue_detected: true

logging:
  level: "DEBUG"  # Verbose logging
  format: "text"
  file: "./data/ha_boss.log"  # Local path

database:
  path: "./data/ha_boss.db"  # Local path
  retention_days: 7  # Short retention

mode: "dry_run"  # Safe testing
```

---

### Docker Compose Setup

Complete `docker-compose.yml` configuration:

```yaml
version: '3.8'

services:
  haboss:
    image: jasonthagerty/ha_boss:latest
    container_name: haboss
    restart: unless-stopped
    environment:
      # Required
      - HA_URL=${HA_URL}
      - HA_TOKEN=${HA_TOKEN}

      # Optional (used only when config.yaml leaves these unset)
      - LOGGING__LEVEL=INFO
      - MODE=production
    volumes:
      - ./config:/config:ro  # Read-only config
      - haboss_data:/data    # Persistent data
    networks:
      - haboss-network

volumes:
  haboss_data:

networks:
  haboss-network:
    driver: bridge
```

Corresponding `.env` file:

```bash
# Required
HA_URL=http://homeassistant.local:8123
HA_TOKEN=your_long_lived_access_token_here
```

---

## Configuration Validation

HA Boss validates configuration at startup using Pydantic. Invalid configuration prevents startup with clear error messages.

### Validation Commands

```bash
# Validate configuration file
haboss config validate

# Validate specific config file
haboss config validate --config /path/to/config.yaml
```

### Common Validation Errors

**Missing Required Fields**:
```
ConfigurationError: Field required: home_assistant.token
```

**Solution**: Set `HA_TOKEN` environment variable or add to config.yaml.

**Invalid Type**:
```
ConfigurationError: Input should be a valid integer, unable to parse string as an integer
```

**Solution**: Check field types match expected values (e.g., `grace_period_seconds: 300` not `"300"`).

**Out of Range**:
```
ConfigurationError: Input should be greater than or equal to 1
```

**Solution**: Adjust value to valid range (see tables above).

**Invalid URL**:
```
ConfigurationError: Invalid URL format: homeassistant.local:8123
```

**Solution**: Add protocol: `http://homeassistant.local:8123`

**Invalid Token**:
```
ConfigurationError: HA_TOKEN environment variable is not set
```

**Solution**: Set `HA_TOKEN` environment variable with valid token.

### Validation Levels

| Level | When | Description |
|-------|------|-------------|
| **Type Checking** | Always | Pydantic validates field types |
| **Range Checking** | Always | Values must be within specified ranges |
| **Format Checking** | Always | URLs, paths must be valid format |
| **Connectivity** | Startup | Verify Home Assistant is reachable |
| **Authentication** | Startup | Verify token is valid |

---

## Best Practices

### Security

1. **Never commit secrets**: Use `.env` files (add to `.gitignore`)
2. **Use environment variables**: For tokens, API keys, passwords
3. **Restrict file permissions**: `chmod 600 .env config.yaml`
4. **Rotate tokens regularly**: Generate new HA tokens periodically
5. **Use read-only volumes**: Mount config as read-only in Docker (`:ro`)

### Performance

1. **Target monitoring**: Use `exclude` to drop noisy entities
2. **Adjust intervals**: Balance responsiveness vs. resource usage
3. **Monitor resource usage**: Check CPU, RAM, disk I/O regularly

### Reliability

1. **Appropriate grace periods**: Avoid false positives from brief outages
2. **Enable notifications**: Stay informed of issues

### Maintenance

1. **Regular backups**: Backup database weekly (or daily for production)
2. **Log rotation**: Ensure logs don't fill disk (default: 10MB * 5 files)
3. **Database cleanup**: Retention policy prevents unbounded growth
4. **Update regularly**: Pull latest Docker image for bug fixes
5. **Review configuration**: Adjust thresholds based on observed behavior

### Testing

1. **Start with dry-run**: Test configuration safely with `mode: dry_run`
2. **Validate before deploy**: Run `haboss config validate`
3. **Monitor logs**: Check for errors after configuration changes
4. **Verify notifications**: Ensure alerts reach you

---

## Troubleshooting

### Configuration Not Loading

**Symptom**: HA Boss doesn't reflect config changes

**Solutions**:
```bash
# Restart service
docker-compose restart haboss

# Check config file location
docker exec ha-boss ls -la /config/

# Validate configuration
docker exec ha-boss haboss config validate

# Check environment variables
docker exec ha-boss env | grep HA_
```

### Environment Variables Not Working

**Symptom**: Settings don't override config.yaml

**Solutions**:
- Restart container after `.env` changes
- Check `.env` syntax (no spaces around `=`)
- Use correct nested delimiter (`__` not `.`)
- Verify environment loaded: `docker exec ha-boss env`

### Invalid Configuration Error

**Symptom**: Startup fails with validation error

**Solutions**:
1. Read error message carefully (shows field and issue)
2. Check field type matches expected (string, integer, boolean)
3. Verify values within valid ranges
4. Ensure required fields set (especially `HA_TOKEN`)
5. Validate YAML syntax (indentation, quotes)

### Can't Connect to Home Assistant

**Symptom**: "Connection refused" or "Timeout" errors

**Solutions**:
```bash
# Test connectivity from host
curl http://homeassistant.local:8123/api/

# Test from HA Boss container
docker exec ha-boss curl http://homeassistant.local:8123/api/

# Check HA URL in config
docker exec ha-boss grep url /app/config/config.yaml

# Verify HA is running
docker ps | grep homeassistant
```

### Authentication Failed

**Symptom**: "401 Unauthorized" errors

**Solutions**:
1. Verify token is correct (copy from HA profile)
2. Check token not expired (default: 10 years)
3. Ensure `${HA_TOKEN}` substitution working
4. Test token manually:
   ```bash
   curl -H "Authorization: Bearer YOUR_TOKEN" \
        http://homeassistant.local:8123/api/
   ```

### High CPU Usage

**Symptom**: HA Boss consuming excessive CPU

**Possible causes**:
- Monitoring too many entities (thousands)
- Health check interval too low (< 10s)
- WebSocket reconnection loop

**Solutions**:
1. Use `exclude` patterns to reduce monitored entities
2. Check logs for reconnection issues

### Database Growing Too Large

**Symptom**: `ha_boss.db` file size increasing rapidly

**Solutions**:
```bash
# Check database size
docker exec ha-boss ls -lh /data/ha_boss.db

# Check retention settings
docker exec ha-boss grep retention /app/config/config.yaml

# Reduce retention period
# Set database.retention_days to lower value (e.g., 14)

# Manual cleanup
docker exec ha-boss haboss db cleanup --days 14
```

---

## Additional Resources

- **Main Documentation**: [README.md](../../README.md)
- **CLI Commands**: [CLI-Commands.md](./CLI-Commands.md)
- **Developer Guide**: [CLAUDE.md](../../CLAUDE.md)
- **Example Configuration**: [config.yaml.example](../../config/config.yaml.example)
- **Example Environment**: [.env.example](../../.env.example)

---

**Last Updated**: 2024-12-19
**Status**: Complete
