# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed

- **The post-reconnect settling window now works with the deep self-test off.** `monitoring.reconnect_settle_seconds` (default 120) only took effect when `self_test.enabled` was true; with the self-test off (the default), nothing quieted health reporting after a Home Assistant restart or WebSocket reconnect, so entities blanked by the restart alerted as soon as their grace period ran out. Every connect, including the one at startup, now opens the window: issues seen during it are tracked but not reported, and their grace period counts from the end of the window. `reconnect_settle_seconds: 0` still turns it off.
- **Clean shutdown no longer races a running discovery refresh.** Stopping HA Boss stopped the health monitor first and the periodic discovery refresh, the WebSocket client (and a reload-triggered refresh it was running) and the action verifier after it, the last only after the Home Assistant client was closed; a refresh or event finishing during shutdown then worked on stopped components and logged errors. Shutdown now stops what produces work before what consumes it: WebSocket client (its listen loop and any handler in flight are cancelled), background tasks, periodic discovery refresh, action verifier, health monitor, then the Home Assistant client and database. A background task that fails while stopping is logged with its name instead of silently ignored. On SIGTERM/Ctrl+C, `haboss start` now exits only once this has finished; before, it exited as soon as shutdown began, cutting off the last steps (health monitor, Home Assistant client and database were never closed). Stopping while HA Boss is still starting (e.g. Ctrl+C while it waits for Home Assistant) now ends startup at its next step and cleans up once; before, startup could carry on after shutdown, start its background tasks and report itself running.
- **Reloading automations, scenes or scripts no longer pauses event processing.** The discovery refresh a reload triggers (several Home Assistant REST calls, ~10 s on a large install) ran inside the WebSocket receive loop, so no `state_changed` event was handled until it finished, and a burst of reloads queued one refresh each. It now runs in the background: events keep flowing, reloads that arrive while a refresh runs are folded into a single follow-up refresh, and a refresh in flight is cancelled on shutdown. A refresh deferred because Home Assistant is still starting is still logged as a warning without a traceback.
- **An alert no longer stays up when its entity recovers while the alert is being sent.** Sending an alert (the Home Assistant notification, then the mobile push) takes a moment; if the entity recovered during it, the recovery was taken for one inside the grace period and nothing was cleared, so the alert created a moment later stayed until dismissed by hand. The alert is now cleared right after it is sent when the entity recovered meanwhile (also when it recovered and went unavailable again, which starts a new grace period). As with any recovery, the alert is cleared once and no recovery notification is sent. Another check of the same entity while its alert is going out no longer sends the alert a second time.
- **A database error no longer stops an alert from being sent or cleared.** HA Boss records each issue and recovery in its database before notifying; if that write failed (e.g. the database was locked), the alert was not sent, or, on recovery, never cleared. The failure is still logged, and the notification now goes out (or is cleared) regardless.
- **Discovery refreshes now take effect immediately.** Periodic and reload-triggered refreshes rebuilt the monitored set, but the state cache was never reconciled with it: entities that left the set (no longer referenced by an automation/scene/script, or no longer matching `include`) stayed monitored until restart, and a newly referenced entity was only picked up on its next state change, so one that was *already* `unavailable`/`unknown` was never detected. After every successful refresh, new entities are now added from the refresh's state snapshot and health-checked (alerting after the usual grace period), and departed ones are evicted: a pending grace period is dropped so they never alert, and, with `notifications.on_issue_detected` on, an alert already raised for one is dismissed without a recovery notification (HA Boss no longer watches it, so it could never clear it later). Guards against evicting on a glitch: an automation or script whose config fetch fails during a refresh keeps its previously discovered entities (previously its relationships were dropped), a refresh is deferred while Home Assistant isn't `RUNNING` yet (its entity list is incomplete during a restart), and an empty automation, scene or script list while some were discovered before is treated as a glitch (their entities are kept, with a warning; so deleting your last automation keeps its entities monitored until another exists or you `exclude` them).
- **A failed startup discovery no longer monitors every entity.** If entity discovery failed at startup (e.g. Home Assistant still starting), HA Boss fell back to monitoring every entity in Home Assistant, which with `unknown` alerting is a flood. It now monitors nothing, logs a warning, raises a persistent Home Assistant notification once discovery has been failing for 3 minutes (so a host reboot where HA takes a minute or two to start stays quiet; dismissed once discovery succeeds, including at the next startup), and retries after 30s, doubling up to 5 minutes (or `auto_discovery.refresh_interval_seconds`, if shorter), even when periodic refresh is off. Monitoring starts as soon as a retry, or any periodic/reload-triggered refresh, succeeds. If discovery is still failing 15 minutes after startup, the heartbeat (if enabled) is withheld so Home Assistant's dead-man's-switch automation reports HA Boss as down. With `auto_discovery.enabled: false` behaviour is unchanged.
- **Shell environment variables no longer leak into config sections.** Each section (`database`, `logging`, `rest`, `monitoring`, ...) read bare environment variables named after its fields, so a config.yaml without `database.path` used `$PATH` (e.g. `/usr/local/bin:/usr/bin`) as the database path, and variables such as `LEVEL`, `TIMEOUT_SECONDS`, `RETENTION_DAYS` or `GRACE_PERIOD_SECONDS` silently changed settings. Sections now read only config.yaml. The documented routes are unchanged: `${VAR}` placeholders in config.yaml (`HA_URL`, `HA_TOKEN`, `HABOSS_MOBILE_PUSH_SERVICE`, ...) and `SECTION__FIELD` variables (`DATABASE__PATH`, `LOGGING__LEVEL`, ...) plus `MODE`, which fill in keys config.yaml leaves unset. The Configuration wiki no longer lists `LOG_LEVEL`, which was never read; use `LOGGING__LEVEL` or `logging.level`.
  - **Upgrade note:** if a setting was only ever coming from a bare variable of this kind (`LEVEL=DEBUG`, say), set it in config.yaml or as `SECTION__FIELD` instead.
