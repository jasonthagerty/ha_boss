# Auto-Discovery

HA Boss automatically discovers which entities matter by analyzing your Home Assistant automations, scenes, and scripts. This intelligent approach ensures you only monitor entities that are actually being used, eliminating manual configuration.

## Overview

**Auto-Discovery** scans your Home Assistant configuration to find:
- 🤖 **Automations** - Entities used in triggers, conditions, and actions
- 🎬 **Scenes** - Entities controlled by scenes
- 📜 **Scripts** - Entities referenced in script sequences

The system builds a **monitored entity set** by combining auto-discovered entities with your manual include/exclude patterns from `config.yaml`.

## How It Works

### 1. Discovery Process

When HA Boss starts, it:

1. **Fetches** all automations, scenes, and scripts from Home Assistant
2. **Filters** disabled automations (optional, enabled by default)
3. **Extracts** entity references from configurations using deep recursive search
4. **Stores** relationships in the database (which entities are used where)
5. **Builds** the final monitored set using the merge formula

### 2. Config Merge Formula

```
monitored_entities = (auto_discovered ∪ config.include) - config.exclude
```

**Translation**:
- Start with entities found in automations/scenes/scripts
- **Add** entities matching `monitoring.include` patterns (matched against every entity
  currently in Home Assistant, on each refresh, so a new matching entity joins at the next
  periodic or reload-triggered refresh; entities that stop matching, or are no longer
  referenced, are dropped from monitoring at that refresh too)
- **Remove** entities matching `monitoring.exclude` patterns (exclude always wins)

**Example**:
```yaml
monitoring:
  auto_discovery:
    enabled: true

  include:
    - "input_boolean.*"  # Add all input booleans

  exclude:
    - "sensor.time*"     # Remove time sensors
    - "sun.sun"          # Remove sun entity
```

**Result**: All entities from automations + all input_booleans - time sensors - sun

### 3. Relationship Mapping

The discovery system builds a complete relationship graph:

```
Entity → Automations (where is this entity used?)
Entity → Scenes (which scenes control this entity?)
Entity → Scripts (which scripts reference this entity?)
Entity → Integration (which integration provides this entity?)
```

## Configuration

### Full Configuration Example

```yaml
monitoring:
  auto_discovery:
    # Enable/disable auto-discovery
    enabled: true

    # Skip disabled automations during discovery
    skip_disabled_automations: true

    # Include entities from scenes
    include_scenes: true

    # Include entities from scripts
    include_scripts: true

    # Periodic refresh interval (seconds, 0 = disabled)
    refresh_interval_seconds: 3600  # Hourly

    # Trigger refresh on reload events
    refresh_on_automation_reload: true
    refresh_on_scene_reload: true
    refresh_on_script_reload: true

  # Manual include patterns (ADDITIVE)
  include:
    - "input_boolean.guest_mode"
    - "sensor.manual_*"

  # Exclude patterns (applied after include)
  exclude:
    - "sensor.time*"
    - "sensor.date*"
    - "sun.sun"

  # Per-entity overrides
  entity_overrides:
    "sensor.critical_temperature":
      grace_period_seconds: 60  # 1 minute for critical entities
```

### Configuration Options

#### `auto_discovery.enabled`
- **Type**: Boolean
- **Default**: `true`
- **Description**: Enable/disable auto-discovery. When disabled, every entity is monitored except `exclude` matches, and a non-empty `include` limits monitoring to matching entities (there is no discovered set to add to).

#### `auto_discovery.skip_disabled_automations`
- **Type**: Boolean
- **Default**: `true`
- **Description**: Skip automations with state "off" during discovery.

#### `auto_discovery.include_scenes`
- **Type**: Boolean
- **Default**: `true`
- **Description**: Include entities from scene configurations. When off, entities referenced only by scenes aren't monitored (references stored while it was on are ignored, not deleted).

#### `auto_discovery.include_scripts`
- **Type**: Boolean
- **Default**: `true`
- **Description**: Include entities from script sequences. When off, entities referenced only by scripts aren't monitored (references stored while it was on are ignored, not deleted).

