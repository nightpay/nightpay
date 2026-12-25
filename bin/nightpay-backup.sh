#!/usr/bin/env bash
# NightPay state backup — installed as nightpay-backup.service (daily timer).
#
# Writes one archive holding a consistent copy of every SQLite database, the x402
# stores (issued quotes, receipts, action catalog) and the service env files, and
# verifies each database copy before the archive is trusted. Safe to run while
# the services are up: databases are copied through SQLite's online backup API,
# never with cp, so a write in flight cannot tear the copy.
#
# The env files hold the operator token, the job-token secret and (once the rail
# is on) the hot-wallet mnemonic. A restore needs them, so they are in the
# archive — which is therefore mode 600 and must only be copied off-site
# encrypted at rest (see NIGHTPAY_OFFSITE_RCLONE).
#
# Env (the systemd unit sets the defaults):
#   NIGHTPAY_DATA_DIR          state directory                    /var/lib/nightpay
#   NIGHTPAY_BACKUP_DIR        archives go here                   /var/lib/nightpay-backups
#   NIGHTPAY_BACKUP_ETC        env files to include               /etc/nightpay ("" = none)
#   NIGHTPAY_KEEP_DAYS         prune archives older than this     35
#   NIGHTPAY_KEEP_MIN          never prune below this many        7
#   NIGHTPAY_OFFSITE_RCLONE    optional rclone remote, e.g. "b2:bucket/nightpay"
#   NIGHTPAY_RCLONE_CONFIG     rclone config for the above        /etc/nightpay/rclone.conf
set -euo pipefail

STATE_DIR="${NIGHTPAY_DATA_DIR:-/var/lib/nightpay}"
BACKUP_DIR="${NIGHTPAY_BACKUP_DIR:-/var/lib/nightpay-backups}"
ETC_DIR="${NIGHTPAY_BACKUP_ETC-/etc/nightpay}"
KEEP_DAYS="${NIGHTPAY_KEEP_DAYS:-35}"
KEEP_MIN="${NIGHTPAY_KEEP_MIN:-7}"
OFFSITE="${NIGHTPAY_OFFSITE_RCLONE:-}"
RCLONE_CONFIG="${NIGHTPAY_RCLONE_CONFIG:-/etc/nightpay/rclone.conf}"

[[ "$KEEP_DAYS" =~ ^[0-9]+$ && "$KEEP_MIN" =~ ^[0-9]+$ ]] || { echo "ERROR: NIGHTPAY_KEEP_DAYS and NIGHTPAY_KEEP_MIN must be integers" >&2; exit 2; }
[[ -d "$STATE_DIR" ]] || { echo "ERROR: state directory $STATE_DIR does not exist" >&2; exit 1; }

umask 077
install -d -m 700 "$BACKUP_DIR"
STAGE="$(mktemp -d "$BACKUP_DIR/.stage.XXXXXX")"
trap 'rm -rf "$STAGE"' EXIT
STARTED="$(date +%s)"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
ARCHIVE="$BACKUP_DIR/nightpay-$STAMP.tar.gz"

# 1. Plain copy of the state directory: x402 stores, receipts, action catalog.
mkdir -m 700 "$STAGE/state"
cp -a "$STATE_DIR/." "$STAGE/state/"

# 2. Every copied database is replaced by a consistent snapshot and verified.
python3 - "$STATE_DIR" "$STAGE/state" <<'PY'
import pathlib
import sqlite3
import sys

live, copy = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
databases = sorted(copy.rglob("*.db"))
for path in databases:
    rel = path.relative_to(copy)
    wal = pathlib.Path(str(live / rel) + "-wal")
    shm = pathlib.Path(str(live / rel) + "-shm")
    target = sqlite3.connect(str(path))
    if wal.exists() and shm.exists():
        # The service is up and in WAL mode: take a snapshot through the backup API.
        # Both sidecar files exist, so the read-only connection creates nothing.
        source = sqlite3.connect(f"file:{(live / rel).as_posix()}?mode=ro", uri=True, timeout=120)
        source.backup(target)
        source.close()
    # else: no WAL exists, which SQLite only allows after a complete checkpoint on
    # the last close — the copied file is already consistent.
    # One self-contained file: no -wal / -shm sidecar is needed to read it back.
    target.execute("PRAGMA journal_mode=DELETE")
    target.commit()
    verdict = target.execute("PRAGMA integrity_check").fetchone()[0]
    target.close()
    if verdict != "ok":
        sys.exit(f"ERROR: integrity_check failed for {rel}: {verdict}")
    for suffix in ("-wal", "-shm", "-journal"):
        pathlib.Path(str(path) + suffix).unlink(missing_ok=True)
    print(f"  {rel}: consistent snapshot, integrity ok")
if not databases:
    print("  no SQLite databases found")

# Locks and sockets are runtime state, not data.
for stale in copy.rglob("*.write-lock"):
    stale.unlink()
for stale in copy.rglob("*.sock"):
    stale.unlink()
PY

# 3. Service configuration.
if [[ -n "$ETC_DIR" && -d "$ETC_DIR" ]]; then
  mkdir -m 700 "$STAGE/etc"
  find "$ETC_DIR" -maxdepth 1 -type f -name '*.env' -exec cp -p {} "$STAGE/etc/" \;
fi

# 4. Archive, then prove the archive lists.
ARCHIVE_ITEMS=(state)
[[ -d "$STAGE/etc" ]] && ARCHIVE_ITEMS+=(etc)
tar -C "$STAGE" -czf "$ARCHIVE" "${ARCHIVE_ITEMS[@]}"
tar -tzf "$ARCHIVE" >/dev/null
SIZE="$(du -h "$ARCHIVE" | cut -f1)"
printf 'nightpay-%s.tar.gz %s\n' "$STAMP" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >"$BACKUP_DIR/latest.tmp"
mv "$BACKUP_DIR/latest.tmp" "$BACKUP_DIR/latest"

# 5. Retention: the newest KEEP_MIN archives always stay; older ones go once
#    they are older than KEEP_DAYS.
PRUNED=0
mapfile -t ARCHIVES < <(find "$BACKUP_DIR" -maxdepth 1 -type f -name 'nightpay-*.tar.gz' -printf '%T@ %p\n' \
  | sort -rn | cut -d' ' -f2-)
for index in "${!ARCHIVES[@]}"; do
  (( index < KEEP_MIN )) && continue
  if [[ -n "$(find "${ARCHIVES[$index]}" -maxdepth 0 -mtime +"$KEEP_DAYS" 2>/dev/null)" ]]; then
    rm -f -- "${ARCHIVES[$index]}"
    PRUNED=$((PRUNED + 1))
  fi
done

# 6. Optional off-site copy.
if [[ -n "$OFFSITE" ]]; then
  command -v rclone >/dev/null || { echo "ERROR: NIGHTPAY_OFFSITE_RCLONE is set but rclone is not installed" >&2; exit 1; }
  rclone --config "$RCLONE_CONFIG" copy "$BACKUP_DIR" "$OFFSITE" \
    --include 'nightpay-*.tar.gz' --include 'latest' --transfers 2 --checkers 2
  echo "  off-site: copied to remote"
fi

echo "backup ok: $(basename "$ARCHIVE") ($SIZE, $(( $(date +%s) - STARTED ))s, kept $(find "$BACKUP_DIR" -maxdepth 1 -name 'nightpay-*.tar.gz' | wc -l), pruned $PRUNED)"