- **Entities stuck in `unknown` now alert.** The health monitor already detected `unknown`, but the service only notified for `unavailable`/`stale`. `unknown` now goes through the same path: grace period (longer for cloud entities), cloud mobile-push suppression, one alert per episode, and the alert is cleared on recovery. `monitoring.unavailable_ok` suppresses `unknown` as well as `unavailable`, so a powered-off TV that reports `unknown` stays quiet. New `monitoring.unknown_ok_domains` (default `button`, `input_button`, `scene`, `event`, `notify`, `conversation`, `tts`, `stt`, `wake_word`, `ai_task`) lists domains whose state is a last-used timestamp and so stays `unknown` until first use; `unknown` is not an issue for them (`unavailable` still is). An entity flipping between `unknown` and `unavailable` is one episode: the grace clock is not restarted, so flapping still alerts, and only once.
- **`monitoring.include` now adds entities, as documented.** With auto-discovery on, the monitored set is `(auto-discovered ∪ include matches) − exclude matches`. Include patterns are matched against all current Home Assistant entities on every discovery refresh (startup, periodic, and automation/scene/script reload), so a new matching entity joins at the next refresh, and one that stops matching leaves at it. Previously include was ignored by discovery and, worse, the health monitor treated a non-empty include as an allowlist that *narrowed* the discovered set. With auto-discovery off, behaviour is unchanged: all entities are monitored except `exclude` matches, and a non-empty include limits monitoring to its matches. `exclude` always wins.
  - **Upgrade note:** with auto-discovery on, a non-empty `include` used to NARROW monitoring to its matches; it now WIDENS it. If you used `include` to restrict monitoring, remove it and express the restriction with `exclude` instead, or you will start monitoring (and being alerted about) every entity your patterns match.
  - **Upgrade note:** `unknown` now alerts. Expect alerts for entities already stuck in `unknown`; silence expected ones with `monitoring.unavailable_ok` (devices that go `unknown` when off), `monitoring.unknown_ok_domains` (whole stateless domains) or `monitoring.exclude`.

