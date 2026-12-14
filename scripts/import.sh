#!/bin/bash
set -euo pipefail  # Exit on error, undefined variables, pipe failures

# Enhanced import.sh script for *arr applications
# Processes newly imported media files through media_update.py conversion system
# Supports Radarr (movies), Sonarr (TV shows), and Lidarr (music) webhook integration
# Based on official *arr environment variable specifications

# Configuration
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MEDIA_UPDATE_SCRIPT="$SCRIPT_DIR/media_update.py"
LOG_DIR="$SCRIPT_DIR"
MAX_LOG_SIZE=10485760  # 10MB in bytes

# Load environment variables for path translation
ENV_FILE="$SCRIPT_DIR/../.env"

# Initialize path variables
TVDIR=""
MOVIEDIR=""
MUSICDIR=""
MISCDIR=""

# Enhanced logging function with timestamp and level
log_message() {
    local level="$1"
    local message="$2"
    local silent="${3:-false}"
    local timestamp=$(date '+%Y-%m-%d %H:%M:%S')
    local log_file="$LOG_DIR/import_$(date '+%Y%m%d').log"
    
    local log_entry="[$timestamp] [$level] $message"
    
    if [[ "$silent" == "true" ]]; then
        echo "$log_entry" >> "$log_file"
    else
        echo "$log_entry" | tee -a "$log_file"
    fi
    
    # Rotate log if it exceeds max size
    if [ -f "$log_file" ] && [ $(stat -f%z "$log_file" 2>/dev/null || stat -c%s "$log_file" 2>/dev/null || echo 0) -gt $MAX_LOG_SIZE ]; then
        mv "$log_file" "${log_file}.old"
        echo "[$timestamp] [INFO] Log rotated due to size limit" > "$log_file"
    fi
}

# Try to get from environment variables first (when running in containers)
if [[ -n "${TVDIR:-}" ]]; then
    TVDIR="$TVDIR"
    log_message "DEBUG" "Using TVDIR from environment: $TVDIR" >&2
fi
if [[ -n "${MOVIEDIR:-}" ]]; then
    MOVIEDIR="$MOVIEDIR"
    log_message "DEBUG" "Using MOVIEDIR from environment: $MOVIEDIR" >&2
fi
if [[ -n "${MUSICDIR:-}" ]]; then
    MUSICDIR="$MUSICDIR"
    log_message "DEBUG" "Using MUSICDIR from environment: $MUSICDIR" >&2
fi
if [[ -n "${MISCDIR:-}" ]]; then
    MISCDIR="$MISCDIR"
    log_message "DEBUG" "Using MISCDIR from environment: $MISCDIR" >&2
fi

# If not found in environment, try to read from .env file (when running on host)
if [[ -z "$TVDIR" || -z "$MOVIEDIR" || -z "$MUSICDIR" ]]; then
    # Handle container vs host execution paths
    if [[ ! -f "$ENV_FILE" && "$SCRIPT_DIR" == "/scripts" ]]; then
        # Running inside container, look for .env in common container mount locations
        if [[ -f "/config/.env" ]]; then
            ENV_FILE="/config/.env"
            log_message "DEBUG" "Using container .env file: $ENV_FILE" >&2
        elif [[ -f "/mediabox/.env" ]]; then
            ENV_FILE="/mediabox/.env"
            log_message "DEBUG" "Using container .env file: $ENV_FILE" >&2
        else
            log_message "WARNING" "Running in container but cannot find .env file, using fallback paths" >&2
            # Use fallback paths typical for mediabox setup
            TVDIR="${TVDIR:-/Storage/media/tv}"
            MOVIEDIR="${MOVIEDIR:-/Storage/media/movies}"
            MUSICDIR="${MUSICDIR:-/Storage/media/music}"
            MISCDIR="${MISCDIR:-/Storage/media/misc}"
        fi
    fi

    if [[ -f "$ENV_FILE" ]]; then
        # Source only the path variables we need for container-to-host path translation
        # Use safer parsing to avoid issues with special characters in passwords
        [[ -z "$TVDIR" ]] && TVDIR=$(grep "^TVDIR=" "$ENV_FILE" | cut -d= -f2- | sed 's/^"\(.*\)"$/\1/' || echo "")
        [[ -z "$MOVIEDIR" ]] && MOVIEDIR=$(grep "^MOVIEDIR=" "$ENV_FILE" | cut -d= -f2- | sed 's/^"\(.*\)"$/\1/' || echo "")
        [[ -z "$MUSICDIR" ]] && MUSICDIR=$(grep "^MUSICDIR=" "$ENV_FILE" | cut -d= -f2- | sed 's/^"\(.*\)"$/\1/' || echo "")
        [[ -z "$MISCDIR" ]] && MISCDIR=$(grep "^MISCDIR=" "$ENV_FILE" | cut -d= -f2- | sed 's/^"\(.*\)"$/\1/' || echo "")
        
        log_message "DEBUG" "Environment loaded from: $ENV_FILE" >&2
    fi
