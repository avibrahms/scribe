#!/usr/bin/env bash
# Scribe installer.
#
# Does seven things:
#   1. Creates a local venv and pip-installs dependencies.
#   2. Asks for your Groq API key (if not already set) and writes .env.
#   3. Builds a signed Scribe.app bundle via py2app.
#   4. Installs the bundle at ~/Applications/Scribe.app.
#   5. Installs a LaunchAgent that starts Scribe at login and after crashes.
#   6. Installs the read-aloud helpers and Quick Actions (install-read-aloud.sh).
#   7. Opens the Input Monitoring pane and lists the other permissions.
#
# Run from inside the cloned repo:
#     ./install.sh
#
# Re-running is safe — it upserts everything.

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_BUNDLE="$HOME/Applications/Scribe.app"
LAUNCH_AGENT="$HOME/Library/LaunchAgents/com.avi.scribe.plist"

cd "$REPO_DIR"

# --- 1. find Python ------------------------------------------------------

PYTHON_BIN="${PYTHON:-$(command -v python3.12 || command -v python3.11 || command -v python3 || true)}"
if [[ -z "$PYTHON_BIN" ]]; then
    echo "error: no python3 found. install via 'brew install python@3.12'." >&2
    exit 1
fi
echo "==> using $PYTHON_BIN"

# --- 2. venv + deps -----------------------------------------------------

if [[ ! -x "$REPO_DIR/venv/bin/python" ]]; then
    echo "==> creating venv"
    "$PYTHON_BIN" -m venv "$REPO_DIR/venv"
fi
echo "==> installing dependencies"
"$REPO_DIR/venv/bin/pip" install --upgrade pip >/dev/null
"$REPO_DIR/venv/bin/pip" install \
    -r "$REPO_DIR/requirements.txt" \
    -r "$REPO_DIR/requirements-mac.txt" \
    py2app

# --- 3. Groq API key ----------------------------------------------------

if ! env -u GROQ_API_KEY "$REPO_DIR/venv/bin/python" -c \
    'from scribe_core import load_dotenv, groq_api_key; load_dotenv(); raise SystemExit(0 if groq_api_key() else 1)'; then
    echo
    echo "Scribe uses Groq's free Whisper API for dictation."
    echo "Get a free key at https://console.groq.com/keys"
    GROQ_KEY="${GROQ_API_KEY:-}"
    if [[ -z "$GROQ_KEY" ]]; then
        read -r -s -p "Paste your Groq API key: " GROQ_KEY
        echo
    fi
    if [[ -z "$GROQ_KEY" ]]; then
        echo "error: empty key — aborting." >&2
        exit 1
    fi
    (umask 077; printf '%s\n' "$GROQ_KEY" | "$REPO_DIR/venv/bin/python" -c \
        'import sys; from scribe_core import save_groq_key_to_dotenv; save_groq_key_to_dotenv(sys.stdin.readline())')
    echo "==> wrote $REPO_DIR/.env (chmod 600, gitignored)"
fi

# --- 4. build .app bundle ----------------------------------------------

echo "==> building Scribe.app (py2app alias mode)"
rm -rf "$REPO_DIR/build" "$REPO_DIR/dist"
"$REPO_DIR/venv/bin/python" setup.py py2app -A >/dev/null

# Replace any old bundle at ~/Applications/Scribe.app
mkdir -p "$HOME/Applications"
rm -rf "$APP_BUNDLE"
cp -R "$REPO_DIR/dist/Scribe.app" "$APP_BUNDLE"

# Re-sign with our stable identifier so TCC grants attach to com.avi.scribe
# (and persist across rebuilds as long as the identifier is unchanged).
codesign --force --sign - --identifier com.avi.scribe --deep "$APP_BUNDLE"

# Register with Launch Services so macOS recognises the bundle immediately.
/System/Library/Frameworks/CoreServices.framework/Versions/A/Frameworks/LaunchServices.framework/Versions/A/Support/lsregister -f "$APP_BUNDLE"

# --- 5. LaunchAgent -----------------------------------------------------

echo "==> installing LaunchAgent at $LAUNCH_AGENT"
"$REPO_DIR/venv/bin/python" "$REPO_DIR/tools/mac_launch.py" write-agent

launchctl bootout "gui/$(id -u)/com.avi.scribe" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$LAUNCH_AGENT"
"$REPO_DIR/venv/bin/python" "$REPO_DIR/tools/mac_launch.py" wait

# --- 6. read aloud ------------------------------------------------------

"$REPO_DIR/install-read-aloud.sh"

# --- 7. permissions -----------------------------------------------------

cat <<'EOF'

Scribe is now running. Look for 🎙 in your menubar.

One-time permission grants — grant each once, they persist forever:

  1. Input Monitoring  (to observe your dictation hotkey)
  2. Accessibility     (to synthesize ⌘V and paste the transcript)
  3. Microphone        (to record — will prompt automatically on first use)

Opening System Settings at Input Monitoring now. Add Scribe.app and toggle
ON, then switch to the Accessibility pane (sidebar) and do the same.

EOF

open "x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent" || true

echo "done."
