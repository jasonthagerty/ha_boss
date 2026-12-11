# Multi-Instance Support

HA Boss supports managing multiple Home Assistant instances from a single deployment, enabling centralized monitoring and management for complex smart home setups.

## Table of Contents

- [Overview](#overview)
- [Getting Started](#getting-started)
- [Configuration](#configuration)
- [Migration Guide](#migration-guide)
- [Architecture](#architecture)

---

## Overview

### What is Multi-Instance Support?

Multi-instance support allows a single HA Boss deployment to simultaneously monitor and manage multiple Home Assistant instances. This is useful for:

- **Multiple Properties** - Monitor vacation home, rental properties, or family members' homes
- **Test/Production Separation** - Separate development and production HA instances
- **Distributed Systems** - Manage multiple HA instances across different buildings or locations
- **Redundancy** - Monitor failover or backup HA instances

### Key Features

- ✅ **Independent Monitoring** - Each instance has separate state tracking and health monitoring
- ✅ **Backward Compatible** - Single-instance deployments work without changes
- ✅ **Secure Isolation** - No data leakage between instances

---

## Getting Started

### Prerequisites

- HA Boss v2.0.0 or later
- Multiple Home Assistant instances with API access
- Long-lived access tokens for each instance

### Quick Start

**1. Configure Multiple Instances**

Edit `config/config.yaml`:

```yaml
# Multi-instance configuration
home_assistant:
  instances:
    - instance_id: home
      url: http://home-assistant:8123
      token: eyJ0eXAiOiJKV1QiLCJhbGc...  # Home instance token

    - instance_id: vacation
      url: http://vacation-ha:8123
      token: eyJ0eXAiOiJKV1QiLCJhbGN...  # Vacation instance token

    - instance_id: testing
      url: http://test-ha:8123
      token: eyJ0eXAiOiJKV1QiLCJhbGN...  # Test instance token
```

**2. Start HA Boss**

```bash
# Starts monitoring all configured instances
haboss start
```

---

## Configuration

### Basic Multi-Instance Setup

```yaml
# config/config.yaml
home_assistant:
  instances:
    - instance_id: default
      url: http://homeassistant.local:8123
      token: ${HA_TOKEN_DEFAULT}  # Use environment variables

    - instance_id: vacation
      url: http://vacation-ha:8123
      token: ${HA_TOKEN_VACATION}
```

### Advanced Configuration

Each instance accepts `instance_id`, `url`, and `token`. Monitoring settings (grace periods, intervals, discovery) are global and apply to every instance.

```yaml
home_assistant:
  instances:
    - instance_id: home
      url: http://home-assistant:8123
      token: ${HA_TOKEN_HOME}

    - instance_id: vacation
      url: http://vacation-ha:8123
      token: ${HA_TOKEN_VACATION}
```

### Environment Variables

Store sensitive tokens in environment variables:

```bash
# .env file
HA_TOKEN_DEFAULT=eyJ0eXAiOiJKV1QiLCJhbGc...
HA_TOKEN_VACATION=eyJ0eXAiOiJKV1QiLCJhbGN...
HA_TOKEN_TESTING=eyJ0eXAiOiJKV1QiLCJhbGN...
```

### Instance Naming Conventions

**Best Practices:**
- Use lowercase, alphanumeric IDs
- No spaces or special characters
- Descriptive names: `home`, `vacation`, `testing`, `production`
- Keep names short

**Examples:**
- ✅ Good: `home`, `vacation`, `main`, `test`
- ❌ Avoid: `Home Assistant #1`, `my-house`, `test instance`

---

## Migration Guide

### Upgrading from Single-Instance to Multi-Instance

**Step 1: Backup Your Configuration**

```bash
cp config/config.yaml config/config.yaml.backup
```

**Step 2: Update Configuration Format**

**Old (Single-Instance):**
```yaml
home_assistant:
  url: http://homeassistant.local:8123
  token: ${HA_TOKEN}
```

**New (Multi-Instance):**
```yaml
home_assistant:
  instances:
    - instance_id: default  # Use "default" for main instance
      url: http://homeassistant.local:8123
      token: ${HA_TOKEN}
```

**Step 3: Restart HA Boss**

```bash
haboss start
```

**Step 4: Verify Migration**

```bash
haboss config validate
haboss status
```

### Backward Compatibility

Single-instance configurations (`home_assistant.url` / `home_assistant.token`) are deprecated but still work.

**Database Migration:**

The database schema automatically adds `instance_id` columns:
- Existing data is assigned `instance_id = "default"`
- New multi-instance data gets the correct `instance_id`
- No manual migration required

---

## Architecture

### Component Structure

Each instance has its own isolated set of components:

```
HABossService
├── instances:
│   ├── default
│   │   ├── ha_client        (REST client)
│   │   ├── websocket_client  (WebSocket connection)
│   │   ├── state_tracker     (Entity state cache)
│   │   ├── health_monitor    (Health checking)
│   │   ├── integration_classifier
│   │   ├── entity_discovery
│   │   └── notification_manager
│   │
│   └── vacation
│       ├── ha_client
│       ├── websocket_client
│       └── ... (same components)
│
└── shared:
    ├── database           (Single shared database)
    └── config             (Global configuration)
```

### Data Isolation

**Per-Instance:**
- State cache (in-memory)
- WebSocket connections
- Health check counters
- Component instances

**Shared:**
- Database (with `instance_id` column)
- Configuration

### Database Schema

Multi-instance support adds `instance_id` column to all tables:

```sql
-- Example: health_events table
CREATE TABLE health_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    instance_id VARCHAR(255) NOT NULL DEFAULT 'default',  -- NEW
    entity_id VARCHAR(255) NOT NULL,
    event_type VARCHAR(50) NOT NULL,
    timestamp DATETIME NOT NULL,
    details JSON
);
CREATE INDEX ix_health_events_instance_id ON health_events (instance_id);
```

**Index Strategy:**
- Composite indexes on `(instance_id, entity_id)`
- Fast per-instance queries
- No cross-instance contamination

---

**Back to:** [Wiki Home](Home) | [Configuration](Configuration)