fi

log_message "DEBUG" "Final paths - TVDIR='$TVDIR', MOVIEDIR='$MOVIEDIR', MUSICDIR='$MUSICDIR'" >&2

# Validate that we have the essential paths
if [[ -z "$TVDIR" || -z "$MOVIEDIR" || -z "$MUSICDIR" ]]; then
    log_message "ERROR" "Missing essential path variables. Check .env file or container environment." >&2
    log_message "ERROR" "TVDIR='$TVDIR', MOVIEDIR='$MOVIEDIR', MUSICDIR='$MUSICDIR'" >&2
fi

# Translate container paths to host paths for media processing
translate_container_path() {
    local container_path="$1"
    local host_path="$container_path"
    
    log_message "DEBUG" "Container path received: $container_path" >&2
    
    # Handle both file paths and directory paths
    # If it's a file path, extract the directory for translation
    local path_to_translate="$container_path"
    local is_file=false
    if [[ -f "$container_path" ]] || [[ "$container_path" == *.* ]]; then
        path_to_translate=$(dirname "$container_path")
        is_file=true
        log_message "DEBUG" "Detected file path, translating directory: $path_to_translate" >&2
    fi
    
    # Translate container paths to host paths using .env variables
    case "$path_to_translate" in
        /tv/*)
            if [[ -n "$TVDIR" ]]; then
                local translated_dir="${TVDIR}${path_to_translate#/tv}"
                if [[ "$is_file" == "true" ]]; then
                    local filename=$(basename "$container_path")
                    host_path="${translated_dir}/${filename}"
                else
                    host_path="$translated_dir"
                fi
                log_message "INFO" "Path translation: $container_path → $host_path" >&2
            else
                log_message "WARNING" "TVDIR not found in .env, cannot translate /tv/ path" >&2
            fi
            ;;
        /movies/*)
            if [[ -n "$MOVIEDIR" ]]; then
                local translated_dir="${MOVIEDIR}${path_to_translate#/movies}"
                if [[ "$is_file" == "true" ]]; then
                    local filename=$(basename "$container_path")
                    host_path="${translated_dir}/${filename}"
                else
                    host_path="$translated_dir"
                fi
                log_message "INFO" "Path translation: $container_path → $host_path" >&2
            else
                log_message "WARNING" "MOVIEDIR not found in .env, cannot translate /movies/ path" >&2
            fi
            ;;
        /music/*)
            if [[ -n "$MUSICDIR" ]]; then
                local translated_dir="${MUSICDIR}${path_to_translate#/music}"
                if [[ "$is_file" == "true" ]]; then
                    local filename=$(basename "$container_path")
                    host_path="${translated_dir}/${filename}"
                else
                    host_path="$translated_dir"
                fi
                log_message "INFO" "Path translation: $container_path → $host_path" >&2
            else
                log_message "WARNING" "MUSICDIR not found in .env, cannot translate /music/ path" >&2
            fi
            ;;
        /data/movies*)
            if [[ -n "$MOVIEDIR" ]]; then
                local translated_dir="${MOVIEDIR}${path_to_translate#/data/movies}"
                if [[ "$is_file" == "true" ]]; then
                    local filename=$(basename "$container_path")
                    host_path="${translated_dir}/${filename}"
                else
                    host_path="$translated_dir"
                fi
                log_message "INFO" "Path translation: $container_path → $host_path" >&2
            fi
            ;;
        /data/tv*)
            if [[ -n "$TVDIR" ]]; then
                local translated_dir="${TVDIR}${path_to_translate#/data/tv}"
                if [[ "$is_file" == "true" ]]; then
                    local filename=$(basename "$container_path")
                    host_path="${translated_dir}/${filename}"
                else
                    host_path="$translated_dir"
                fi
                log_message "INFO" "Path translation: $container_path → $host_path" >&2
            fi
            ;;
        /data/music*)
            if [[ -n "$MUSICDIR" ]]; then
                local translated_dir="${MUSICDIR}${path_to_translate#/data/music}"
                if [[ "$is_file" == "true" ]]; then
                    local filename=$(basename "$container_path")
                    host_path="${translated_dir}/${filename}"
                else
                    host_path="$translated_dir"
                fi
                log_message "INFO" "Path translation: $container_path → $host_path" >&2
            fi
            ;;
        *)
            log_message "DEBUG" "No translation needed for path: $container_path" >&2
            ;;
    esac
    
    # Validate the translated path exists
    if [[ ! -d "$host_path" ]] && [[ ! -f "$host_path" ]]; then
        log_message "WARNING" "Translated path does not exist: $host_path" >&2
        log_message "DEBUG" "Available environment variables: TVDIR=$TVDIR, MOVIEDIR=$MOVIEDIR, MUSICDIR=$MUSICDIR" >&2
        
        # If file doesn't exist, check if the directory exists (for newly created files)
        if [[ "$is_file" == "true" ]]; then
            local dir_part=$(dirname "$host_path")
            if [[ -d "$dir_part" ]]; then
                log_message "DEBUG" "Directory exists for file: $dir_part" >&2
            else
                log_message "WARNING" "Directory does not exist for file: $dir_part" >&2
            fi
        fi
    else
        log_message "DEBUG" "Path validation passed: $host_path exists" >&2
    fi
    
    echo "$host_path"
}

# Validate required components
validate_environment() {
    local skip_validation="${1:-false}"
    
    if [[ "$skip_validation" == "true" ]]; then
        log_message "INFO" "Environment validation skipped for test event"
        return 0
    fi
    
    if [[ ! -f "$MEDIA_UPDATE_SCRIPT" ]]; then
        log_message "ERROR" "media_update.py not found at: $MEDIA_UPDATE_SCRIPT"
        exit 1
    fi
    
    if ! command -v python3 >/dev/null 2>&1; then
        log_message "ERROR" "python3 not found in PATH"
        exit 1
    fi
    
    log_message "INFO" "Environment validation passed"
}

# Detect media type and extract relevant path information from *arr environment variables
detect_media_info() {
    local media_path=""
    local media_type=""
    local title=""
    local event_type=""
    local result_output=""
    
    # Check for Sonarr environment variables (TV Shows)
    # Handle both uppercase and lowercase formats
    if [[ -n "${Sonarr_EventType:-}" ]] || [[ -n "${sonarr_eventtype:-}" ]]; then
        event_type="${Sonarr_EventType:-${sonarr_eventtype:-}}"
        media_type="tv"
        title="${Sonarr_Series_Title:-${sonarr_series_title:-Unknown Series}}"
        
        # Handle different Sonarr event types
        case "$event_type" in
            "Download")
                # For TV shows, process the specific episode file if available, otherwise the series directory
                local episode_file="${Sonarr_EpisodeFile_Path:-${sonarr_episodefile_path:-}}"
                if [[ -n "$episode_file" ]]; then
                    media_path="$episode_file"
                    log_message "INFO" "Processing specific episode file: $episode_file" >&2
                else
                    media_path="${Sonarr_Series_Path:-${sonarr_series_path:-}}"
                    log_message "INFO" "Processing series directory: $media_path" >&2
                fi
                
                log_message "INFO" "Sonarr Download event for series: $title" >&2
                if [[ -n "${Sonarr_EpisodeFile_Path:-${sonarr_episodefile_path:-}}" ]]; then
                    log_message "DEBUG" "Episode file: ${Sonarr_EpisodeFile_Path:-${sonarr_episodefile_path:-}}" >&2
                fi
                result_output="$media_type|$media_path|$title|$event_type"
                ;;
            "Test")
                log_message "INFO" "Sonarr test event received" >&2
                result_output="test|test_path|Sonarr Test|Test"
                ;;
            *)
                log_message "INFO" "Sonarr event '$event_type' - no processing required" >&2
                result_output="skip|skip|Sonarr Skip|$event_type"
                ;;
        esac
        
    # Check for Radarr environment variables (Movies)
    # Handle both uppercase and lowercase formats
    elif [[ -n "${Radarr_EventType:-}" ]] || [[ -n "${radarr_eventtype:-}" ]]; then
        event_type="${Radarr_EventType:-${radarr_eventtype:-}}"
        media_type="movie"
        title="${Radarr_Movie_Title:-${radarr_movie_title:-Unknown Movie}} (${Radarr_Movie_Year:-${radarr_movie_year:-Unknown}})"
        
        # Handle different Radarr event types
        case "$event_type" in
            "Download")
                # Use the actual movie file if available, otherwise fallback to directory
                local movie_file="${Radarr_MovieFile_Path:-${radarr_moviefile_path:-}}"
                if [[ -n "$movie_file" ]]; then
                    media_path="$movie_file"
                    log_message "INFO" "Processing specific movie file: $movie_file" >&2
                else
                    media_path="${Radarr_Movie_Path:-${radarr_movie_path:-}}"
                    log_message "INFO" "Processing movie directory: $media_path" >&2
                fi
                log_message "INFO" "Radarr Download event for movie: $title" >&2
                if [[ -n "$movie_file" ]]; then
                    log_message "DEBUG" "Movie file: $movie_file" >&2
                fi
                result_output="$media_type|$media_path|$title|$event_type"
                ;;
            "Test")
                log_message "INFO" "Radarr test event received" >&2
                result_output="test|test_path|Radarr Test|Test"
                ;;
            *)
                log_message "INFO" "Radarr event '$event_type' - no processing required" >&2
                result_output="skip|skip|Radarr Skip|$event_type"
                ;;
        esac
        
    # Check for Lidarr environment variables (Music)
    # Handle both uppercase and lowercase formats
    elif [[ -n "${Lidarr_EventType:-}" ]] || [[ -n "${lidarr_eventtype:-}" ]]; then
        event_type="${Lidarr_EventType:-${lidarr_eventtype:-}}"
        media_type="audio"
        title="${Lidarr_Artist_Name:-${lidarr_artist_name:-Unknown Artist}} - ${Lidarr_Album_Title:-${lidarr_album_title:-Unknown Album}}"
        
        # Handle different Lidarr event types
        case "$event_type" in
            "Download"|"AlbumDownload")
                media_path="${Lidarr_Artist_Path:-${lidarr_artist_path:-}}"
                log_message "INFO" "Lidarr $event_type event for album: $title" >&2
                if [[ -n "${Lidarr_TrackFile_Path:-${lidarr_trackfile_path:-}}" ]]; then
                    log_message "DEBUG" "Track file: ${Lidarr_TrackFile_Path:-${lidarr_trackfile_path:-}}" >&2
                fi
                result_output="$media_type|$media_path|$title|$event_type"
                ;;
            "Test")
                log_message "INFO" "Lidarr test event received" >&2
                result_output="test|test_path|Lidarr Test|Test"
                ;;
            *)
                log_message "INFO" "Lidarr event '$event_type' - no processing required" >&2
                result_output="skip|skip|Lidarr Skip|$event_type"
                ;;
        esac
        
    # Fallback to command-line arguments (legacy mode)
    elif [[ -n "$1" ]]; then
        media_path="$1"
        media_type="${2:-both}"
        title="Legacy: $(basename "$media_path")"
        event_type="Manual"
        log_message "INFO" "Legacy mode: processing $media_path as $media_type" >&2
        result_output="$media_type|$media_path|$title|$event_type"
        
    else
        log_message "ERROR" "No recognized *arr environment variables or arguments found" >&2
        log_message "DEBUG" "Available environment variables:" >&2
        env | grep -iE "(sonarr_|radarr_|lidarr_)" | sort | while read -r line; do
            log_message "DEBUG" "  $line" >&2
        done
        
        # Log all environment variables if no *arr variables found (for debugging)
        if ! env | grep -iqE "(sonarr_|radarr_|lidarr_)"; then
            log_message "DEBUG" "No *arr environment variables found. All environment variables:" >&2
            env | sort | while read -r line; do
                log_message "DEBUG" "  $line" >&2
            done
        fi
        result_output="error|error|Error|Error"
    fi
    
    # Note: Path validation is now done in execute_conversion() after path translation
    # This allows container paths like /tv/... to be translated to host paths before validation
    
    echo "$result_output"
}

# Read one KEY from the environment or .env (default if unset)
env_value() {
    local key="$1" default="${2:-}" value="${!1:-}"
    if [[ -z "$value" && -f "$ENV_FILE" ]]; then
        value=$(grep "^${key}=" "$ENV_FILE" | tail -1 | cut -d= -f2- | sed 's/^"\(.*\)"$/\1/' || true)
    fi
    echo "${value:-$default}"
}

# Which *arr called us (recorded in the job)
arr_source() {
    if [[ -n "${Sonarr_EventType:-${sonarr_eventtype:-}}" ]]; then echo sonarr
    elif [[ -n "${Radarr_EventType:-${radarr_eventtype:-}}" ]]; then echo radarr
    elif [[ -n "${Lidarr_EventType:-${lidarr_eventtype:-}}" ]]; then echo lidarr
    else echo manual; fi
}

# Add a job to the shared transcode queue. Args: path, then media_update args
# (only --type and --force-stereo/--downgrade-resolution are used).
enqueue_job() {
    local path="$1"; shift
    local q_args=(enqueue --path "$path" --source "$(arr_source)")
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --type) q_args+=(--type "$2"); shift 2 ;;
            --force-stereo|--downgrade-resolution) q_args+=("$1"); shift ;;
            *) shift ;;
        esac
    done
    if [[ "$SCRIPT_DIR" == "/scripts" ]]; then
        # In an *arr container: /tv/... is relative to /, and the queue is
        # mounted at /transcode-queue (see docker-compose.yml)
        q_args+=(--container-root / --queue "$(env_value TRANSCODE_QUEUE_CONTAINER_DIR /transcode-queue)")
    fi
    log_message "INFO" "Queueing for the transcode workers: $path"
    local out
    if out=$(python3 "$SCRIPT_DIR/transcode_queue.py" "${q_args[@]}" 2>&1); then
        log_message "INFO" "Transcode queue: $out"
        return 0
    fi
    log_message "ERROR" "Transcode queue failed: $out"
    return 1
}

# Execute media conversion
execute_conversion() {
    local media_type="$1"
    local media_path="$2"
    local title="$3"
    local event_type="$4"
    
    log_message "INFO" "Starting media conversion for $media_type: $title"
    log_message "INFO" "Processing path (original): $media_path"
    log_message "DEBUG" "Event type: $event_type"
    
    # Check for empty path first
    if [[ -z "$media_path" ]]; then
        log_message "ERROR" "Media path is empty for $media_type event: $event_type"
        return 1
    fi
    
    # For container execution, use the path as-is (no translation needed)
    # The *arr applications provide container paths that match the mounted volumes
    local processing_path="$media_path"
    
    log_message "INFO" "Using container path: $processing_path"
    
    # Validate the path exists in the container filesystem
    if [[ ! -d "$processing_path" ]] && [[ ! -f "$processing_path" ]]; then
        log_message "ERROR" "Path validation failed: $processing_path does not exist"
        log_message "ERROR" "Container may not have correct volume mounts configured"
        return 1
    fi
    
    # Build media_update.py command based on media type
    local cmd_args=()
    
    case "$media_type" in
        "tv")
            # TV shows - focus on video conversion with subtitle preservation
            if [[ -d "$processing_path" ]]; then
                cmd_args+=(--dir "$processing_path")
            else
                cmd_args+=(--file "$processing_path")
            fi
            cmd_args+=(--type video)
            ;;
        "movie")
            # Movies - comprehensive processing with audio and video
            if [[ -d "$processing_path" ]]; then
                cmd_args+=(--dir "$processing_path")
            else
                cmd_args+=(--file "$processing_path")
            fi
            cmd_args+=(--type both)
            ;;
        "audio")
            # Music - audio-only conversion
            if [[ -d "$processing_path" ]]; then
                cmd_args+=(--dir "$processing_path")
            else
                cmd_args+=(--file "$processing_path")
            fi
            cmd_args+=(--type audio)
            ;;
        "both")
            # Legacy mode - comprehensive processing
            if [[ -d "$processing_path" ]]; then
                cmd_args+=(--dir "$processing_path")
            else
                cmd_args+=(--file "$processing_path")
            fi
            cmd_args+=(--type both)
            ;;
        *)
            log_message "ERROR" "Unknown media type: $media_type"
            return 1
            ;;
    esac

    # Always force stereo creation when called from import.sh (webhook processing)
    cmd_args+=(--force-stereo)

    # Shared transcode queue (TRANSCODE_QUEUE=true in .env): hand the job to the
    # media/mercury workers and return at once instead of converting here.
    # Falls back to converting in place if the job can't be written.
    if [[ "$(env_value TRANSCODE_QUEUE false)" == "true" ]]; then
        if enqueue_job "$processing_path" "${cmd_args[@]}"; then
            return 0
        fi
        log_message "WARNING" "Could not add to the transcode queue - converting here instead"
    fi

    # Log conversion parameters
    log_message "INFO" "Conversion parameters:"
    log_message "INFO" "  Media type: $media_type"
    log_message "INFO" "  Container path: $processing_path"
    log_message "INFO" "  Arguments: ${cmd_args[*]}"
    
    # Execute conversion using Python. Inside the *arr containers, packages are
    # installed system-wide (via custom-cont-init.d/install-python-packages), so
    # use the container's own python3 rather than the host-built /scripts/.venv -
    # that venv is created with the host's Python version and silently ignores
    # its installed packages when run under a container with a different Python
    # version (pyvenv.cfg pins site-packages to a version-specific path).
    local venv_python="python3"
    if [[ "$SCRIPT_DIR" != "/scripts" && -x "$SCRIPT_DIR/.venv/bin/python" ]]; then
        venv_python="$SCRIPT_DIR/.venv/bin/python"
    fi
    log_message "INFO" "Executing: $venv_python $MEDIA_UPDATE_SCRIPT ${cmd_args[*]}"
    
    # Change to script directory to ensure relative paths work
    cd "$SCRIPT_DIR" || {
        log_message "ERROR" "Failed to change to script directory: $SCRIPT_DIR"
        return 1
    }
    
    if nice -n 19 ionice -c 2 -n 7 "$venv_python" "$MEDIA_UPDATE_SCRIPT" "${cmd_args[@]}"; then
        local exit_code=$?
        log_message "INFO" "Media conversion completed successfully for: $title"
        
        # Log additional success details based on media type
        case "$media_type" in
            "tv"|"movie")
                log_message "INFO" "Video conversion and subtitle preservation completed"
                ;;
            "audio")
                log_message "INFO" "Audio conversion to MP3 320kbps completed"
                ;;
            "both")
                log_message "INFO" "Comprehensive audio/video conversion completed"
                ;;
        esac
        
        return 0
    else
        local exit_code=$?
        log_message "ERROR" "Media conversion failed for: $title (exit code: $exit_code)"
        
        # Log failure context
        log_message "ERROR" "Failed command: $venv_python $MEDIA_UPDATE_SCRIPT ${cmd_args[*]}"
        log_message "ERROR" "Working directory: $(pwd)"
        log_message "ERROR" "Python version: $($venv_python --version 2>&1 || echo 'Virtual env Python not found')"
        
        return $exit_code
    fi
}

# Main execution
main() {
    log_message "INFO" "Starting *arr post-processing script"
    log_message "DEBUG" "Script directory: $SCRIPT_DIR"
    
    # Log detected event information
    local detected_event="${Sonarr_EventType:-${sonarr_eventtype:-${Radarr_EventType:-${radarr_eventtype:-${Lidarr_EventType:-${lidarr_eventtype:-Unknown}}}}}}"
    local detected_app="Unknown"
    
    if [[ -n "${Sonarr_EventType:-${sonarr_eventtype:-}}" ]]; then
        detected_app="Sonarr"
    elif [[ -n "${Radarr_EventType:-${radarr_eventtype:-}}" ]]; then
        detected_app="Radarr"
    elif [[ -n "${Lidarr_EventType:-${lidarr_eventtype:-}}" ]]; then
        detected_app="Lidarr"
    elif [[ -n "$1" ]]; then
        detected_app="Legacy"
        detected_event="Manual"
    fi
    
    log_message "INFO" "Detected application: $detected_app"
    log_message "INFO" "Event type: $detected_event"

    # Deletes and renames: drop the media cache entries of the files that went
    # away (the converter's cache lives next to the files, one per folder)
    local gone_path=""
    case "$detected_app:$detected_event" in
        Sonarr:EpisodeFileDelete) gone_path="${Sonarr_EpisodeFile_Path:-${sonarr_episodefile_path:-}}" ;;
        Sonarr:SeriesDelete|Sonarr:Rename) gone_path="${Sonarr_Series_Path:-${sonarr_series_path:-}}" ;;
        Radarr:MovieFileDelete) gone_path="${Radarr_MovieFile_Path:-${radarr_moviefile_path:-}}" ;;
        Radarr:MovieDelete|Radarr:Rename) gone_path="${Radarr_Movie_Path:-${radarr_movie_path:-}}" ;;
    esac
    if [[ -n "$gone_path" ]]; then
        local forget_out
        if forget_out=$(python3 "$SCRIPT_DIR/cache_forget.py" "$gone_path" 2>&1); then
            log_message "INFO" "Media cache: $forget_out"
        else
            log_message "WARNING" "Media cache cleanup failed for $gone_path: $forget_out"
        fi
        # A whole title deleted: its Cleanup rule and Seasons settings go too
        if [[ "$detected_event" == "SeriesDelete" || "$detected_event" == "MovieDelete" ]]; then
            local rules_out
            if rules_out=$(python3 "$SCRIPT_DIR/title_deleted.py" 2>&1); then
                log_message "INFO" "Plex Channel Creator: $rules_out"
            else
                log_message "WARNING" "Plex Channel Creator not told: $rules_out"
            fi
        fi
        exit 0
    fi

    # Check for test event early to skip validation
    local is_test_event=false
    if [[ "$detected_event" == "Test" ]]; then
        is_test_event=true
    fi
    
    # Validate environment (skip for test events)
    validate_environment "$is_test_event"
    
    # Detect media information
    local media_info
    media_info=$(detect_media_info "$@")
    IFS='|' read -r media_type media_path title event_type <<< "$media_info"
    
    log_message "DEBUG" "Parsed media info: type=$media_type, path=$media_path, title=$title, event=$event_type"
    
    # Handle special cases
    if [[ "$media_type" == "test" ]]; then
        log_message "INFO" "Test event completed successfully"
        log_message "INFO" "Summary: $title completed"
        exit 0
    elif [[ "$media_type" == "skip" ]]; then
        log_message "INFO" "Event skipped - no processing required"
        log_message "INFO" "Summary: $title - no action needed"
        exit 0
    elif [[ "$media_type" == "error" ]]; then
        log_message "ERROR" "Error detected during environment parsing: $title"
        exit 1
    fi
    
    # Execute conversion based on detected media type
    if execute_conversion "$media_type" "$media_path" "$title" "$event_type"; then
        log_message "INFO" "Post-processing completed successfully"
        log_message "INFO" "Summary: $detected_app $event_type event for '$title' processed successfully"
        exit 0
    else
        log_message "ERROR" "Post-processing failed"
        log_message "ERROR" "Summary: $detected_app $event_type event for '$title' failed"
        exit 1
    fi
}

# Execute main function with all arguments
main "$@"