#!/bin/bash
# Weekly housekeeping for mediabox (cron: Sundays 2 AM).
#
# Logs in scripts/:
#   - dated logs (name_YYYYMMDD....log, any name): compressed after 14 days,
#     deleted after 90 (compressed or not)
#   - logs cron appends to forever (library_scan.log, ...): over 10 MB they're
#     moved aside and compressed, keeping the last 3
#   - empty logs: deleted
# Docker: untagged images (old builds) and the build cache are removed.
# Images that any container (running or stopped) uses are never touched.
#
#   ./rotate-logs.sh           do it
#   ./rotate-logs.sh --dry-run only say what it would do

set -uo pipefail          # not -e: one failed step mustn't stop the rest
shopt -s nullglob

DRY=0
[[ "${1:-}" == "--dry-run" ]] && DRY=1
LOG_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$LOG_DIR" || exit 1
FIND=/usr/bin/find
COMPRESS_DAYS=14
DELETE_DAYS=90
MAX_APPENDED=$((10 * 1024 * 1024))
APPENDED=(library_scan.log subtitle_scan.log cleanup-conversions_boot.log)
DATED='.*_[0-9]{8}[^/]*\.log'

run() { if (( DRY )); then echo "  would: $*"; else "$@"; fi; }
size() { cat -- *.log *.log.gz *.log.*.gz 2>/dev/null | wc -c; }

echo "Housekeeping $(date "+%F %T")$( (( DRY )) && echo " (dry run)")"
before=$(size)

# 1. Dated logs past DELETE_DAYS
old=$($FIND . -maxdepth 1 -type f -regextype posix-extended \
      \( -regex "\./$DATED" -o -regex "\./$DATED\.gz" \) -mtime +$DELETE_DAYS | wc -l)
echo "Deleting $old log(s) older than $DELETE_DAYS days"
if (( old )); then
    if (( DRY )); then echo "  would delete them"; else
        $FIND . -maxdepth 1 -type f -regextype posix-extended \
            \( -regex "\./$DATED" -o -regex "\./$DATED\.gz" \) -mtime +$DELETE_DAYS -delete
    fi
fi

# 2. Dated logs past COMPRESS_DAYS
n=0
while IFS= read -r -d '' f; do
    if (( DRY )); then :; else gzip -f "$f" || echo "  couldn't compress $f"; fi
    n=$((n + 1))
done < <($FIND . -maxdepth 1 -type f -regextype posix-extended -regex "\./$DATED" -mtime +$COMPRESS_DAYS -print0)
echo "Compressing $n log(s) older than $COMPRESS_DAYS days"

# 3. Logs cron appends to: keep the last 3 once they pass 10 MB
for f in "${APPENDED[@]}"; do
    [[ -f "$f" ]] || continue
    if (( $(stat -c%s "$f") > MAX_APPENDED )); then
        echo "Rotating $f ($(numfmt --to=iec "$(stat -c%s "$f")"))"
        run rm -f "$f.3.gz"
        for i in 2 1; do [[ -f "$f.$i.gz" ]] && run mv "$f.$i.gz" "$f.$((i + 1)).gz"; done
        run mv "$f" "$f.1"          # the next cron run starts a new file
        run gzip -f "$f.1"
    fi
done

# 4. Empty logs (failed runs)
empty=$($FIND . -maxdepth 1 -type f -name '*.log' -size 0 | wc -l)
echo "Deleting $empty empty log(s)"
(( empty && ! DRY )) && $FIND . -maxdepth 1 -type f -name '*.log' -size 0 -delete

after=$(size)
echo "Logs in scripts/ before: $(numfmt --to=iec "$before"), after: $(numfmt --to=iec "$after")"

# 5. Docker: old untagged images and the build cache
if command -v docker >/dev/null 2>&1; then
    echo "Docker: $(docker images -f dangling=true -q | wc -l) untagged image(s)"
    if (( ! DRY )); then
        docker image prune -f 2>&1 | tail -1
        docker builder prune -f 2>&1 | tail -1
    fi
fi
echo "Done"
