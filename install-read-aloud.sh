#!/usr/bin/env bash
# Installs (or updates) what Read aloud runs outside the app: the helpers in
# ~/bin and the three Quick Actions the hotkeys are bound to. Called by
# install.sh; run it alone after changing anything in bin/.
#
# Existing Scribe Quick Actions keep their names and keyboard shortcuts.

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="$HOME/bin"
SERVICES_DIR="$HOME/Library/Services"

# --- the Edge voices' library, in its own environment ---------------------
EDGE_PYTHON="$(python3 "$REPO_DIR/tools/read_aloud_helpers.py" --interpreter)"
if [[ ! -x "$EDGE_PYTHON" ]]; then
    echo "==> installing edge-tts (pipx)"
    pipx install edge-tts >/dev/null
fi
"$EDGE_PYTHON" -c 'import edge_tts'

# --- the audio player ------------------------------------------------------
if ! command -v play >/dev/null && [[ ! -x /opt/homebrew/bin/play && ! -x /usr/local/bin/play ]]; then
    echo "warning: install the SoX player to hear the online voices:" >&2
    echo "         brew install sox" >&2
fi

# --- helpers ---------------------------------------------------------------
echo "==> installing read-aloud helpers in $BIN_DIR"
python3 "$REPO_DIR/tools/read_aloud_helpers.py" "$EDGE_PYTHON"
# The helper of the OpenAI engine, which Speechify replaced.
rm -f "$BIN_DIR/openai-tts-stream"

# --- Quick Actions ---------------------------------------------------------
mkdir -p "$SERVICES_DIR"
installed_one=""
for w in "$REPO_DIR"/services/*.workflow; do
    name="$(basename "$w")"
    if [[ ! -e "$SERVICES_DIR/$name" ]]; then
        staging="$(mktemp -d "$SERVICES_DIR/.scribe-install.XXXXXX")"
        (trap 'rm -rf "$staging"' EXIT
         cp -R "$w" "$staging/$name"
         mv "$staging/$name" "$SERVICES_DIR/$name")
        installed_one=1
        echo "==> installed Quick Action: ${name%.workflow}"
    elif ! cmp -s "$w/Contents/document.wflow" "$SERVICES_DIR/$name/Contents/document.wflow"; then
        target="$SERVICES_DIR/$name/Contents/document.wflow"
        uuid_key="Print :actions:0:action:UUID"
        if [[ "$(/usr/libexec/PlistBuddy -c "$uuid_key" "$target")" != "$(/usr/libexec/PlistBuddy -c "$uuid_key" "$w/Contents/document.wflow")" ]]; then
            echo "error: a different workflow already owns $SERVICES_DIR/$name" >&2
            exit 1
        fi
        # Keep a restorable copy in case the installed action was customized.
        backups="$HOME/.config/scribe/service-backups"
        mkdir -p "$backups"
        backup="$(mktemp "$backups/${name%.workflow}.XXXXXX")"
        cp "$target" "$backup"
        stage="$(mktemp "$SERVICES_DIR/$name/Contents/.scribe.XXXXXX")"
        cp -p "$w/Contents/document.wflow" "$stage"
        mv -f "$stage" "$target"
        echo "==> updated ${name%.workflow}; previous action saved at $backup"
    fi
done
# Register again even if a previous run copied the files and stopped here.
/System/Library/CoreServices/pbs -update
if [[ -n "$installed_one" ]]; then
    cat <<'MSG'

Give the Quick Actions their shortcuts, once: System Settings → Keyboard →
Keyboard Shortcuts → Services → General:
    Speak Selection Edge TTS   ⌃D
    Speak Clipboard Edge TTS   ⌃X
    Stop Speaking              ⌃S
MSG
fi
