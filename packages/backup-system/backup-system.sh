#!/usr/bin/env bash

# Root filesystem backup script for Unix systems.
# Purpose: Backup system files excluding user homes and temporary data.

# https://stackoverflow.com/a/984259

set -euo pipefail

# Directory with room for the archive; /tmp when unset.
STORAGE_DATA_PATH="${STORAGE_DATA_PATH:-}"
# Where the archive is copied: user@host:/directory
BACKUP_SYSTEM_TARGET="${BACKUP_SYSTEM_TARGET:-}"

# Check if running as root, if not re-exec with sudo
if [[ $EUID -ne 0 ]]; then
  exec sudo STORAGE_DATA_PATH="$STORAGE_DATA_PATH" \
    BACKUP_SYSTEM_TARGET="$BACKUP_SYSTEM_TARGET" bash "$0" "$@"
fi

# Parse command line arguments
SKIP_BACKUP=false
CUSTOM_ARCHIVE_PATH=""

while [[ $# -gt 0 ]]; do
  case $1 in
  --skip-backup)
    SKIP_BACKUP=true
    shift
    ;;
  --backup-path)
    CUSTOM_ARCHIVE_PATH="$2"
    shift 2
    ;;
  --target)
    BACKUP_SYSTEM_TARGET="$2"
    shift 2
    ;;
  *)
    echo "Unknown option: $1"
    echo "Usage: backup-system --target <user@host:/dir> [--skip-backup] [--backup-path <path>]"
    exit 1
    ;;
  esac
done

if [[ "$BACKUP_SYSTEM_TARGET" != ?*:/* ]]; then
  echo "Error: pass --target user@host:/directory or set BACKUP_SYSTEM_TARGET" >&2
  exit 1
fi

# Set archive path
HOSTNAME=$(hostname)

if [[ -n "$CUSTOM_ARCHIVE_PATH" ]]; then
  ARCHIVE_PATH="$CUSTOM_ARCHIVE_PATH"
elif [[ -n "$STORAGE_DATA_PATH" ]] && [[ -d "$STORAGE_DATA_PATH" ]] && [[ -w "$STORAGE_DATA_PATH" ]]; then
  TEMP_DIR="$STORAGE_DATA_PATH/Tmp"
  mkdir -p "$TEMP_DIR"
  ARCHIVE_PATH="$TEMP_DIR/system.tar.gz"
else
  TEMP_DIR="/tmp"
  ARCHIVE_PATH="/tmp/system.tar.gz"
fi

# Skip backup creation if requested
if [[ "$SKIP_BACKUP" == "true" ]]; then
  if [[ ! -f "$ARCHIVE_PATH" ]]; then
    echo "Error: --skip-backup specified but no backup file exists at $ARCHIVE_PATH"
    exit 1
  fi
  echo "Skipping backup creation, using existing file: $ARCHIVE_PATH"
else
  cd / || exit 1

  tar \
    --exclude='home/**' \
    --exclude='nix/**' \
    --exclude='storage/**' \
    --exclude='tmp/**' \
    --exclude='var/tmp/**' \
    --exclude='var/lib/docker/overlay2/**' \
    --exclude='proc/**' \
    --exclude='sys/**' \
    --exclude='dev/**' \
    --exclude='run/**' \
    --exclude='mnt/**' \
    --exclude='media/**' \
    \
    --no-xattrs \
    \
    -cv \
    . |
    pigz >"$ARCHIVE_PATH"
fi

DATE_DIR=$(date +%Y-%m-%d)
TARGET_HOST=${BACKUP_SYSTEM_TARGET%%:*}
TARGET_DIR=${BACKUP_SYSTEM_TARGET#*:}/$HOSTNAME/system/$DATE_DIR

# shellcheck disable=SC2029
ssh "$TARGET_HOST" "mkdir -p $(printf %q "$TARGET_DIR")"
scp "$ARCHIVE_PATH" "$TARGET_HOST:$TARGET_DIR/system.tar.gz"
rm "$ARCHIVE_PATH"