#### `auto_discovery.refresh_interval_seconds`
- **Type**: Integer
- **Default**: `3600` (1 hour)
- **Description**: Periodic background refresh interval. Set to `0` to disable.

#### `auto_discovery.refresh_on_*_reload`
- **Type**: Boolean
- **Default**: `true`
- **Description**: Trigger discovery refresh when automations/scenes/scripts are reloaded in HA.

## Refresh Triggers

Discovery automatically refreshes in these situations:

### 1. Startup (Always)
Every time HA Boss starts, discovery runs to build the initial monitored set.

If that first run fails, HA Boss monitors **no** entities rather than all of them. It
logs a warning and retries after 30s, doubling up to 5 minutes (or
`refresh_interval_seconds`, if shorter). Retries happen even with
`refresh_interval_seconds: 0`. If discovery is still failing after 3 minutes, it raises a
persistent notification in Home Assistant ("HA Boss self-check warning": entity discovery
failed, monitoring NO entities); a host reboot where HA takes a minute or two to start
stays quiet. A notification left over from a previous run is dismissed when startup
discovery succeeds. Monitoring starts when a retry (or a periodic or reload-triggered
refresh) succeeds, and the notification is dismissed then. If discovery
is still failing 15 minutes after startup, the [heartbeat](Configuration) is withheld so
Home Assistant's dead-man's-switch automation reports HA Boss as down.

The notification and heartbeat withholding apply to this initial discovery only. If a
later (periodic or reload-triggered) refresh fails, HA Boss keeps monitoring the last
successfully discovered set and tries again at the next refresh.

A refresh is deferred (logged as a warning; it changes nothing and isn't recorded as a
failed refresh) while Home Assistant reports it is not yet `RUNNING`: during a restart its entity list is incomplete, and entities missing
from it would otherwise be dropped from monitoring.

### 2. Periodic (Hourly)
Background task refreshes discovery every hour (configurable via `refresh_interval_seconds`).

### 3. Reload Events (WebSocket)
When you reload automations/scenes/scripts in Home Assistant, HA Boss detects the event and triggers discovery.

**Example**: After editing an automation in the HA UI and clicking "Reload Automations", discovery automatically runs.

### What a refresh changes

Every successful refresh is applied to monitoring right away:
- **Newly monitored entities** are checked from their current state. One that is already
  `unavailable`/`unknown` is detected and alerts after the usual grace period; there is no
  need to wait for it to change state.
- **Entities that left the monitored set** (no longer referenced, or no longer matching
  `include`) stop being monitored. A pending grace period is dropped, so they never alert.
  If one had already alerted and `notifications.on_issue_detected` is on, that alert is
  dismissed (no recovery notification is sent): HA Boss no longer watches the entity, so
  it could not clear the alert later.
- **A failed config fetch keeps what was known.** If one automation's or script's config
  can't be fetched during a refresh (e.g. a timeout), its previously discovered entities
  stay monitored instead of being dropped; the next successful fetch updates them. This
  also applies when the fetch fails every time (e.g. an automation the config API can't
  serve): its last-known entities stay monitored until it is deleted or disabled.
- **An empty automation, scene or script list is treated as a glitch.** If Home Assistant
  reports no automations (or no scenes, or no scripts) while some were discovered before,
  their entities are kept and a warning is logged (this survives restarts: the
  relationships are stored). So deleting your *last* automation (or scene, or script)
  keeps its entities monitored until one exists again; use `monitoring.exclude` to drop
  them sooner.

## Use Cases

### 1. Minimal Configuration
Let auto-discovery handle everything:

```yaml
monitoring:
  auto_discovery:
    enabled: true
  include: []
  exclude:
    - "sensor.time*"  # Just exclude noise
```

### 2. Supplement Auto-Discovery
Add entities not found in automations:

```yaml
monitoring:
  auto_discovery:
    enabled: true
  include:
    - "input_boolean.*"  # Monitor all input booleans
    - "sensor.ups_*"     # Monitor UPS sensors
  exclude:
    - "sensor.time*"
```

### 3. Override Grace Periods
Set custom grace periods for critical entities:

