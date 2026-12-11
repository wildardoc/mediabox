# Mediabox Log Management

## Overview
Mediabox automatically manages log files to prevent disk space issues while maintaining useful history for troubleshooting.

## Log Retention Policy
Applies to every dated log in `scripts/` (any `name_YYYYMMDD….log`, whatever the name):
- **Recent logs (0-14 days)**: Keep uncompressed for easy access and troubleshooting
- **Older logs (14-90 days)**: Compress with gzip to save ~90% disk space
- **Ancient logs (90+ days)**: Delete to prevent unlimited disk growth

Logs that cron appends to (`library_scan.log`, `subtitle_scan.log`,
`cleanup-conversions_boot.log`) are moved aside and compressed once they pass
10 MB, keeping the last three (`name.log.1.gz` … `.3.gz`). Empty logs are deleted.

The same weekly run removes Docker's untagged images (old builds left by each
`docker compose build`) and its build cache. Images any container uses, running
or stopped, are never touched.

Other logs look after themselves: the containers' Docker logs are capped at
3 × 20 MB each (`docker-compose.yml`), the apps rotate their own (Sonarr,
Radarr, Plex, Tunarr, Kometa keeps 10 runs), and the transcode and subtitle
workers log to the system journal (`journalctl -u mediabox-transcode-worker`).

## Automatic Rotation
Housekeeping runs automatically via cron:
- **Schedule**: Every Sunday at 2:00 AM
- **Command**: `/Storage/docker/mediabox/scripts/rotate-logs.sh` (`--dry-run` only reports)
- **Output**: Logged to `/Storage/docker/mediabox/scripts/log-rotation_YYYYMMDD_HHMMSS.log`

Until 2026-12-11 the script stopped at its first step every week (a size check
on `*.log.gz` files, when there were none, ended it under `set -e`), so nothing
was ever rotated; the first working run deleted 579 logs, compressed 587 and
freed 20 GB of old Docker images.

## Manual Log Management

### Run log rotation manually:
```bash
cd /Storage/docker/mediabox/scripts
./rotate-logs.sh
```

### Check log rotation history:
```bash
ls /Storage/docker/mediabox/scripts/log-rotation_*.log
# View latest log rotation log
cat /Storage/docker/mediabox/scripts/log-rotation_*.log | tail -50
```

### View compressed logs:
```bash
# View compressed log file
zcat media_update_20250808225651.log.gz | less

# Search in compressed log
zgrep "ERROR" media_update_20250808225651.log.gz
```

## Log Types

### Media Update Logs
- **Pattern**: `media_update_YYYYMMDDHHMMSS.log`
- **Content**: Media processing details, conversion progress, errors
- **Size**: Can be large (10-100MB) for big conversion jobs

### Import Logs
- **Pattern**: `import_YYYYMMDD.log`  
- **Content**: Webhook events, script execution, debugging info
- **Size**: Typically small (KB to low MB)

### Log Rotation Logs
- **Pattern**: `log-rotation_YYYYMMDD_HHMMSS.log`
- **Content**: History of rotation operations, space savings
- **Retention**: Managed by log rotation system

## Troubleshooting

### Check current log sizes:
```bash
ls -lh /Storage/docker/mediabox/scripts/*.log*
```

### Monitor disk space:
```bash
du -h /Storage/docker/mediabox/scripts/
```

### Disable automatic rotation (if needed):
```bash
crontab -e
# Comment out the mediabox log rotation line
```

### Emergency cleanup (if disk full):
```bash
cd /Storage/docker/mediabox/scripts
# Compress all logs immediately
find . -name "*.log" -type f -exec gzip {} \;
# Or delete old logs (careful!)
find . -name "*.log" -mtime +7 -delete
```