- **Monitored entities were evicted from the state cache every 5 minutes.** The periodic REST snapshot passed bare REST states to `StateTracker.update_state()`, which read the missing `new_state` as "entity deleted from HA". The cache was emptied right after startup and on every snapshot, so entities that were already unavailable, or that went quiet, were never checked. `update_state()` now also ignores (and logs) any payload without a `new_state` key instead of treating it as a deletion.

### Changed

- **Database schema squashed to v13; a one-time rebuild on first start.** The v3–v12 migration chain is replaced by the current models as the schema plus one v12 → v13 migration. On the first start after upgrading, HA Boss copies the database to `<name>_v12_backup_<YYYYMMDD_HHMMSS>.db` next to it (e.g. `/data/ha_boss_v12_backup_20261214_120000.db`), then rebuilds it in a single transaction (all or nothing; a failure leaves the database as it was and stops startup with the backup path in the log):
  - **Kept:** `health_events` (alert history), the discovery tables (`automations`, `scenes`, `scripts`, `automation_entities`, `scene_entities`, `script_entities`, `discovery_refreshes`), `runtime_config` and `schema_version`, each recreated from the current models with its values. The leftover `instance_id` column is gone; rows stored under an instance id other than `default` (orphaned since multi-instance support was removed) are dropped.
  - **Dropped:** every other table: the removed features' data (`entities`, `integrations`, `state_history`, healing/cascade/plan tables, automation execution and outcome tracking, `stored_instances`, `out_of_scope_audit_status`, ...). Each dropped table is named in the log. The file doesn't shrink by itself; to reclaim the space, stop HA Boss and VACUUM the file: on the host, `sqlite3 ./data/ha_boss.db VACUUM` if `sqlite3` is installed, or with the image's Python: `docker compose stop haboss && docker compose run --rm --no-deps --entrypoint python haboss -c "import sqlite3; sqlite3.connect('/data/ha_boss.db').execute('VACUUM')"`, then `docker compose start haboss`.
  - **Upgrade note:** only databases at schema v12 can be upgraded; databases from recent builds already are. An older database makes startup fail with an error saying so; either run the previous release (commit `f63bc3c`) once, which upgrades any older database to v12, then start this version, or delete the database file and let HA Boss create a new one. It only holds alert history, discovery data (rebuilt at startup) and runtime state, so deleting it loses the alert history only. Nothing is deleted automatically. A database from a newer HA Boss is refused before anything is changed ("too new"), as is one with tables but no schema version.
- **Stale detection is now opt-in** (`monitoring.stale_entities`, default `[]` = off). Home Assistant only updates `last_updated` when the state changes, so with the cache fixed, a light left on, an idle scene or a steady battery level would all be flagged "stale". List only entities expected to change regularly. `stale_threshold_seconds` still sets the window for those.
- **Expect a one-time batch of alerts after upgrading:** with the cache fixed, entities that were already `unavailable`/`unknown` are now detected. Silence expected ones with `monitoring.unavailable_ok` (powered-off devices) or `monitoring.exclude`.

### ⚠️ Upgrade note: data path is now `/data`

The database and log now live under `/data` inside the container (the code default all along). `docker-compose.yml` mounts `./data:/data`, the image creates `/data`, and the example configs use `/data/ha_boss.db` and `/data/ha_boss.log`.

**Upgrading from the old template** (`./data:/app/data` with `/app/data/...` paths in `config.yaml`): no action is required. The image ships `/app/data` as a symlink to `/data`, and Docker resolves a mount onto `/app/data` to `/data`, so every combination of old/new mount and old/new config paths writes to the mounted volume. Switching to `./data:/data` and `/data/...` paths is still recommended; the symlink is for compatibility.

Images built before this change don't have the symlink: on those, update the mount and the config paths together.

### Removed

