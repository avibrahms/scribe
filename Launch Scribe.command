#!/bin/bash
# Start the installed Mac app, or restart its launchd service.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
BUNDLE="$HOME/Applications/Scribe.app"
SERVICE="gui/$(id -u)/com.avi.scribe"

failed() {
    echo "Scribe failed to start. Check the launch error above and menubar.log." >&2
    osascript -e 'display notification "Could not start Scribe. See the launcher output." with title "Scribe"' 2>/dev/null
    exit 1
}

if launchctl print "$SERVICE" >/dev/null 2>&1; then
    # -p returns the new PID. A dying, previously registered copy must not
    # satisfy the subsequent Launch Services check.
    started_pid="$(launchctl kickstart -kp "$SERVICE")" || failed
else
    open -g "$BUNDLE" || failed
    started_pid=""
fi

"$HERE/venv/bin/python" "$HERE/tools/mac_launch.py" wait "$started_pid" || failed
osascript -e 'display notification "Scribe is running." with title "Scribe"' 2>/dev/null || true
