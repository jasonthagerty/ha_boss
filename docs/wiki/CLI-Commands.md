# CLI Commands Reference

Complete reference guide for the HA Boss command-line interface (CLI).

## Table of Contents

- [Overview](#overview)
- [Installation & Setup](#installation--setup)
- [Main Commands](#main-commands)
  - [init](#init)
  - [start](#start)
  - [status](#status)
- [Configuration Commands](#configuration-commands)
  - [config validate](#config-validate)
- [Database Commands](#database-commands)
  - [db cleanup](#db-cleanup)
- [Common Workflows](#common-workflows)
- [Error Handling](#error-handling)

## Overview

The HA Boss CLI provides a comprehensive set of commands for managing your Home Assistant monitoring and notification service. All commands are accessed through the `haboss` command.

**Key Features:**
- Rich terminal UI with colored output and progress indicators
- Async operations for fast performance
- Built-in error handling with helpful hints
- Support for both interactive and automated workflows
- Integration with Home Assistant API

**Command Structure:**
```bash
haboss [COMMAND] [SUBCOMMAND] [OPTIONS] [ARGUMENTS]
```

## Installation & Setup

After installing HA Boss, the `haboss` command is available in your environment:

```bash
# Verify installation
haboss --help

# View version and available commands
haboss --version
```

## Main Commands

### init

Initialize configuration and database for HA Boss.

**Description:**

Creates the necessary directory structure, configuration files, and database schema to get started with HA Boss.

**Creates:**
- `config/config.yaml` - Main configuration file from template
- `config/.env` - Environment variables template
- `data/` - Directory for database and runtime data
- `data/ha_boss.db` - SQLite database with initialized schema

**Syntax:**
```bash
haboss init [OPTIONS]
```

**Options:**
| Option | Short | Default | Description |
|--------|-------|---------|-------------|
| `--config-dir` | `-c` | `config` | Directory for configuration files |
| `--data-dir` | `-d` | `data` | Directory for database and runtime data |
| `--force` | `-f` | `false` | Overwrite existing configuration |

**Examples:**
```bash
# Standard initialization
haboss init

# Custom directories
haboss init --config-dir /etc/haboss --data-dir /var/lib/haboss

# Force overwrite existing config
haboss init --force
```

**Next Steps After Init:**
1. Edit `config/.env` and add your Home Assistant URL and token
2. Review and customize `config/config.yaml`
3. Run `haboss config validate` to check configuration
4. Run `haboss start` to begin monitoring

---

### start

Start the HA Boss monitoring service.

**Description:**

Launches the main monitoring loop that connects to Home Assistant, scopes monitoring to entities referenced in your automations/scenes/scripts, detects unavailable/unknown/stale entities, and sends notifications.

**Syntax:**
```bash
haboss start [OPTIONS]
```

**Options:**
| Option | Short | Default | Description |
|--------|-------|---------|-------------|
| `--config` | `-c` | `$CONFIG_PATH`, else auto-detect | Path to configuration file |
| `--foreground` | `-f` | `false` | Run in foreground (don't daemonize) |

**Examples:**
```bash
# Start with default configuration
haboss start --foreground

# Start with custom config
haboss start --config /etc/haboss/config.yaml --foreground

# For Docker deployments (always use foreground)
haboss start --foreground
```

**Notes:**
- Background/daemon mode is not yet implemented - use `--foreground` for now
- Press `Ctrl+C` to stop the service
- For Docker deployments, always use `--foreground` mode
- Service will auto-reconnect if WebSocket connection drops

---

### status

Show service and entity health status.

**Description:**

Displays an overview of the HA Boss service status, Home Assistant connection, and database statistics.

**Shows:**
- Configuration summary (HA URL, mode, database)
- Home Assistant connection status and version
- Database statistics (issues detected and recoveries in the last 7 days, total health events)

**Syntax:**
```bash
haboss status [OPTIONS]
```

**Options:**
| Option | Short | Default | Description |
|--------|-------|---------|-------------|
| `--config` | `-c` | `$CONFIG_PATH`, else auto-detect | Path to configuration file |
| `--verbose` | `-v` | `false` | Show detailed status information |

**Examples:**
```bash
# Check basic status
haboss status

# Detailed status with custom config
haboss status --config /etc/haboss/config.yaml --verbose
```

**Output Example:**
```
Configuration
┌────────────────────┬────────────────────────────────┐
│ HA URL             │ http://homeassistant.local:8123│
│ Mode               │ production                      │
│ Database           │ data/ha_boss.db                │
└────────────────────┴────────────────────────────────┘

Checking Home Assistant connection...
✓ Connected to Home Assistant (version 2024.12.0)
  Location: Home

Database Statistics:
┌───────────────────┬──────┐
│ Issues Detected (7d)   │    5 │
│ Recoveries (7d)        │    4 │
│ Total Health Events    │  127 │
└────────────────────────┴──────┘
```

---

## Configuration Commands

### config validate

Validate configuration file and test Home Assistant connection.

**Description:**

Checks your configuration file for syntax errors, validates all settings, resolves environment variables, and tests the connection to Home Assistant.

**Checks:**
- YAML syntax validity
- Required fields are present
- Value types are correct
- Environment variables resolve properly
- Home Assistant connection works
- Authentication is successful

**Syntax:**
```bash
haboss config validate [OPTIONS]
```

**Options:**
| Option | Short | Default | Description |
|--------|-------|---------|-------------|
| `--config` | `-c` | `$CONFIG_PATH`, else auto-detect | Path to configuration file |

**Examples:**
```bash
# Validate default configuration
haboss config validate

# Validate specific config file
haboss config validate --config /etc/haboss/config.yaml
```

**Output Example:**
```
Configuration Validation
Checking configuration file and connection

Loading configuration...
✓ Configuration file valid
  Loaded from: config/config.yaml

Configuration Summary
┌──────────────────────┬────────────────────────────────┐
│ HA URL               │ http://homeassistant.local:8123│
│ Mode                 │ production                      │
│ Monitoring Grace Period│ 300s                         │
│ Database Path        │ data/ha_boss.db                │
│ Log Level            │ INFO                           │
└──────────────────────┴────────────────────────────────┘

Testing Home Assistant connection...
✓ Connected to Home Assistant (version 2024.12.0)
  Location: Home

✓ Configuration is valid!
```

**Common Errors:**
- **Configuration error**: YAML syntax issue or missing required field
- **Authentication failed**: Invalid or missing HA_TOKEN
- **Connection failed**: Home Assistant unreachable or wrong URL

---

## Database Commands

### db cleanup

Clean up old database records to manage size and performance.

**Description:**

Removes old records from the database based on age. Helps keep database size manageable and queries fast.

**Removes:**
- Health events older than specified days

**Syntax:**
```bash
haboss db cleanup [OPTIONS]
```

**Options:**
| Option | Short | Default | Description |
|--------|-------|---------|-------------|
| `--days` | `-d` | `30` | Delete records older than this many days |
| `--config` | `-c` | `$CONFIG_PATH`, else auto-detect | Path to configuration file |
| `--dry-run` | | `false` | Show what would be deleted without deleting |

**Examples:**
```bash
# Clean up records older than 30 days
haboss db cleanup --days 30

# Preview what would be deleted (7 days)
haboss db cleanup --days 7 --dry-run

# Clean up 90 days with custom config
haboss db cleanup --days 90 --config /etc/haboss/config.yaml
```

**Interactive Confirmation:**

The command will show you what will be deleted and ask for confirmation:

```
Database Cleanup
Removing records older than 30 days

┌─────────────────┬───────┐
│ Health Events   │   142 │
└─────────────────┴───────┘

Delete 142 records? [y/N]: y

Deleting records...
✓ Deleted 142 records
```

**Safety:**
- Requires confirmation before deletion (unless scripted)
- Use `--dry-run` to preview first
- Removes health events only; other tables are not touched

---

## Common Workflows

### Initial Setup

Complete workflow for setting up HA Boss for the first time:

```bash
# 1. Initialize configuration and database
haboss init

# 2. Edit .env file with your HA credentials
nano config/.env
# Add: HA_URL=http://homeassistant.local:8123
# Add: HA_TOKEN=your_long_lived_access_token

# 3. Review and customize configuration
nano config/config.yaml

# 4. Validate configuration
haboss config validate

# 5. Start monitoring
haboss start --foreground
```

### Weekly Maintenance

Recommended weekly maintenance tasks:

```bash
# 1. Check overall status
haboss status

# 2. Clean up old data (optional, monthly)
haboss db cleanup --days 30 --dry-run
haboss db cleanup --days 30  # After reviewing
```

### CI/CD Integration

Useful for automated workflows and monitoring:

```bash
# Validation in CI pipeline
haboss config validate --config /path/to/config.yaml || exit 1
```

---

## Error Handling

The CLI includes comprehensive error handling with helpful hints:

### Configuration Errors

**Error:**
```
Error: Configuration file not found
```

**Solution:**
```
Hint: Run 'haboss init' to create a configuration file
```

### Authentication Errors

**Error:**
```
Error: 401 Unauthorized - Authentication failed
```

**Solution:**
```
Hint: Check your HA_TOKEN in .env or config.yaml
```

### Connection Errors

**Error:**
```
Error: Failed to connect to Home Assistant
```

**Solution:**
```
Hint: Check that Home Assistant is running and accessible
```

### Common Issues

**Problem**: Command not found
```bash
# Ensure HA Boss is installed
pip install -e .

# Or reinstall
pip install --force-reinstall ha-boss
```

**Problem**: Permission denied on database
```bash
# Check file permissions
ls -la data/ha_boss.db

# Fix permissions
chmod 644 data/ha_boss.db
```

**Problem**: Configuration validation fails
```bash
# Check YAML syntax
haboss config validate

# Review error message and fix indicated issue
# Common: missing required field, wrong type, invalid URL
```

---

## Exit Codes

The CLI uses standard exit codes:

| Code | Meaning |
|------|---------|
| `0` | Success |
| `1` | General error |
| `2` | Configuration error |
| `3` | Connection error |
| `4` | Authentication error |

Useful for scripting:

```bash
#!/bin/bash
haboss config validate
if [ $? -eq 0 ]; then
    echo "Configuration valid"
    haboss start --foreground
else
    echo "Configuration invalid, please fix"
    exit 1
fi
```

---

## Environment Variables

The CLI respects these environment variables:

| Variable | Description | Example |
|----------|-------------|---------|
| `CONFIG_PATH` | Config file to use when `--config` is not given (precedence: `--config` > `CONFIG_PATH` > search paths; a missing file is an error) | `/etc/haboss/config.yaml` |
| `HA_URL` | Home Assistant URL | `http://homeassistant.local:8123` |
| `HA_TOKEN` | Long-lived access token | `eyJ0eXAiOiJKV1...` |

**Usage:**
```bash
# Temporary override
HA_URL=http://192.168.1.100:8123 haboss status

# Persistent (add to .env)
export CONFIG_PATH=/etc/haboss/config.yaml
haboss start --foreground
```

---

## Tips and Best Practices

### Performance

- Use `--dry-run` before destructive operations
- Run `db cleanup` monthly to maintain performance

### Automation

- Combine commands with shell scripting for complex workflows
- Use `haboss config validate` as a CI/pre-deploy check

### Development

- Use `--foreground` during development for better visibility
- Test with `--dry-run` before production changes
- Validate config changes before restarting service
- Monitor logs while running commands for debugging

### Security

- Protect config files with appropriate permissions (`chmod 600`)
- Never commit `.env` files with real tokens
- Rotate HA tokens periodically
- Use separate tokens for different environments (dev/prod)

---

**Need Help?**

- View command help: `haboss [command] --help`
- Check logs: `tail -f logs/ha_boss.log`
- Report issues: https://github.com/jasonthagerty/ha_boss/issues
- Documentation: https://github.com/jasonthagerty/ha_boss/wiki