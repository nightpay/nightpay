#!/usr/bin/env bash
# NightPay daily maintenance — installed as nightpay-maintenance.timer.
#
#   - integrity check of every database, and fresh query-planner statistics
#     (PRAGMA optimize under analysis_limit, so it finishes in milliseconds
#     even with 100,000 agents and never holds the write lock for long)
#   - prunes old release directories, keeping the newest NIGHTPAY_KEEP_RELEASES
#     and never the one `current` points at
#   - reports the footprint of state, backups and journal
#
# Env (ops env file first, then these defaults):
#   NIGHTPAY_DATA_DIR         state directory               /var/lib/nightpay
#   NIGHTPAY_BACKUP_DIR       backups                       /var/lib/nightpay-backups
#   NIGHTPAY_RELEASES_DIR     release directories           /opt/nightpay-marketplace/releases
#   NIGHTPAY_KEEP_RELEASES    release directories to keep   5
set -uo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/nightpay-lib.sh"
nightpay_read_env "${NIGHTPAY_OPS_ENV:-/etc/nightpay/ops.env}"

DATA_DIR="${NIGHTPAY_DATA_DIR:-/var/lib/nightpay}"
BACKUP_DIR="${NIGHTPAY_BACKUP_DIR:-/var/lib/nightpay-backups}"
RELEASES_DIR="${NIGHTPAY_RELEASES_DIR:-/opt/nightpay-marketplace/releases}"
KEEP_RELEASES="${NIGHTPAY_KEEP_RELEASES:-5}"
SERVICE_USER="${NIGHTPAY_SERVICE_USER:-nightpay}"
[[ "$KEEP_RELEASES" =~ ^[0-9]+$ ]] || { echo "ERROR: NIGHTPAY_KEEP_RELEASES must be an integer" >&2; exit 2; }
FAILED=0

echo "== databases in $DATA_DIR"
# As the service user, so no sidecar file is ever created with the wrong owner.
DB_AS=()
if [[ "$(id -u)" == 0 ]] && id "$SERVICE_USER" >/dev/null 2>&1 && command -v runuser >/dev/null 2>&1; then
  DB_AS=(runuser -u "$SERVICE_USER" --)
fi
"${DB_AS[@]}" python3 - "$DATA_DIR" <<'PY' || FAILED=1
import pathlib
import sqlite3
import sys

state = pathlib.Path(sys.argv[1])
databases = sorted(state.rglob("*.db"))
if not databases:
    print("  no SQLite databases found")
broken = 0
for path in databases:
    # mode=rw: PRAGMA optimize may write sqlite_stat1; a missing file is an error, never created.
    db = sqlite3.connect(f"file:{path.as_posix()}?mode=rw", uri=True, timeout=120)
    try:
        verdict = db.execute("PRAGMA quick_check").fetchone()[0]
        if verdict != "ok":
            print(f"  FAIL {path.relative_to(state)}: quick_check: {verdict}")
            broken += 1
            continue
        db.execute("PRAGMA analysis_limit=1000")
        db.execute("PRAGMA optimize")
        db.commit()
        tables = db.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
        print(f"  ok {path.relative_to(state)}: {path.stat().st_size // 1024} KiB, {tables} tables, integrity ok")
    except sqlite3.Error as error:
        print(f"  FAIL {path.relative_to(state)}: {error}")
        broken += 1
    finally:
        db.close()
sys.exit(1 if broken else 0)
PY

echo "== releases in $RELEASES_DIR"
PRUNED=0
if [[ -d "$RELEASES_DIR" ]]; then
  CURRENT="$(readlink -f "${RELEASES_DIR%/}/../current" 2>/dev/null || true)"
  COUNT=0
  while IFS= read -r release; do
    COUNT=$((COUNT + 1))
    ((COUNT > KEEP_RELEASES)) || continue
    if [[ "$(readlink -f "$release")" == "$CURRENT" ]]; then
      echo "  keep (current) $release"
      continue
    fi
    rm -rf -- "${release%/}"
    PRUNED=$((PRUNED + 1))
    echo "  pruned $release"
  done < <(find "$RELEASES_DIR" -mindepth 1 -maxdepth 1 -type d -printf '%T@ %p\n' | sort -rn | cut -d' ' -f2-)
  echo "  $((COUNT - PRUNED)) release(s) kept, $PRUNED pruned"
fi

echo "== footprint"
du -sh "$DATA_DIR" "${BACKUP_DIR:-/nonexistent}" 2>/dev/null | awk '{print "  " $0}'
command -v journalctl >/dev/null 2>&1 && echo "  journal: $(journalctl --disk-usage 2>/dev/null | head -n 1)"

if ((FAILED)); then
  echo "maintenance: FAILED"
  exit 1
fi
echo "maintenance: OK"