- **Multi-instance support.** HA Boss monitors exactly one Home Assistant; to watch several, run one HA Boss container per Home Assistant, each with its own data directory. `home_assistant.url` + `home_assistant.token` is the configuration (no longer marked deprecated); shipped configs and `.env`-based deployments that set them need no change. The per-instance plumbing is gone from the service, discovery, monitoring and CLI, along with `config/config-multi-instance.yaml`, `.env.example.multi-instance` and the Multi-Instance wiki page. In the database, rows under instance id `default` (where `url`/`token` configs always stored them) are kept and the `instance_id` column is dropped; see the schema rebuild under Changed. Home Assistant notification ids are unchanged, so alerts raised before the upgrade still clear after it.
  - **Upgrade note:** a `home_assistant.instances` list with ONE entry still loads: its `url` and `token` are used, its other keys (`instance_id`, `bridge_enabled`) are ignored, and a deprecation warning asks you to move `url`/`token` up to `home_assistant` and delete `instances`. Two or more entries, or `instances` together with `home_assistant.url`/`token`, now fail config validation. If that one entry's `instance_id` wasn't `default`, the discovery data stored under it is dropped by the schema rebuild and rediscovered at startup; its alert history is dropped too.
  - **Upgrade note:** no CLI flags changed (there were no instance-selection options). `haboss status` and `haboss config validate` now show one `HA URL` row instead of an `HA Instances` list, and report a missing `url`/`token` instead of "No instances configured". `haboss start` with no `url`/`token` fails with a configuration error.
- **Integration discovery and entity/state persistence.** `IntegrationDiscovery` (`ha_boss/discovery/integration_manager.py`) built an entity→integration map whose only use was the `integration_id` column of the `entities` table, and its API path invented `domain_<x>` ids instead of real config entries. The state tracker also wrote every entity to `entities` and every state change to `state_history`, and nothing read either table. All of it is gone: the state tracker is in-memory only, and the integration classifier (entity registry + manifests) stays the one entity→integration map, used for cloud handling and alert links. It also no longer copies `iot_class` onto `integrations` rows. Startup skips two Home Assistant API calls (a full `/api/states` fetch and `/api/config`), and state changes no longer cost a database write or grow the database. No config keys change. The schema rebuild (see Changed) drops the `entities`, `integrations` and `state_history` tables from upgraded databases; fresh installs don't create them.
- **Dead discovery modules** `ha_boss/discovery/bridge_client.py` and `auto_discovery_service.py`: nothing imported them (the service uses `entity_discovery.py`). No behavior change.
- **Unused write/admin methods on `HomeAssistantClient`**: `set_state`, `get_history`, `get_error_log`, `fire_event`, `reload_integration`, `reload_automations`, `restart_homeassistant` and `create_automation` had no callers. HA Boss doesn't change Home Assistant configuration or the entities it monitors; `call_service` stays for its notifications and its own heartbeat/self-test helpers.
- **`health_checks_performed` service statistic**: it was never incremented (always 0). Dropped from `HABossService` and from `get_status()` (the `statistics` key is gone).
- **Out-of-scope audit** (`monitoring.out_of_scope_audit`): superseded by Home Assistant's per-integration Health view (unavailable entities, repairs, log errors). HA Boss stays focused on entities automations depend on. A leftover `monitoring.out_of_scope_audit:` block in an existing config is still accepted and ignored, with a deprecation warning. The schema rebuild (see Changed) drops its `out_of_scope_audit_status` table; fresh installs no longer create it.
- **Unused config settings**: `home_assistant.instances[].bridge_enabled` (its only readers were the dead discovery modules above), `monitoring.health_check_interval_seconds`, `notifications.ha_service`, `database.echo`, `websocket.reconnect_delay_seconds`, `websocket.heartbeat_interval_seconds` and `websocket.timeout_seconds` were accepted but never read, so setting them did nothing. Existing configs (and `.env` overrides such as `WEBSOCKET__HEARTBEAT_INTERVAL_SECONDS`) that still carry them keep loading: each removed key is ignored with one deprecation warning naming it (e.g. `websocket.heartbeat_interval_seconds`), and can be deleted from the config. Misspelled keys are still rejected. The example configs and the `haboss init` template no longer include them.

### Added

