#!/usr/bin/env bash
# Pulls the latest code, restarts the backend if anything changed, and rolls back if the new version won't start.
# Runs daily from flightdisplay-update.timer. Safe to run by hand. Never touches config.json or data files (they're git-ignored).
DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$DIR" || exit 1
LOG="$DIR/update.log"
log() { echo "$(date '+%F %T') $*" | tee -a "$LOG"; }
[ -f "$LOG" ] && [ "$(stat -c %s "$LOG")" -gt 200000 ] && tail -n 200 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"

OLD="$(git rev-parse HEAD)"
if ! git fetch --quiet origin 2>>"$LOG"; then log "fetch failed (offline?) - will retry next run"; exit 0; fi
BRANCH="$(git rev-parse --abbrev-ref HEAD)"
if [ "$(git rev-parse "origin/$BRANCH")" = "$OLD" ]; then log "up to date ($OLD)"; exit 0; fi
if ! git merge --ff-only "origin/$BRANCH" >>"$LOG" 2>&1; then log "cannot fast-forward (local edits?) - skipped"; exit 1; fi
NEW="$(git rev-parse HEAD)"
log "updated $OLD -> $NEW"

sudo systemctl restart flightdisplay.service
ok=0
for i in $(seq 1 20); do
  sleep 2
  if curl -sf http://localhost:8080/api/config >/dev/null; then ok=1; break; fi
done
if [ "$ok" = 1 ]; then
  log "new version is running"
  # reload the on-screen page (kiosk.sh relaunches the browser)
  pkill -f -- '--kiosk' 2>/dev/null || true
else
  log "new version FAILED to start - rolling back to $OLD"
  git reset --hard "$OLD" >>"$LOG" 2>&1
  sudo systemctl restart flightdisplay.service
  exit 1
fi
