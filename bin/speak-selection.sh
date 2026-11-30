#!/bin/bash
# Speak selected / clipboard text using the engine selected in Scribe.
#
# Reads the engines from ~/.config/speak-selection/settings.json ("engine":
# the default, "engine_by_lang": one per language; "speechify" | "edge") so
# the global hotkey matches whatever you picked in the Scribe menu for the
# language of the text. Edge, the free one, speaks unless Speechify was
# picked there, and whenever Speechify is unavailable.
#
# Triggered via the "Speak Selection" Quick Action (⌃D) and the clipboard
# one (⌃X). Accepts selected items as arguments, text on stdin (--stdin), or the clipboard.

KEY_FILE="$HOME/.config/speak-selection/speechify_key"
EDGE="$HOME/bin/edge-tts-stream"
SPEECHIFY="$HOME/bin/speechify-tts-stream"
PICK_ENGINE="$HOME/bin/tts_engine.py"

report_failure() {
    printf '%s\n' "$1" >&2
    osascript -e 'on run argv' \
        -e 'display notification (item 1 of argv) with title "Read aloud failed"' \
        -e 'end run' "$1" >/dev/null 2>&1
}

# New selection workflows pass their full input on stdin. Older workflows
# may pass several selected items as arguments.
if [ "$#" -eq 1 ] && [ "$1" = "--stdin" ]; then
    TEXT="$(cat)" || { report_failure "Could not read the selected text."; exit 1; }
elif [ "$#" -gt 0 ]; then
    TEXT="$(printf '%s\n' "$@")"
else
    TEXT="$(pbpaste)" || { report_failure "Could not read the clipboard."; exit 1; }
fi
[ -z "$TEXT" ] && exit 0

# --- pick engine (default edge) -------------------------------------------
# The engine chosen in the Scribe menu for the language of this text, else
# the default one. Edge, the free one, whenever the picker says nothing.
ENGINE="$(printf '%s' "$TEXT" | "$PICK_ENGINE" 2>/dev/null)"

if [ "$ENGINE" != "speechify" ]; then
    HELPER="$EDGE"
else
    HELPER="$SPEECHIFY"
    # Speechify unusable (no helper or no key anywhere)? fall back to Edge so
    # the hotkey still speaks instead of silently doing nothing.
    if [ ! -x "$HELPER" ] || { [ -z "$SPEECHIFY_API_KEY" ] && [ ! -s "$KEY_FILE" ]; }; then
        HELPER="$EDGE"
    fi
fi

# The helpers stop any current playback themselves, read their voice
# from settings.json, and clean up. When synthesis fails they exit 1 with a
# "[…-tts] reason" line on stderr (Stop kills them by signal instead), so say
# why rather than leaving the hotkey silently dead.
ERR="$(printf '%s' "$TEXT" | "$HELPER" --stdin 2>&1 >/dev/null)"
status=$?
case "$status" in
    0|137|143) exit 0 ;;  # an intentional Stop sends SIGTERM or SIGKILL
esac
REASON="$(printf '%s\n' "$ERR" | sed -n 's/^\[[a-z]*-tts\] //p' | tail -1)"
if [ "$status" -eq 126 ] || [ "$status" -eq 127 ]; then
    REASON="Could not start the read-aloud helper. Reinstall the read-aloud helpers."
fi
report_failure "${REASON:-The speech helper failed (exit $status).}"
exit "$status"