- **Issue notifications link to the affected integration.** The HA persistent notification gets an "Open integration in Home Assistant" link (`/config/integrations/integration/<domain>?config_entry=<entry_id>`), which opens the integration page with the entity's config entry highlighted; its ⋮ menu has **Health** (Home Assistant 2026.12+). Tapping the mobile push opens the same page (`url` on iOS, `clickAction` on Android). `/config` pages are admin-only, so the link needs an admin HA user. The integration classifier now runs even when `monitoring.cloud_handling.enabled` is false, since the link doesn't depend on it, and a failed startup refresh is retried by the periodic refresh instead of disabling it until restart.
- **Monitor-and-notify mode** (`notifications.on_issue_detected`, default off): alert when an entity is detected unavailable/stale even while auto-healing is disabled, and clear the alert on recovery. Lets HA Boss surface stuck/offline entities without performing any reloads.
- **Mobile push channel** (`notifications.mobile_push_services`, default `[]`): also deliver WARNING+ notifications to one or more `notify` entities via `notify.send_message` (e.g. the HA companion app). Severity-routed and de-duplicated per entity.
- **Action verification** (`monitoring.action_verification`, default off): after a state-changing service call (`turn_on`/`turn_off`, `cover` open/close, `lock`/`unlock`, `homeassistant.turn_*`), verify the target entity reaches the intended state within `delay_seconds` (default 30); if not, send a WARNING notification. Generic across automations; latest command supersedes pending checks per entity.

- **"All Instances" Aggregate Mode**: API endpoints now support aggregating data across all configured Home Assistant instances
  - New default behavior: `instance_id` defaults to `"all"` when omitted
  - All major endpoints support aggregate queries (`/status`, `/health`, `/entities`, `/healing/history`, `/patterns/*`, `/automations`)
  - Response models include `instance_id` field in aggregate mode to identify source instance
  - Dashboard defaults to "All Instances" view with globe icon (🌐)
  - Instance selector shows "All Instances" as first option with visual separator
- New helper functions in `ha_boss/api/utils/instance_helpers.py`:
  - `get_instance_ids()`: Returns list of instance IDs to query based on parameter
  - `is_aggregate_mode()`: Checks if querying all instances

### Changed

- **Default instance_id changed from `"default"` to `"all"`**: API calls without `instance_id` parameter now return aggregated data from all instances instead of just the default instance
- Dashboard instance selector now defaults to "All Instances" instead of the first configured instance
- Health endpoint component names are prefixed with `{instance_id}:` in aggregate mode
- Updated response models to include optional `instance_id` field: `EntityStateResponse`, `HealingActionResponse`, `FailureEventResponse`, `AutomationSummary`

### Fixed

- Healing-plans initialization in the service startup was silently failing (caught and logged as "plan-based routing disabled") due to stale wiring against the plan-component signatures: `PlanLoader(builtin_enabled=)` → `use_builtin=`, a missing `await` on the async `load_all_plans()`, and `PlanMatcher(plans=)` → `plan_loader=`. Plan-based routing now initializes correctly.

### BREAKING CHANGES

#### Automation Generation Feature Removed

**Removed**: Natural language automation generation via `haboss automation generate`

**Reason**: Home Assistant is developing native natural language automation generation.
To avoid duplication and align with HA Boss's core mission, we've removed this feature
and are focusing on usage-based optimization recommendations instead.

**Migration**:
- For automation generation: Wait for Home Assistant's native feature (coming soon)
- For automation optimization: Use `haboss automation analyze` with enhanced recommendations

**What's Next**: The `haboss automation analyze` command will be enhanced in upcoming releases to provide:
- Optimization recommendations based on real execution patterns from monitoring data
- Service call performance metrics and suggestions
- Entity reliability correlation and warnings
- Timing analysis and conflict detection

See `docs/AUTOMATION_REFACTORING_PLAN.md` for complete implementation details.

### Removed

- `haboss automation generate` CLI command
- `/api/automations/generate` API endpoint
- `/api/automations/create` API endpoint
- `AutomationGenerator` class and related code (387 lines)
- Generator-related API models: `AutomationGenerateRequest`, `AutomationGenerateResponse`, `AutomationCreateRequest`, `AutomationCreateResponse`

### Changed

- README.md updated to reflect new focus on usage-based optimization
- Phase 3 description now emphasizes automation analysis and optimization
