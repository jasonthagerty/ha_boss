# Architecture

This document provides a comprehensive overview of HA Boss's technical architecture, design patterns, and component interactions.

## Table of Contents

- [System Overview](#system-overview)
- [Technology Stack](#technology-stack)
- [Project Structure](#project-structure)
- [Key Design Patterns](#key-design-patterns)
- [Component Architecture](#component-architecture)
- [Data Flow](#data-flow)
- [Database Schema](#database-schema)
- [Home Assistant Integration](#home-assistant-integration)
- [Design Philosophy](#design-philosophy)

## System Overview

HA Boss is a standalone Python service that monitors a Home Assistant instance and notifies you when monitored entities go unavailable, unknown, or stale. It is read-only: it does not reload integrations or otherwise repair Home Assistant.

- Real-time monitoring of Home Assistant entities via WebSocket
- Auto-discovery scopes monitoring to entities referenced by automations, scenes, and scripts
- Detection of unavailable/unknown/stale entities with grace periods (longer for cloud integrations)
- Notifications via Home Assistant persistent notifications and optional mobile push
- Docker-first deployment

### High-Level Architecture Diagram

```
┌──────────────────────────────────────┐
│      HA Boss Service                 │
├──────────────────────────────────────┤
│  WebSocket Monitor ──▶ State Tracker │
│  Health Monitor ──▶ Escalator        │
│  Notification Manager                │
└──────────────────────────────────────┘
         │                    │
         │ REST + WebSocket   │ SQLite
         ▼                    ▼
   ┌─────────────┐      ┌──────────┐
   │ Home        │      │ Database │
   │ Assistant   │      └──────────┘
   └─────────────┘
```

## Technology Stack

### Core Technologies

- **Python 3.12**: Primary programming language (standardized)
- **asyncio**: Asynchronous I/O for concurrent operations
- **aiohttp**: Async HTTP client for REST API calls
- **websockets**: WebSocket client for real-time monitoring
- **SQLAlchemy**: ORM with async support (aiosqlite)
- **Pydantic**: Configuration validation and settings management
- **Typer**: CLI framework with rich formatting
- **Docker**: Containerized deployment with multi-stage builds

### Development Tools

- **pytest**: Testing framework with async support
- **black**: Code formatting (100 char line length)
- **ruff**: Fast linting and import sorting
- **mypy**: Static type checking (strict mode)
- **uv**: Fast Python package installer

## Project Structure

```
ha_boss/
├── ha_boss/                    # Main package code
│   ├── core/                   # Core infrastructure
│   │   ├── config.py          # Pydantic configuration models
│   │   ├── ha_client.py       # Home Assistant API wrapper
│   │   └── database.py        # SQLAlchemy models and DB management
│   ├── monitoring/             # Entity monitoring
│   │   ├── state_tracker.py   # Track entity states
│   │   ├── health_monitor.py  # Health checks
│   │   ├── config_entry_monitor.py # Integration failure / reauth alerts
│   │   ├── repairs_monitor.py      # Home Assistant Repairs issue alerts
│   │   └── websocket_client.py # WebSocket connection manager
│   ├── discovery/              # Scoping and classification
│   │   ├── entity_discovery.py       # Auto-discovery from automations/scenes/scripts
│   │   └── integration_classifier.py # Entity→integration + cloud vs local (iot_class)
│   ├── notifications/          # Notification system
│   │   ├── manager.py         # Notification routing
│   │   ├── alert_groups.py    # Groups entity alerts by device / integration
│   │   ├── escalation.py      # Notification escalation
│   │   └── templates.py       # Message templates
│   ├── service/                # Orchestration (HABossService)
│   └── cli/                   # Command-line interface
│       └── commands.py        # CLI commands (Typer)
├── tests/                     # Test suite
│   ├── core/                  # Core component tests
│   ├── monitoring/            # Monitoring tests
│   └── fixtures/              # Shared pytest fixtures
├── config/                    # Configuration directory
│   ├── config.yaml.example   # Example configuration
│   └── .env.example          # Environment variables
├── data/                      # Runtime data (created by Docker)
│   └── ha_boss.db            # SQLite database
├── docs/                      # Documentation
│   └── wiki/                  # Wiki pages
├── .claude/                   # Claude Code configuration
├── .github/                   # GitHub configuration
├── Dockerfile                 # Docker image
├── docker-compose.yml         # Docker Compose config
└── pyproject.toml            # Project metadata
```

### Module Placement Guidelines

When adding new features:

1. **Core Infrastructure**: Place in `core/` (config, database, shared clients)
2. **Feature-Specific Code**: Place in appropriate subdirectory (monitoring, notifications)
3. **Tests**: Mirror source structure in `tests/` directory
4. **Documentation**: Add to `docs/` with wiki pages for major features

## Key Design Patterns

### 1. Async-First Architecture

All I/O operations use `async`/`await` for maximum efficiency:

```python
# WebSocket connections maintained with asyncio
async def connect_websocket():
    async with websockets.connect(url) as ws:
        await ws.send(message)
        response = await ws.recv()

# Concurrent operations with asyncio.gather()
results = await asyncio.gather(
    fetch_entity_state(entity1),
    fetch_entity_state(entity2),
    fetch_entity_state(entity3)
)

# Background tasks with asyncio.create_task()
monitor_task = asyncio.create_task(health_monitor.run())
```

### 2. Graceful Degradation

- Continue operating with reduced functionality
- Reconnect to the WebSocket with exponential backoff if the connection drops

### 3. Error Handling Strategy

Specific exceptions with exponential backoff:

```python
async def call_ha_api_with_retry(
    func: Callable,
    max_attempts: int = 3,
    base_delay: float = 1.0
) -> Any:
    """Call Home Assistant API with exponential backoff retry."""
    for attempt in range(max_attempts):
        try:
            return await func()
        except HomeAssistantConnectionError as e:
            if attempt == max_attempts - 1:
                raise
            delay = base_delay * (2 ** attempt)
            await asyncio.sleep(delay)
```

**Exception Hierarchy:**
- `HomeAssistantError` (base)
  - `HomeAssistantConnectionError` (network issues)
  - `HomeAssistantAuthError` (authentication failures)
  - `HomeAssistantServiceError` (service call failures)

### 4. Database Design

SQLAlchemy async ORM with structured schema:

**Core Tables:**
- `health_events`: Historical health check results
- `automations`, `scenes`, `scripts` and their `*_entities` junctions: auto-discovery
  results (which entities your automations/scenes/scripts reference)
- `discovery_refreshes`: discovery run history

Entity states are kept in memory only (not persisted). The ORM models in
`core/database.py` are the whole schema (v13): upgrading a v12 database rebuilds it to
them and drops the tables of removed features (see
[Database Migrations](../DATABASE_MIGRATIONS.md)).

**Design Principles:**
- Use type hints for all model fields
- Implement soft deletes where appropriate
- Add indexes on frequently queried columns
- Use UTC timestamps consistently
- Versioned migrations in `core/migrations/`

```python
class HealthEvent(Base):
    __tablename__ = "health_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    entity_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON)
```

## Component Architecture

### Detailed Component Diagram

```
┌─────────────────────────────────────────┐
│            HA Boss Service               │
├─────────────────────────────────────────┤
│                                          │
│  ┌──────────────┐    ┌──────────────┐   │
│  │ WebSocket    │    │ REST Client  │   │
│  │ Monitor      │    │              │   │
│  │              │    │ - Snapshots  │   │
│  │ - Subscribe  │    │ - Config     │   │
│  │ - Reconnect  │    │ - Notify     │   │
│  │ - Heartbeat  │    │   services   │   │
│  └──────┬───────┘    └──────────────┘   │
│         │ State changes                  │
│  ┌──────▼──┐   ┌─────────┐   ┌────────┐ │
│  │ State   │──▶│ Health  │──▶│ Notif. │ │
│  │ Tracker │   │ Monitor │   │ Escal. │ │
│  │ (scoped │   │ (detect │   │        │ │
│  │  cache) │   │ issues) │   │        │ │
│  └─────────┘   └─────────┘   └───┬────┘ │
│                                  │      │
│             ┌────────────────────▼────┐ │
│             │  Notification Manager   │ │
│             │ (HA persistent + CLI +  │ │
│             │  mobile push)           │ │
│             └─────────────────────────┘ │
│                                          │
│  ┌───────────────────────────────────┐  │
│  │    SQLite Database + Config       │  │
│  └───────────────────────────────────┘  │
│                                          │
└─────────────────────────────────────────┘
              │
              │ REST + WebSocket APIs
              ▼
      ┌───────────────┐
      │ Home Assistant│
      │               │
      │ - REST API    │
      │ - WebSocket   │
      └───────────────┘
```

### Component Descriptions

#### 1. WebSocket Monitor (`monitoring/websocket_client.py`)

**Responsibilities:**
- Establish and maintain WebSocket connection to Home Assistant
- Subscribe to `state_changed` events
- Implement heartbeat/ping-pong for connection health
- Handle automatic reconnection with exponential backoff
- Filter events for monitored entities

**Key Features:**
- Auto-reconnection on disconnect
- Exponential backoff retry logic
- Connection health monitoring
- Event filtering and routing

#### 2. State Tracker (`monitoring/state_tracker.py`)

**Responsibilities:**
- Maintain in-memory cache of entity states
- Scope the cache to auto-discovered entities
- Provide fast state lookups for health checks

**Key Features:**
- In-memory only (nothing is written to the database)

#### 3. Health Monitor (`monitoring/health_monitor.py`)

**Responsibilities:**
- Continuously monitor entity health
- Detect unavailable/unknown states
- Implement grace periods before reporting an issue (longer for cloud integrations)

**Key Features:**
- Configurable health check intervals
- Grace period support (avoid false positives)

#### 4. Notification Escalator (`notifications/escalation.py`)

**Responsibilities:**
- Turn health issues that outlive their grace period into notifications
- Drop mobile push for cloud entities
- Pass through the link to the entity's integration page (resolved by
  `discovery/integration_classifier.py`)

**Key Features:**
- Single notify facade for the monitor
- Cloud-aware routing

#### 5. Notification Manager (`notifications/manager.py`)

**Responsibilities:**
- Route notifications to appropriate channels
- Format messages using templates
- Create persistent notifications in Home Assistant
- Log notifications for audit trail

**Key Features:**
- Multiple notification channels
- Template-based message formatting
- Notification throttling
- Escalation support

## Data Flow

### Startup Sequence

```
1. Load Configuration
   ├─ Read config.yaml
   ├─ Load environment variables (.env)
   └─ Validate with Pydantic models

2. Initialize Database
   ├─ Connect to SQLite (or create new)
   └─ Create tables if needed

3. Connect to Home Assistant
   ├─ Validate REST API connection
   ├─ Authenticate with long-lived token
   └─ Verify API accessibility

4. Classify Integrations
   ├─ Fetch the entity registry and integration manifests (WebSocket)
   ├─ Build entity→(integration, config entry, iot_class) map
   └─ Keep it in memory (refreshed periodically)

5. Establish WebSocket
   ├─ Connect to WebSocket API
   ├─ Authenticate
   ├─ Subscribe to state_changed events
   └─ Start heartbeat loop

6. Fetch Initial State
   ├─ Get all entity states via REST
   ├─ Populate state cache
   └─ Initialize health baselines

7. Start Monitoring
   ├─ Begin WebSocket event loop
   ├─ Start health monitoring background task
   └─ Start discovery refresh and issue notification
```

### Runtime Monitoring Loop

```
1. WebSocket receives state_changed event
   │
   ▼
2. State Tracker processes event
   ├─ Update in-memory cache
   ├─ Persist to database (async)
   └─ Calculate state diff
   │
   ▼
3. Health Monitor evaluates state
   ├─ Check if state indicates issue
   │  (unavailable, unknown, stale)
   └─ Apply grace period logic
   │
   ▼
4. Decision: Issue past grace period?
   ├─ No  → Continue monitoring
   └─ Yes → Proceed to notification
      │
      ▼
5. Notification Escalator
   ├─ Create persistent notification
   └─ Optional mobile push (skipped for cloud entities)
```

### WebSocket Disconnect Recovery

```
1. Detect Disconnection
   ├─ Connection closed event
   ├─ Timeout on heartbeat
   └─ Read/write error
   │
   ▼
2. Log Warning
   ├─ Record disconnect time
   ├─ Note last successful message
   └─ Increment disconnect counter
   │
   ▼
3. Start Reconnection Loop
   ├─ Wait: exponential backoff
   │  (1s, 2s, 4s, 8s, max 60s)
   ├─ Attempt reconnection
   └─ Repeat until successful
   │
   ▼
4. Optional: REST Polling Fallback
   ├─ Poll /api/states periodically
   ├─ Update state cache
   └─ Continue health monitoring
   │
   ▼
5. Reconnect Successfully
   ├─ Authenticate
   ├─ Subscribe to events
   └─ Resume heartbeat
   │
   ▼
6. Re-sync State
   ├─ Issue reporting suppressed for reconnect_settle_seconds
   │  (an HA restart briefly blanks every entity)
   └─ Periodic REST snapshot (GET /api/states) refreshes the cache
   │
   ▼
7. Resume Normal Operation
```

## Database Schema

### Entity State Tracking

**Table: `entities`**
```sql
CREATE TABLE entities (
    id INTEGER PRIMARY KEY,
    entity_id TEXT UNIQUE NOT NULL,
    domain TEXT NOT NULL,
    friendly_name TEXT,
    state TEXT,
    attributes JSON,
    last_changed TIMESTAMP,
    last_updated TIMESTAMP NOT NULL,
    first_seen TIMESTAMP NOT NULL,

    INDEX idx_entity_id (entity_id),
    INDEX idx_domain (domain),
    INDEX idx_last_updated (last_updated)
);
```

**Table: `health_events`**
```sql
CREATE TABLE health_events (
    id INTEGER PRIMARY KEY,
    entity_id TEXT NOT NULL,
    timestamp TIMESTAMP NOT NULL,
    health_status TEXT NOT NULL,  -- healthy, degraded, unhealthy
    state TEXT,
    details JSON,

    INDEX idx_entity_timestamp (entity_id, timestamp),
    INDEX idx_timestamp (timestamp)
);
```

## Home Assistant Integration

### API Architecture

HA Boss uses a hybrid approach for interacting with Home Assistant:

**WebSocket API** (Primary):
- Real-time state monitoring
- Instant event notifications
- Low latency, efficient
- Requires persistent connection

**REST API** (Secondary):
- Service calls (persistent notifications, mobile push)
- State snapshots (validation)
- History queries (catch-up after disconnect)

### WebSocket API Usage

**Connection Pattern:**

```python
# Connect to ws://ha-url:8123/api/websocket
# 1. Receive auth_required message
# 2. Send auth with long-lived token
# 3. Receive auth_ok
# 4. Subscribe to state_changed events
# 5. Maintain heartbeat with ping/pong every 30 seconds
```

**Key Events:**
- `state_changed`: Entity state transitions (primary monitoring event)
- `entity_registry_updated`: Entity added/removed/modified

**Important Limitations:**
- Cannot filter events server-side (receives ALL state changes)
- Must implement client-side filtering for monitored entities
- Connection can timeout (implement auto-reconnect)
- Max 512 pending messages before disconnect

### REST API Usage

**Key Endpoints:**

```
GET /api/states
  └─ Fetch all entity states (startup/validation)

GET /api/states/<entity_id>
  └─ Get specific entity state

POST /api/services/<domain>/<service>
  └─ Call Home Assistant service

GET /api/config
  └─ Get Home Assistant configuration

GET /api/config/entity_registry/list
  └─ List all registered entities
```

**Service Calls for Notifications:**

```python
# Create persistent notification
POST /api/services/persistent_notification/create
{
  "title": "HA Boss Alert",
  "message": "...",
  "notification_id": "haboss_alert_123"
}
```
### Integration Classification

HA Boss maps each entity to its integration domain and config entry (entity registry,
`config/entity_registry/list`) and each integration to its `iot_class` (integration
manifests, `manifest/list`), both over WebSocket. This drives cloud detection and the
integration link in alerts. The map is held in memory only.

**Implementation:** `ha_boss/discovery/integration_classifier.py:IntegrationClassifier`

### Error Handling

**Connection Errors:**
- Network timeout → Retry with exponential backoff
- Connection refused → Log error, retry after 30s
- 401 Unauthorized → Invalid token, alert user immediately, stop service

**Service Call Errors:**
- 404 Not Found → Service/entity doesn't exist (log warning, don't retry)

**WebSocket Errors:**
- Connection closed → Auto-reconnect, replay missed events via REST history
- Auth timeout (10s) → Increase timeout configuration or check network
- Message queue full → Reduce monitored entities or implement filtering

### API Best Practices

**Rate Limiting:**
- Home Assistant has no enforced rate limits
- Use WebSocket for monitoring (don't poll with REST)
- Batch operations when possible
- Implement local caching to reduce API calls

**Retry Logic:**

```python
# Standard retry pattern for HA Boss
max_attempts = 3
base_delay = 1.0  # seconds

for attempt in range(max_attempts):
    try:
        result = await ha_client.call_service(...)
        return result
    except HomeAssistantConnectionError:
        if attempt == max_attempts - 1:
            raise
        await asyncio.sleep(base_delay * (2 ** attempt))
```

**State Caching:**
- Maintain in-memory cache of entity states from WebSocket
- Periodically validate cache with REST API snapshot (every 5-10 minutes)
- Use cache for health checks to avoid REST API overhead

### Configuration Requirements

**Required Settings:**
- `HA_URL`: Home Assistant instance URL (e.g., `http://homeassistant.local:8123`)
- `HA_TOKEN`: Long-lived access token (created in HA user profile)

**Creating Long-Lived Token:**
1. Navigate to HA profile: `http://ha-url/profile`
2. Scroll to "Long-Lived Access Tokens"
3. Click "Create Token"
4. Copy token immediately (cannot be retrieved later)
5. Store in `.env` file as `HA_TOKEN=...`

**Security Notes:**
- Tokens grant full API access (protect like passwords)
- Tokens stored in HA database but not displayed in UI after creation
- Default expiration: 10 years
- Consider separate HA user account for HA Boss with limited permissions (future)

## Design Philosophy

### 1. Start Simple

The core focuses on monitoring and notification without unnecessary complexity:
- WebSocket monitoring over polling
- Discovery-scoped state tracking
- Basic notifications

### 2. Read-Only

HA Boss never reloads or restarts integrations; it only observes and notifies.

### 3. Fail Gracefully

When a problem is detected, notify the user rather than failing silently:
- Clear, actionable notifications
- Persistent notifications in Home Assistant UI
- Detailed error logs for debugging
- Optional external alerting (future)

---

**Related Documentation:**
- [Development Guide](Development.md) - Setup, testing, and contribution guidelines
- [Configuration Guide](https://github.com/jasonthagerty/ha_boss/wiki/Configuration) - Complete configuration reference