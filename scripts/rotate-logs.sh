#!/bin/bash
set -euo pipefail  # Exit on error, undefined variables, pipe failures

# Log rotation script for mediabox
# Manages media_update, import, smart_bulk_convert, and cleanup log files to prevent disk space issues
# 
# Retention policy:
# - Keep recent logs (0-14 days): Uncompressed for easy access
# - Keep older logs (14-90 days): Compressed to save space  
# - Purge ancient logs (90+ days): Deleted to prevent unlimited growth

LOG_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$LOG_DIR" || exit 1

echo "Starting log rotation process..."
echo "Log directory: $LOG_DIR"

# Counters
COMPRESSED=0
DELETED=0
TOTAL_SIZE_BEFORE=0
TOTAL_SIZE_AFTER=0

# Calculate total size before cleanup
if command -v du >/dev/null 2>&1; then
    TOTAL_SIZE_BEFORE=$(du -sb *_*.log *_*.log.gz 2>/dev/null | awk '{sum += $1} END {print sum+0}')
    echo "Total log size before cleanup: $(numfmt --to=iec $TOTAL_SIZE_BEFORE 2>/dev/null || echo "${TOTAL_SIZE_BEFORE} bytes")"
fi

# 1. Delete logs older than 90 days
echo "Deleting logs older than 90 days..."

# Process each log type separately for deletion
for pattern in "media_update_*.log" "import_*.log" "smart_bulk_convert_*.log" "cleanup_conversions_*.log" "cleanup_downloads_*.log" "log-rotation_*.log" "audio_repair_*.log" "media_update_*.log.gz" "import_*.log.gz" "smart_bulk_convert_*.log.gz" "cleanup_conversions_*.log.gz" "cleanup_downloads_*.log.gz" "log-rotation_*.log.gz" "audio_repair_*.log.gz"; do
    count=$(find . -name "$pattern" -type f -mtime +90 2>/dev/null | wc -l)
    if [[ $count -gt 0 ]]; then
        echo "Deleting $count old $pattern files..."
        find . -name "$pattern" -type f -mtime +90 -delete 2>/dev/null
        DELETED=$((DELETED + count))
    fi
done

# 2. Compress logs older than 14 days (but less than 90 days)
echo "Compressing logs older than 14 days..."

# Process each log type separately
for pattern in "media_update_*.log" "import_*.log" "smart_bulk_convert_*.log" "cleanup_conversions_*.log" "cleanup_downloads_*.log" "log-rotation_*.log" "audio_repair_*.log"; do
    while IFS= read -r -d '' file; do
        if [[ -f "$file" && ! -f "$file.gz" ]]; then
            echo "Compressing: $file"
            if gzip "$file" 2>/dev/null; then
                COMPRESSED=$((COMPRESSED + 1))
            fi
        fi
    done < <(find . -name "$pattern" -type f -mtime +14 -mtime -90 -print0 2>/dev/null)
done

# 3. Clean up any zero-byte logs (often created by failed runs)
echo "Removing zero-byte log files..."
find . -name "media_update_*.log" -type f -size 0 -delete 2>/dev/null
find . -name "import_*.log" -type f -size 0 -delete 2>/dev/null
find . -name "smart_bulk_convert_*.log" -type f -size 0 -delete 2>/dev/null
find . -name "cleanup_conversions_*.log" -type f -size 0 -delete 2>/dev/null
find . -name "cleanup_downloads_*.log" -type f -size 0 -delete 2>/dev/null
find . -name "log-rotation_*.log" -type f -size 0 -delete 2>/dev/null

# 4. Clean up any remaining empty log files  
echo "Cleaning up empty log files..."
find . -name "*.log" -type f -size 0 -delete 2>/dev/null

# Calculate total size after cleanup
if command -v du >/dev/null 2>&1; then
    TOTAL_SIZE_AFTER=$(du -sb *_*.log *_*.log.gz 2>/dev/null | awk '{sum += $1} END {print sum+0}')
    echo "Total log size after cleanup: $(numfmt --to=iec $TOTAL_SIZE_AFTER 2>/dev/null || echo "${TOTAL_SIZE_AFTER} bytes")"
    
    if [[ $TOTAL_SIZE_BEFORE -gt 0 ]]; then
        SPACE_SAVED=$((TOTAL_SIZE_BEFORE - TOTAL_SIZE_AFTER))
        echo "Space saved: $(numfmt --to=iec $SPACE_SAVED 2>/dev/null || echo "${SPACE_SAVED} bytes")"
    fi
fi

# Summary
echo "Log rotation completed:"
echo "  - Files compressed: $COMPRESSED"
echo "  - Files deleted: $DELETED"
echo "  - Current log files:"
ls -lh *_*.log *_*.log.gz 2>/dev/null | head -10

echo "Log rotation process finished."
