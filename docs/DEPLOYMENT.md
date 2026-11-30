# HA Boss Deployment Guide

This guide covers production deployment patterns for HA Boss, with focus on multi-instance and multi-tenant scenarios.

## Table of Contents

- [Quick Start](#quick-start)
- [Single-Instance Deployment](#single-instance-deployment)
- [Multi-Instance Deployment (Single Tenant)](#multi-instance-deployment-single-tenant)
- [Multi-Tenant Deployment](#multi-tenant-deployment)
- [Security Considerations](#security-considerations)
- [Production Best Practices](#production-best-practices)
- [Troubleshooting](#troubleshooting)

---

## Quick Start

**Simplest deployment** (single Home Assistant instance):

```bash
git clone https://github.com/jasonthagerty/ha_boss.git
cd ha_boss
cp .env.example .env

# Edit .env with your HA URL and token
nano .env

# Create data directory and start
mkdir -p data && sudo chown -R 1000:1000 data
docker-compose up -d
```

**Verify it's running:**
```bash
docker-compose exec haboss haboss status
```

---

## Single-Instance Deployment

**Use Case**: Monitor one Home Assistant instance.

### Configuration

**Option 1: Environment Variables** (simplest)

```bash
# .env file
HA_URL=http://homeassistant.local:8123
HA_TOKEN=eyJ0eXAi...your-long-lived-token
```

**Option 2: Config File** (more control)

```yaml
# config/config.yaml
home_assistant:
  instances:
    - instance_id: "default"
      url: "http://homeassistant.local:8123"
      token: "eyJ0eXAi...your-token"
```

### Docker Compose

```yaml
# docker-compose.yml
services:
  haboss:
    image: ghcr.io/jasonthagerty/ha-boss:latest
    container_name: ha-boss
    restart: unless-stopped
    volumes:
      - ./data:/app/data
      - ./config:/app/config
      - ./.env:/app/.env
    environment:
      - HA_URL=${HA_URL}
      - HA_TOKEN=${HA_TOKEN}
```

**Start:**
```bash
docker-compose up -d
```

The image ships a process-based Docker `HEALTHCHECK`; no port needs to be published.

---

## Multi-Instance Deployment (Single Tenant)

**Use Case**: Monitor multiple Home Assistant instances for one user/household (e.g., main home + vacation home).

### Architecture

```
┌─────────────────────────────────────┐
│        HA Boss (Single Container)    │
│                                      │
│  ┌────────────┐   ┌────────────┐   │
│  │ Instance:  │   │ Instance:  │   │
│  │   "home"   │   │  "cabin"   │   │
│  └────────────┘   └────────────┘   │
│        │                 │           │
└────────┼─────────────────┼───────────┘
         │                 │
         ▼                 ▼
   ┌──────────┐      ┌──────────┐
   │   Home   │      │  Cabin   │
   │ Assistant│      │ Assistant│
   └──────────┘      └──────────┘
```

### Configuration

```yaml
# config/config.yaml
home_assistant:
  instances:
    - instance_id: "home"
      url: "http://home.local:8123"
      token: "eyJ0eXAi...home-token"
      bridge_enabled: true  # Use HA Boss Bridge if available

    - instance_id: "cabin"
      url: "http://cabin.external.example.com:8123"
      token: "eyJ0eXAi...cabin-token"
      bridge_enabled: true
```

All instances are monitored by the same container. For tenant isolation, see [Multi-Tenant Deployment](#multi-tenant-deployment).

---

## Multi-Tenant Deployment

**Use Case**: Managed service provider monitoring multiple customer homes with complete isolation.

### Architecture

```
┌──────────────────┐     ┌──────────────────┐
│ HA Boss Container  │     │ HA Boss Container  │
│   (Customer A)     │     │   (Customer B)     │
│                    │     │                    │
│  Instance: "home"  │     │  Instance: "home"  │
│  Data: ./data/a    │     │  Data: ./data/b    │
└─────────┼──────────┘     └─────────┼──────────┘
          │                          │
          ▼                          ▼
    ┌──────────┐               ┌──────────┐
    │ Customer A│               │ Customer B│
    │   HA     │               │    HA    │
    └──────────┘               └──────────┘
```

### Deployment: Separate Containers

**Why separate containers?**
- ✅ **Complete isolation** - Customer A cannot access Customer B's data
- ✅ **Independent scaling** - Allocate resources per customer
- ✅ **Independent updates** - Update Customer A without affecting Customer B
- ✅ **Simple security model** - No shared state between customers

### Example: Docker Compose (Multi-Tenant)

```yaml
# docker-compose.multi-tenant.yml
version: '3.8'

services:
  # Customer A
  haboss-customer-a:
    image: ghcr.io/jasonthagerty/ha-boss:latest
    container_name: ha-boss-customer-a
    restart: unless-stopped
    volumes:
      - ./data/customer-a:/app/data
      - ./config/customer-a:/app/config
    environment:
      - HA_URL=http://customer-a.local:8123
      - HA_TOKEN=${CUSTOMER_A_TOKEN}

  # Customer B
  haboss-customer-b:
    image: ghcr.io/jasonthagerty/ha-boss:latest
    container_name: ha-boss-customer-b
    restart: unless-stopped
    volumes:
      - ./data/customer-b:/app/data
      - ./config/customer-b:/app/config
    environment:
      - HA_URL=http://customer-b.local:8123
      - HA_TOKEN=${CUSTOMER_B_TOKEN}

  # Customer C
  haboss-customer-c:
    image: ghcr.io/jasonthagerty/ha-boss:latest
    container_name: ha-boss-customer-c
    restart: unless-stopped
    volumes:
      - ./data/customer-c:/app/data
      - ./config/customer-c:/app/config
    environment:
      - HA_URL=http://customer-c.local:8123
      - HA_TOKEN=${CUSTOMER_C_TOKEN}
```

### Environment Variables

```bash
# .env
CUSTOMER_A_TOKEN=eyJ0eXAi...customer-a-token
CUSTOMER_B_TOKEN=eyJ0eXAi...customer-b-token
CUSTOMER_C_TOKEN=eyJ0eXAi...customer-c-token
```

### Starting Services

```bash
# Start all customers
docker-compose -f docker-compose.multi-tenant.yml up -d

# Start specific customer
docker-compose -f docker-compose.multi-tenant.yml up -d haboss-customer-a

# Check status
docker ps | grep ha-boss
```

---

## Security Considerations

### Home Assistant Token Security

**Long-lived access tokens grant full HA access.** Protect them carefully:

- ✅ Store in `.env` file (never commit to git)
- ✅ Use environment variables in production
- ✅ Rotate tokens periodically
- ✅ Consider creating a dedicated HA user for HA Boss with limited permissions (future HA feature)

### Container Security

**HA Boss containers run as non-root users:**
- Main service: `haboss` (UID 1000)

**Best practices:**
- Use read-only root filesystem when possible
- Limit container capabilities
- Keep images updated (automatically rebuilt on main branch)

---

## Production Best Practices

### 1. Resource Limits

Prevent resource exhaustion:

```yaml
# docker-compose.yml
services:
  haboss:
    deploy:
      resources:
        limits:
          cpus: '1.0'
          memory: 512M
        reservations:
          cpus: '0.5'
          memory: 256M
```

### 2. Logging

**Structured logging with retention:**

```yaml
services:
  haboss:
    logging:
      driver: "json-file"
      options:
        max-size: "10m"
        max-file: "3"
```

**View logs:**
```bash
docker-compose logs -f haboss
docker-compose logs --tail=100 haboss
```
### 3. Health Checks

**Already included in official images** (process-based, no HTTP endpoint):

```dockerfile
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD ["python3", "/usr/local/bin/healthcheck.py"]
```

**Check health:**
```bash
docker inspect ha-boss | jq '.[0].State.Health'
haboss status
```

### 4. Backups

**Database and config backups:**

```bash
#!/bin/bash
# backup.sh

BACKUP_DIR="/backups/ha-boss/$(date +%Y%m%d)"
mkdir -p "$BACKUP_DIR"

# Backup database
docker-compose exec -T haboss sqlite3 /app/data/ha_boss.db ".backup /tmp/backup.db"
docker cp ha-boss:/tmp/backup.db "$BACKUP_DIR/ha_boss.db"

# Backup config
cp -r config "$BACKUP_DIR/"

# Keep last 7 days
find /backups/ha-boss -type d -mtime +7 -exec rm -rf {} +
```

**Restore:**
```bash
docker-compose down
cp backup/ha_boss.db data/ha_boss.db
docker-compose up -d
```

### 5. Monitoring

**Monitor container health:**

```bash
docker-compose ps
docker-compose logs -f haboss
```

### 6. Updates

**Stay current with latest releases:**

```bash
# Pull latest images
docker-compose pull

# Restart services
docker-compose down && docker-compose up -d

# Clean old images
docker image prune -a
```

### 7. Database Maintenance

**SQLite vacuum (reclaim space):**

```bash
docker-compose exec haboss sqlite3 /app/data/ha_boss.db "VACUUM;"
```

**Check database size:**
```bash
docker-compose exec haboss du -h /app/data/ha_boss.db
```

---

## Troubleshooting

### Container Won't Start

**Check logs:**
```bash
docker-compose logs haboss
```

**Common issues:**
- ❌ Invalid HA URL/token → Check `.env` file
- ❌ Permission denied on `/app/data` → Run `sudo chown -R 1000:1000 data`

### WebSocket Connection Fails

**Check Home Assistant connectivity:**
```bash
docker-compose exec haboss haboss status
```

**Common causes:**
- Home Assistant URL incorrect
- Home Assistant token expired/invalid
- Network firewall blocking WebSocket connections
- Home Assistant not reachable from container

### High Memory Usage

**SQLite database growth:**
```bash
# Check database size
docker-compose exec haboss du -h /app/data/

# Configure retention period
# config/config.yaml
database:
  retention_days: 30  # Reduce from default
```

### Permission Denied Errors

**Data directory permissions:**
```bash
# Fix ownership
sudo chown -R 1000:1000 data config

# Verify
ls -la data config
```

---

## Support

- **Documentation**: [GitHub Wiki](https://github.com/jasonthagerty/ha_boss/wiki)
- **Issues**: [GitHub Issues](https://github.com/jasonthagerty/ha_boss/issues)
- **Discussions**: [GitHub Discussions](https://github.com/jasonthagerty/ha_boss/discussions)

---

## Related Documentation

- [README.md](../README.md) - Project overview and quick start
- [CLAUDE.md](../CLAUDE.md) - Development guide for contributors