```yaml
monitoring:
  auto_discovery:
    enabled: true

  entity_overrides:
    "sensor.freezer_temperature":
      grace_period_seconds: 60  # Alert faster for freezer
    "binary_sensor.water_leak":
      grace_period_seconds: 30  # Alert immediately for leaks
```

### 4. Disable Auto-Discovery
Use manual patterns only (here `include` limits monitoring to its matches):

```yaml
monitoring:
  auto_discovery:
    enabled: false

  include:
    - "sensor.*"
    - "binary_sensor.*"
  exclude:
    - "sensor.time*"
```

## Database Schema

Discovery stores data in 7 new tables:

### Core Tables
- **`automations`** - Automation registry
- **`scenes`** - Scene registry
- **`scripts`** - Script registry

### Junction Tables (Relationships)
- **`automation_entities`** - Automation ↔ Entity relationships
- **`scene_entities`** - Scene ↔ Entity relationships
- **`script_entities`** - Script ↔ Entity relationships

### Audit Table
- **`discovery_refreshes`** - Discovery run history

See [Database Migrations](../DATABASE_MIGRATIONS.md) for schema details.

## Performance

### Discovery Speed
- **100 automations**: ~2-3 seconds
- **500 automations**: ~8-12 seconds

### Resource Usage
- **Memory**: ~50MB for 500 automations
- **Database**: ~5KB per automation (with entities)

### Optimization Tips
1. **Disable periodic refresh** if you rarely change automations: `refresh_interval_seconds: 0`
2. **Skip disabled automations** to reduce processing: `skip_disabled_automations: true`
3. **Disable scenes/scripts** if you don't use them: `include_scenes: false`

## Troubleshooting

### Discovery Not Finding Entities

**Problem**: Some entities aren't being discovered.

**Solutions**:
1. Check if the automation is enabled (disabled automations are skipped by default)
2. Verify entity is referenced in automation config (triggers, conditions, or actions)
3. Enable debug logging: `logging.level: DEBUG`
4. Restart HA Boss to force a fresh discovery run

### Too Many Entities Monitored

**Problem**: Discovery found entities you don't want to monitor.

**Solution**: Use exclude patterns:
```yaml
monitoring:
  exclude:
    - "sensor.time*"
    - "sensor.date*"
    - "automation.*"  # Don't monitor automation entities themselves
```

### Entities Missing After Reload

**Problem**: After reloading automations, some entities disappeared.

**Cause**: You deleted/disabled automations that referenced those entities.

**Solution**: Either re-enable the automations or manually include the entities:
```yaml
monitoring:
  include:
    - "sensor.important_entity"
```

### Refresh Not Triggering

**Problem**: Discovery doesn't refresh when reloading automations.

**Solutions**:
1. Check the Home Assistant connection (`haboss status`) and the logs for WebSocket connect/subscribe errors — reload events arrive over the WebSocket
2. Verify refresh setting: `refresh_on_automation_reload: true`

## Best Practices

### 1. Start with Defaults
Begin with auto-discovery enabled and default settings. Only customize if needed.

### 2. Use Exclude for Noise
Rather than manually including everything, let auto-discovery find entities and exclude noisy ones:
```yaml
exclude:
  - "sensor.time*"
  - "sensor.uptime*"
  - "sun.sun"
```

### 3. Override Critical Entities
Use entity overrides for critical sensors that need faster alerts:
```yaml
entity_overrides:
  "binary_sensor.smoke_detector":
    grace_period_seconds: 30
```

## Migration from Manual Config

If you're migrating from manual entity configuration:

### Before (Manual):
```yaml
monitoring:
  include:
    - "sensor.temperature"
    - "sensor.humidity"
    - "binary_sensor.door"
    - "light.bedroom"
    # ... 100 more entities
```

### After (Auto-Discovery):
```yaml
monitoring:
  auto_discovery:
    enabled: true
  include: []  # Empty - auto-discovery handles it
  exclude:
    - "sensor.time*"  # Just exclude noise
```

**Benefits**:
- ✅ No manual maintenance
- ✅ Automatically updates when automations change
- ✅ Only monitors entities actually in use

## Related Documentation

- [Configuration Guide](Configuration.md)
- [Database Migrations](../DATABASE_MIGRATIONS.md)
- [Troubleshooting](Troubleshooting.md)
