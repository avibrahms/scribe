#!/usr/bin/env python3
"""
Scribe — macOS menubar app for voice in and voice out.

Two things in one:

  • TTS  — free Microsoft Edge voices via the `edge-tts` package, or
           Speechify's. The menu's choices are mirrored in
           ~/.config/speak-selection/settings.json, which the read-aloud
           helpers in ~/bin (and so the ⌃D / ⌃X hotkeys) read.

  • STT  — hold a modifier key to record. Pick which key from the
           "Dictation Hotkey" menu (Right ⌥ Option, Fn/🌐 Globe, etc).
           On release, the clip is sent to Groq Whisper
           (whisper-large-v3-turbo, free) and the transcript is pasted
           into whatever text field currently has focus. Every transcript
           is kept in History and is one click away from the menubar.

           Missed the text field? Press ⌃⌘V anywhere to paste the last
           transcript again.

The Groq API key is loaded (in order) from:
    $GROQ_API_KEY env var  →  ./.env (in the app folder)  →  ~/.config/scribe/config.json

Permissions needed on first launch (System Settings → Privacy & Security):
  • Microphone            — to record
  • Input Monitoring      — to observe the hotkey
  • Accessibility         — to post ⌘V into the focused field
"""

from __future__ import annotations

# -- Accessory activation policy: off the Dock, windows can focus ----------
# LSBackgroundOnly=1 would prevent any modal dialog (e.g. "Set Groq API
# key…") from taking focus — the dialog appears but can't be interacted
# with, which looks like the whole app has frozen. LSUIElement is the
# standard policy for menubar apps and lets us briefly activate when a
# dialog needs attention.
from AppKit import NSBundle
NSBundle.mainBundle().infoDictionary()["LSUIElement"] = "1"

import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import rumps

from scribe_core import (
    APP_NAME,
    APP_DIR,
    DOTENV_FILE,
    CONFIG_DIR,
    HISTORY_FILE,
    CONFIG_FILE,
    SPEAK_SELECTION_DIR,
    SETTINGS_FILE,
    VOICES,
    DEFAULT_VOICE,
    SPEECHIFY_VOICES,
    Recorder,
    prewarm_recorder,
    load_dotenv as _load_dotenv,
    append_history,
    load_history,
    clear_history,
    load_cfg,
    save_cfg,
    groq_api_key,
    save_groq_key_to_dotenv,
    load_stt_language,
    load_voice,
    save_stt_language,
    load_input_device,
    save_input_device,
    list_input_devices,
    save_voice,
    load_tts_engine,
    save_tts_engine,
    save_tts_engine_for_lang,
    effective_tts_engine,
    resolve_tts_engine,
    load_speechify_voice,
    save_speechify_voice,
    speechify_voice_name,
    load_speechify_speed,
    save_speechify_speed,
    load_edge_rate,
    load_edge_pitch,
    load_edge_volume,
    save_edge_prosody,
    speechify_api_key,
    save_speechify_key,
    TTS_LANGS,
    TTS_LANG_LABELS,
    lang_of_voice,
    load_tts_autodetect,
    save_tts_autodetect,
    load_edge_voice_map,
    load_speechify_voice_map,
    save_edge_voice_for_lang,
    save_speechify_voice_for_lang,
    effective_tts_voice,
    sync_speak_settings,
    transcribe,
    save_unsent_recording,
    list_unsent_recordings,
    unsent_recorded_at,
    unsent_language,
    transcribe_unsent,
    mark_recovered,
    wav_duration_ms,
    is_garbage,
)

from AppKit import (
    NSApp,
    NSApplicationActivationPolicyAccessory,
    NSApplicationActivationPolicyRegular,
    NSPasteboard,
    NSPasteboardTypeString,
    NSWorkspace,
    NSWorkspaceWillSleepNotification,
    NSWorkspaceSessionDidResignActiveNotification,
    NSSound,
)
from contextlib import contextmanager
from Foundation import NSURL, NSObject
from PyObjCTools.AppHelper import callAfter
from Quartz import (
    CGEventTapCreate,
    CGEventTapEnable,
    CGEventGetFlags,
    CGEventSourceKeyState,
    kCGEventSourceStateHIDSystemState,
    CGPreflightPostEventAccess,
    CGEventGetIntegerValueField,
    CGEventMaskBit,
    CGEventCreateKeyboardEvent,
    CGEventPost,
    CGEventSetFlags,
    CFMachPortCreateRunLoopSource,
    CFRunLoopAddSource,
    CFRunLoopRun,
    CFRunLoopGetCurrent,
    kCFRunLoopCommonModes,
    kCGEventFlagsChanged,
    kCGEventKeyDown,
    kCGEventTapDisabledByTimeout,
    kCGEventTapDisabledByUserInput,
    kCGHIDEventTap,
    kCGHeadInsertEventTap,
    kCGAnnotatedSessionEventTap,
    kCGSessionEventTap,
    kCGKeyboardEventKeycode,
)


# Load .env from the app directory so GROQ_API_KEY is available before any
# call into scribe_core.groq_api_key().
_load_dotenv(DOTENV_FILE)

EDGE_TTS_STREAM = Path.home() / "bin" / "edge-tts-stream"
SPEECHIFY_TTS_STREAM = Path.home() / "bin" / "speechify-tts-stream"
# Written by whichever helper is reading, removed when it ends.
TTS_PID_FILE = Path.home() / ".config" / "speak-selection" / "speak.pid"
# Both helpers explain a failed synthesis in one "[…-tts] reason" stderr line.
_RE_TTS_HELPER_ERROR = re.compile(r"^\[(?:edge|speechify)-tts\] (.+)$", re.M)
_TTS_ENGINE_NAMES = {"speechify": "Speechify", "edge": "Microsoft Edge"}
_TTS_ENGINE_CHOICES = (
    ("speechify", "Speechify · most natural"),
    ("edge", "Microsoft Edge · free"),
)


def _tts_failure_reason(stderr_text: str, code: int) -> str:
    """The helper's own explanation of why it failed, else its exit code."""
    found = _RE_TTS_HELPER_ERROR.findall(stderr_text)
    if found:
        return found[-1].strip()[:200]
    return f"The speech helper exited with code {code}."


# ---------- TTS tuning presets (menu-driven, all persisted) ---------------
# Every tweakable parameter for each engine is exposed in the menu bar with a
# curated set of presets plus a "Custom…" entry for exact values. Nothing here
# requires touching code — selecting an item persists it and the helpers pick
# it up on the next utterance.

SPEECHIFY_SPEED_PRESETS = [
    ("0.5× — very slow", 0.5), ("0.75× — slow", 0.75), ("0.9×", 0.9),
    ("1.0× — normal", 1.0), ("1.1×", 1.1), ("1.25× — brisk", 1.25),
    ("1.5× — fast", 1.5), ("2.0× — very fast", 2.0),
]

EDGE_RATE_PRESETS = [
    ("-50% — very slow", "-50%"), ("-25% — slow", "-25%"), ("-10%", "-10%"),
    ("+0% — normal", "+0%"), ("+10%", "+10%"), ("+25% — brisk", "+25%"),
    ("+50% — fast", "+50%"), ("+100% — very fast", "+100%"),
]

EDGE_PITCH_PRESETS = [
    ("-50Hz — deep", "-50Hz"), ("-25Hz", "-25Hz"), ("-10Hz", "-10Hz"),
    ("+0Hz — normal", "+0Hz"), ("+10Hz", "+10Hz"), ("+25Hz", "+25Hz"),
    ("+50Hz — high", "+50Hz"),
]

EDGE_VOLUME_PRESETS = [
    ("-50% — quiet", "-50%"), ("-25%", "-25%"), ("+0% — normal", "+0%"),
    ("+25%", "+25%"), ("+50% — loud", "+50%"), ("+100% — max", "+100%"),
]

def _parse_speed(raw: str):
    """'1.25', '1.25×', '2' -> clamped float, or None if not a number."""
    raw = raw.strip().rstrip("×x").strip()
    try:
        return min(4.0, max(0.5, round(float(raw), 2)))
    except ValueError:
        return None


def _parse_percent(raw: str):
    """'25', '+25%', '-10' -> normalized '+25%'/'-10%', or None."""
    raw = raw.strip().rstrip("%").strip()
    try:
        n = int(round(float(raw)))
    except ValueError:
        return None
    n = max(-100, min(200, n))
    return f"{n:+d}%"


def _parse_hertz(raw: str):
    """'20', '+20Hz', '-15hz' -> normalized '+20Hz'/'-15Hz', or None."""
    raw = raw.strip()
    raw = re.sub(r"(?i)hz$", "", raw).strip()
    try:
        n = int(round(float(raw)))
    except ValueError:
        return None
    n = max(-100, min(100, n))
    return f"{n:+d}Hz"


# ---------- helpers: foreground activation --------------------------------

@contextmanager
def _foreground_app():
    """
    Temporarily promote the app to a Regular activation policy so modal
    dialogs (rumps.Window, rumps.alert) can take focus. Without this, under
    LSUIElement the dialog appears but the menu system is left in a modal
    state with no interactable window — looks like a freeze.
    """
    app = NSApp()
    restored = False
    try:
        if app is not None:
            app.setActivationPolicy_(NSApplicationActivationPolicyRegular)
            app.activateIgnoringOtherApps_(True)
            restored = True
        yield
    finally:
        if restored and app is not None:
            app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)


# ---------- helpers: pasteboard / paste -----------------------------------

_pasteboard_lock = threading.RLock()


def _set_clipboard_text(pb, text: str) -> None:
    if not pb.setString_forType_(text, NSPasteboardTypeString):
        raise RuntimeError("Could not write to the clipboard")


def copy_to_pasteboard(text: str) -> None:
    with _pasteboard_lock:
        pb = NSPasteboard.generalPasteboard()
        pb.clearContents()
        _set_clipboard_text(pb, text)


def _copy_with_notice(text: str, title: str, message: str) -> None:
    try:
        copy_to_pasteboard(text)
    except Exception as exc:
        rumps.notification("Could not copy transcript", "", str(exc))
    else:
        rumps.notification(title, "", message)


def post_cmd_v() -> None:
    """Send ⌘V so whatever has focus receives a paste."""
    post_cmd_key(9)


# Longest wait for the frontmost app to answer ⌘C.
_COPY_WAIT_S = 0.6


def post_cmd_c() -> None:
    """Send ⌘C so the frontmost app copies the current selection."""
    post_cmd_key(8)


def post_cmd_key(keycode: int) -> None:
    """Send ⌘ + keycode to the frontmost app."""
    CMD = 1 << 20  # kCGEventFlagMaskCommand

    down = CGEventCreateKeyboardEvent(None, keycode, True)
    CGEventSetFlags(down, CMD)
    CGEventPost(kCGHIDEventTap, down)

    up = CGEventCreateKeyboardEvent(None, keycode, False)
    CGEventSetFlags(up, CMD)
    CGEventPost(kCGHIDEventTap, up)


def _snapshot_pasteboard() -> list[dict[str, bytes]]:
    """
    Take a best-effort snapshot of the current general pasteboard — every
    item × every declared type → raw data bytes. Good enough to restore
    text, RTF, images, files, and most anything else the OS puts there.
    """
    pb = NSPasteboard.generalPasteboard()
    items = pb.pasteboardItems() or []
    snap: list[dict[str, bytes]] = []
    for item in items:
        types = list(item.types() or [])
        blob: dict[str, bytes] = {}
        for t in types:
            data = item.dataForType_(t)
            if data is None:
                continue
            # NSData → python bytes via bytes(...)
            try:
                blob[str(t)] = bytes(data)
            except Exception:
                pass
        if blob:
            snap.append(blob)
    return snap


def _restore_pasteboard(snapshot: list[dict[str, bytes]]) -> None:
    from AppKit import NSPasteboardItem
    from Foundation import NSData
    pb = NSPasteboard.generalPasteboard()
    pb.clearContents()
    items = []
    for blob in snapshot:
        item = NSPasteboardItem.alloc().init()
        for t, data in blob.items():
            nsdata = NSData.dataWithBytes_length_(data, len(data))
            item.setData_forType_(nsdata, t)
        items.append(item)
    if items:
        pb.writeObjects_(items)


def _pasteboard_text() -> str:
    pb = NSPasteboard.generalPasteboard()
    value = pb.stringForType_(NSPasteboardTypeString)
    return str(value) if value is not None else ""


# Characters that mean "no leading space needed" when they are the last
# char of the previous Scribe paste. Whitespace (already spaced), openers
# and opening quotes ("hello (" → no space before "world"), hyphens inside
# words (well-known), and slash/at/hash for URLs and handles.
_NO_SPACE_BEFORE = frozenset(
    " \t\n\r\xa0\u2028\u2029"  # all flavors of whitespace
    "([{<"                     # openers
    "\"'`"                     # straight quotes
    "\u201c\u2018\u00ab"       # opening curly/guillemet quotes
    "-\u2013\u2014"            # hyphen, en-dash, em-dash
    "/@#"                      # URL / handle / hashtag
)


# ---------- voice-token expansion -----------------------------------------
#
# Spoken phrase → literal character. Only "joiner" style symbols — ones
# that naturally live between two words with no surrounding spaces
# (foo/bar, foo-bar, foo_bar, @handle). Punctuation that hugs one side
# (periods, question marks, parentheses) isn't covered here because
# Whisper already emits those correctly from prosody.
#
# Longer phrases must come before shorter ones that share a suffix so
# "forward slash" is consumed before "slash" gets a chance to match.
#
# Known trade-off: if the user genuinely means the WORD "slash"/"dash" in
# a sentence, it'll still get converted. For hands-free coding/URL/email
# dictation the ergonomic win is worth the rare false positive; the user
# can always edit.
_VOICE_JOINERS: list[tuple[str, str]] = [
    # Two-word phrases first (longest-match ordering).
    ("forward slash", "/"),
    ("back slash",    "\\"),
    ("under score",   "_"),
    ("at sign",       "@"),
    ("hash sign",     "#"),
    ("pound sign",    "#"),
    ("plus sign",     "+"),
    ("equals sign",   "="),
    ("equal sign",    "="),
    ("percent sign",  "%"),
    ("dollar sign",   "$"),
    ("vertical bar",  "|"),
    # Single-word tokens.
    ("hashtag",       "#"),
    ("asterisk",      "*"),
    ("backslash",     "\\"),
    ("underscore",    "_"),
    ("ampersand",     "&"),
    ("slash",         "/"),
    ("hyphen",        "-"),
    ("dash",          "-"),
    ("tilde",         "~"),
    ("caret",         "^"),
    ("pipe",          "|"),
]

# Precompiled patterns: `\s*\b…\b\s*` so surrounding whitespace is
# consumed ("foo slash bar" → "foo/bar"), word boundaries so substrings
# inside real words are left alone ("slashed", "dashboard").
_VOICE_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\s*\b" + re.escape(phrase) + r"\b\s*", re.IGNORECASE), char)
    for phrase, char in _VOICE_JOINERS
]


def _apply_voice_tokens(text: str) -> str:
    """
    Replace spoken joiner tokens with their literal characters, eating
    surrounding whitespace so the output reads as natural inline
    punctuation.

        "hello slash world"     → "hello/world"
        "foo dash bar"          → "foo-bar"
        "my path underscore x"  → "my path_x"
        "ship it hashtag launch"→ "ship it#launch"

    Applied in insertion order — longer phrases first — so "forward
    slash" wins over "slash", etc.
    """
    for pattern, char in _VOICE_PATTERNS:
        # Replacement goes through a lambda so backreferences like `\1`
        # and a literal `\` in `char` aren't interpreted by re.sub.
        text = pattern.sub(lambda _m, c=char: c, text)
    return text


def paste_text(text: str) -> None:
    """
    Paste `text` into the focused field without permanently clobbering the
    user's clipboard. Flow:

      1. Snapshot whatever is in the clipboard right now.
      2. Put our transcript in the clipboard and synthesize ⌘V.
      3. Wait for the target app to consume the paste, then restore the
         original clipboard contents.

    This means after dictation finishes, ⌘V in any other app still pastes
    whatever the user had on their clipboard before dictating.
    """
    if not CGPreflightPostEventAccess():
        raise PermissionError("Grant Scribe Accessibility access for automatic paste")
    with _pasteboard_lock:
        pb = NSPasteboard.generalPasteboard()
        before = int(pb.changeCount())
        snapshot = _snapshot_pasteboard()
        if int(pb.changeCount()) != before:
            raise RuntimeError("Clipboard changed while preparing the paste")
        change = int(pb.clearContents())
        try:
            _set_clipboard_text(pb, text)
            time.sleep(0.03)
            if int(pb.changeCount()) != change:
                raise RuntimeError("Clipboard changed before the transcript could be pasted")
            post_cmd_v()
            time.sleep(0.25)
        finally:
            if int(pb.changeCount()) == change:
                _restore_pasteboard(snapshot)


def _redact_legacy_transcripts(path: Path) -> None:
    """Overwrite only legacy transcript records, preserving the live log inode and appends."""
    try:
        log = path.open("r+b")
    except FileNotFoundError:
        return
    with log:
        end = os.fstat(log.fileno()).st_size
        while log.tell() < end:
            offset = log.tell()
            line = log.readline(end - offset)
            if line.startswith(b"[voice-tokens] "):
                # Fixed-size positional writes leave concurrent stdout/stderr writers
                # and their offsets alone. repr() escaped newlines in the original.
                size = len(line.rstrip(b"\r\n"))
                marker = b"[redacted]"
                remaining = memoryview(marker.ljust(size))
                while remaining:
                    written = os.pwrite(log.fileno(), remaining, offset)
                    if not written:
                        raise OSError("Could not redact the dictation log")
                    offset += written
                    remaining = remaining[written:]


# ---------- Hotkey watcher (runs on a background thread) ------------------

# CGEvent modifier-flag masks
_FLAG_SHIFT   = 0x00020000
_FLAG_CONTROL = 0x00040000
_FLAG_OPTION  = 0x00080000  # Alternate / Option
_FLAG_COMMAND = 0x00100000
_FLAG_FN      = 0x00800000  # Secondary Fn / Globe

# Virtual keycodes for the modifier keys (left vs right are distinct).
#   Fn/Globe = 63, but Wispr Flow and macOS "Hold Globe to dictate" both
#   claim Fn, so we default to Right Option to avoid collisions.
HOTKEYS: dict[str, tuple[int, int, str]] = {
    # id          : (virtual_keycode, flag_mask, label)
    "right_option":  (61, _FLAG_OPTION,  "Right ⌥ Option"),
    "left_option":   (58, _FLAG_OPTION,  "Left ⌥ Option"),
    "right_command": (54, _FLAG_COMMAND, "Right ⌘ Command"),
    "right_shift":   (60, _FLAG_SHIFT,   "Right ⇧ Shift"),
    "right_control": (62, _FLAG_CONTROL, "Right ⌃ Control"),
    "fn":            (63, _FLAG_FN,      "Fn / 🌐 Globe"),
}
# Keycode -> (this side, either side), from IOKit's NX_DEVICE*KEYMASK.
_MODIFIER_SIDES = {
    61: (0x40, 0x60), 58: (0x20, 0x60), 54: (0x10, 0x18),
    60: (0x04, 0x06), 62: (0x2000, 0x2001),
}
DEFAULT_HOTKEY = "right_option"


def load_hotkey_id() -> str:
    # env var wins; else config.json; else default.
    hk = (os.environ.get("EDGETTS_HOTKEY") or "").strip().lower()
    if hk in HOTKEYS:
        return hk
    cfg = load_cfg()
    hk = str(cfg.get("hotkey", "")).strip().lower()
    if hk in HOTKEYS:
        return hk
    return DEFAULT_HOTKEY


def save_hotkey_id(hotkey_id: str) -> None:
    cfg = load_cfg()
    cfg["hotkey"] = hotkey_id
    save_cfg(cfg)


# Paste-last-transcript shortcut: ⌃⌘V (Control + Command + V).
# Letter keycodes below are Mac ANSI layout virtual keycodes.
_KEYCODE_V = 9
_KEYCODE_S = 1
_PASTE_LAST_MODS = _FLAG_CONTROL | _FLAG_COMMAND
_TTS_STOP_MODS = _FLAG_CONTROL
# Mask of modifiers we compare against, ignoring CapsLock and NumericPad bits.
_MOD_COMPARE_MASK = _FLAG_SHIFT | _FLAG_CONTROL | _FLAG_OPTION | _FLAG_COMMAND


class HotkeyWatcher:
    """
    Runs a CGEventTap on a background thread. Fires:
      • on press/release of the chosen push-to-talk modifier key
      • on keydown of ⌃⌘V (paste-last-transcript)
    """

    def __init__(self, hotkey_id: str, on_change, on_paste_last,
                 on_tts_stop=None,
                 on_tap_silent=None, on_tap_reenabled=None) -> None:
        self._on_change = on_change
        self._on_paste_last = on_paste_last
        self._on_tts_stop = on_tts_stop
        # Called on the main thread if the tap goes >N seconds without
        # seeing a single event (strong signal Input Monitoring is not
        # granted — CGEventTapCreate returns a handle but delivers nothing).
        self._on_tap_silent = on_tap_silent
        # Fired from the tap thread when macOS had disabled our tap and we
        # just re-armed it. Any push-to-talk recording in flight almost
        # certainly lost its key-release while the tap was dead, so the app
        # should recover to a clean idle state.
        self._on_tap_reenabled = on_tap_reenabled
        self._events_seen = 0
        self._thread: threading.Thread | None = None
        self._tap = None
        self._pressed = False
        self.set_hotkey(hotkey_id)

    def set_hotkey(self, hotkey_id: str) -> None:
        keycode, mask, label = HOTKEYS.get(hotkey_id, HOTKEYS[DEFAULT_HOTKEY])
        self.release()
        self._keycode = keycode
        self._mask = mask
        self._label = label
        self._pressed = False  # drop any stuck state

    def release(self) -> None:
        if self._pressed:
            self._pressed = False
            self._on_change(False)

    @property
    def label(self) -> str:
        return self._label

    def start(self) -> None:
        # A key released while asleep or while switching users may never
        # generate an up event in this session. End capture before leaving.
        center = NSWorkspace.sharedWorkspace().notificationCenter()
        self._session_observers = [
            center.addObserverForName_object_queue_usingBlock_(
                name, None, None, lambda _notice: self.release())
            for name in (NSWorkspaceWillSleepNotification,
                         NSWorkspaceSessionDidResignActiveNotification)
        ]
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _callback(self, proxy, event_type, event, refcon):  # noqa: ANN001
        self._events_seen += 1
        try:
            # macOS can disable the tap without tearing it down — typically
            # on callback timeout, heavy user input, sleep/wake, or fast
            # user switch. If we don't re-arm it here, NO further events
            # arrive and the hotkey stays silently dead until the app is
            # relaunched. This is the single biggest cause of "icon stuck
            # red, FN does nothing" in the wild.
            if event_type == kCGEventTapDisabledByTimeout or \
               event_type == kCGEventTapDisabledByUserInput:
                if self._tap is not None:
                    CGEventTapEnable(self._tap, True)
                was_pressed = self._pressed
                # The release event for any in-flight press was almost
                # certainly dropped while the tap was dead — forget the
                # press state so the next real press registers cleanly.
                self._pressed = False
                if was_pressed and self._on_tap_reenabled is not None:
                    try:
                        self._on_tap_reenabled()
                    except Exception as exc:
                        print(f"[hotkey] reenable cb: {exc}",
                              file=sys.stderr)
                return event

            if (self._pressed and event_type in (kCGEventFlagsChanged, kCGEventKeyDown)
                    and not (CGEventGetFlags(event) & self._mask)
                    and not CGEventSourceKeyState(kCGEventSourceStateHIDSystemState, self._keycode)):
                # A missed up can also happen without a tap-disable event. A
                # scripted paste supplies its own flags, so verify the real key
                # before treating an unrelated event as proof of release.
                self.release()

            if event_type == kCGEventFlagsChanged:
                kc = CGEventGetIntegerValueField(event, kCGKeyboardEventKeycode)
                if kc == self._keycode:
                    flags = CGEventGetFlags(event)
                    # The public modifier flag stays on while either side is held.
                    # Prefer the event-time side bits from IOLLEvent.h. Drivers
                    # that omit them fall back to the specific physical key.
                    side = _MODIFIER_SIDES.get(kc)
                    if side is None or not flags & self._mask:
                        pressed_now = bool(flags & self._mask)
                    elif flags & side[1]:
                        pressed_now = bool(flags & side[0])
                    else:
                        pressed_now = bool(CGEventSourceKeyState(
                            kCGEventSourceStateHIDSystemState, kc))
                    if pressed_now != self._pressed:
                        self._pressed = pressed_now
                        self._on_change(pressed_now)
            elif event_type == kCGEventKeyDown:
                kc = CGEventGetIntegerValueField(event, kCGKeyboardEventKeycode)
                mods = CGEventGetFlags(event) & _MOD_COMPARE_MASK
                if kc == _KEYCODE_V:
                    if mods == _PASTE_LAST_MODS:
                        self._on_paste_last()
                elif kc == _KEYCODE_S:
                    if mods == _TTS_STOP_MODS and self._on_tts_stop is not None:
                        self._on_tts_stop()
        except Exception as exc:
            print(f"[hotkey] cb error: {exc}", file=sys.stderr)
        return event

    def _run(self) -> None:
        mask = CGEventMaskBit(kCGEventFlagsChanged) | CGEventMaskBit(kCGEventKeyDown)
        tap = CGEventTapCreate(
            kCGSessionEventTap,
            kCGHeadInsertEventTap,
            1,  # kCGEventTapOptionListenOnly -> don't intercept, just observe
            mask,
            self._callback,
            None,
        )
        if not tap:
            print(
                "[hotkey] could not create event tap. "
                "Grant 'Input Monitoring' to this app in System Settings.",
                file=sys.stderr,
            )
            if self._on_tap_silent is not None:
                self._on_tap_silent(tap_failed=True)
            return
        self._tap = tap
        source = CFMachPortCreateRunLoopSource(None, tap, 0)
        CFRunLoopAddSource(CFRunLoopGetCurrent(), source, kCFRunLoopCommonModes)
        CGEventTapEnable(tap, True)

        # TCC silent-failure detector: if we receive zero events in 20s of
        # wall time, Input Monitoring is almost certainly not granted.
        # (Any normal typing/mouse modifier change generates events.)
        def _silence_check() -> None:
            time.sleep(20)
            if self._events_seen == 0 and self._on_tap_silent is not None:
                try:
                    self._on_tap_silent()
                except Exception as exc:
                    print(f"[hotkey] silence cb: {exc}", file=sys.stderr)
        threading.Thread(target=_silence_check, daemon=True).start()

        CFRunLoopRun()


class _MenuOpenWatcher(NSObject):
    """NSMenu delegate that calls `self.callback()` each time the menu opens."""

    def menuWillOpen_(self, _menu) -> None:  # noqa: N802 (Cocoa selector)
        cb = getattr(self, "callback", None)
        if cb is not None:
            cb()


# ---------- rumps app -----------------------------------------------------

@dataclass(eq=False)
class _Dictation:
    language: str
    released: threading.Event = field(default_factory=threading.Event)


class ScribeApp(rumps.App):
    IDLE_TITLE = "🎙"
    # Shown from the key press until the microphone has actually delivered
    # audio. Opening can take seconds (a cold CoreAudio device, a Bluetooth
    # headset switching profile), and anything said before 🔴 is not heard.
    OPENING_TITLE = "⏳"
    REC_TITLE = "🔴"
    BUSY_TITLE = "✎"

    def __init__(self) -> None:
        super().__init__(ScribeApp.IDLE_TITLE, quit_button=None)

        self._lang = load_stt_language("en")
        self._rec_lock = threading.Lock()
        self._held_clip: _Dictation | None = None
        self._latest_clip: _Dictation | None = None
        self._quitting = False
        self._captures = queue.Queue()
        self._deliveries = queue.Queue()
        # Capture may open slowly. Keep releases immediately observable and
        # serialize hardware access separately from ordered network delivery.
        threading.Thread(target=self._capture_loop, daemon=True).start()
        threading.Thread(target=self._delivery_loop, daemon=True).start()

        # Background retry of recordings saved when transcription failed.
        self._recover_lock = threading.Lock()
        self._recover_fails: dict[str, int] = {}
        self._recover_next: dict[str, float] = {}
        threading.Thread(target=self._auto_recover_loop, daemon=True).start()

        # Build the audio capture child now, while the user is nowhere near
        # the hotkey, so the first press doesn't pay for a Python start-up
        # plus Pa_Initialize.
        prewarm_recorder()

        # Back-to-back dictation space guard. We can't read the focused
        # field's caret without diving into the Accessibility API (and
        # AX reads are unreliable in Electron, Chrome, sandboxed apps).
        # So we track what Scribe itself last pasted: if the next paste
        # happens soon, into the same frontmost app, and the previous
        # paste ended on a non-space/non-opener char, we prepend a space.
        # Misses the "user typed/clicked between dictations" case, but
        # never inserts a wrong space when the user is clearly elsewhere.
        self._last_paste_tail: str | None = None
        self._last_paste_bundle: str | None = None
        self._last_paste_ts: float = 0.0

        # The TTS playback child we spawned (edge- or speechify-tts-stream).
        # Stop must never depend solely on edge-tts-stream's PID file: a
        # child that wedges before writing it (seen in the wild, stuck in
        # sys.stdin.read()) is invisible to `--stop` forever. Holding the
        # Popen lets the Stop button kill the process group directly.
        self._tts_proc: subprocess.Popen | None = None
        self._tts_lock = threading.RLock()

        self.current_voice = load_voice()
        self.tts_engine = load_tts_engine()
        self.speechify_voice = load_speechify_voice()
        # All menu-tweakable TTS params, persisted across relaunch.
        self.speechify_speed = load_speechify_speed()
        self.edge_rate = load_edge_rate()
        self.edge_pitch = load_edge_pitch()
        self.edge_volume = load_edge_volume()
        self.hotkey_id = load_hotkey_id()
        # Dictation input, by name ("" = system default). The names connected
        # right now are read in the background; None until the first read.
        self.input_device = load_input_device()
        self._input_names: list[str] | None = None
        self._listing_inputs = False

        # Per-language voice picking. The menu keeps no state of its own —
        # these registries let _refresh_voice_marks re-derive every check
        # mark from config after any pick.
        self.tts_autodetect = load_tts_autodetect()
        self._voice_items: dict[str, list] = {"edge": [], "speechify": []}
        self._autodetect_items: list[rumps.MenuItem] = []

        # Reconcile the helpers' settings.json with our config before the
        # first ⌃D can fire, so hotkey and menu always agree.
        try:
            sync_speak_settings()
        except (OSError, ValueError) as exc:
            detail = str(exc)
            callAfter(lambda: rumps.notification("Read-aloud settings unavailable", "", detail))

        self._build_menu()
        self._refresh_autodetect_marks()
        self._refresh_inputs()

        # Hotkey watcher on background thread. Handles both the push-to-talk
        # modifier and the global ⌃⌘V "paste last transcript" shortcut.
        self.hotkey = HotkeyWatcher(
            self.hotkey_id,
            on_change=self._on_fn_change,
            on_paste_last=self._on_paste_last_shortcut,
            on_tts_stop=self._on_stop_reading_shortcut,
            on_tap_silent=self._on_tap_silent,
            on_tap_reenabled=self._on_tap_reenabled,
        )
        self.hotkey.start()

    # -- menu construction ------------------------------------------------

    def _build_menu(self) -> None:
        # Status line at top (not clickable)
        hk_label = HOTKEYS[self.hotkey_id][2]
        self.status_item = rumps.MenuItem(f"Ready — hold {hk_label} to dictate")
        self.status_item.set_callback(None)

        # Dictation hotkey picker
        self.hotkey_menu = rumps.MenuItem("Dictation Hotkey")
        for hk_id, (_kc, _mask, label) in HOTKEYS.items():
            mi = rumps.MenuItem(label, callback=self._make_hotkey_cb(hk_id))
            if hk_id == self.hotkey_id:
                mi.state = 1
            self.hotkey_menu.add(mi)

        # TTS engine picker (Speechify vs Microsoft Edge): one per detected
        # language, plus the default for everything else. Persisted choices.
        self.engine_menu = self._build_engine_menu()

        # --- Speechify TTS: voice + every tunable, all in one submenu -----
        self.speechify_menu = rumps.MenuItem("Speechify TTS — tuning")
        #   Voice — one pick per language, plus the fallback default.
        self.speechify_voice_menu = self._build_voice_menu("speechify")
        self.speechify_menu.add(self.speechify_voice_menu)
        #   Speed
        self.speechify_menu.add(self._build_choice_menu(
            "Speed", SPEECHIFY_SPEED_PRESETS,
            lambda: self.speechify_speed, self._set_speechify_speed,
            fmt=lambda v: f"{float(v):g}×",
            custom={"title": "Speechify speed",
                    "message": "Playback speed multiplier (0.5 – 4.0).",
                    "parse": _parse_speed}))

        # --- Microsoft Edge TTS: voice + every tunable --------------------
        self.edge_menu = rumps.MenuItem("Microsoft Edge TTS — tuning")
        #   Voice — one pick per language, plus the fallback default.
        self.voice_menu = self._build_voice_menu("edge")
        self.edge_menu.add(self.voice_menu)
        #   Speed (rate)
        self.edge_menu.add(self._build_choice_menu(
            "Speed", EDGE_RATE_PRESETS,
            lambda: self.edge_rate, self._set_edge_rate,
            custom={"title": "Edge speed",
                    "message": "Rate as a percentage, e.g. +25% or -10%.",
                    "parse": _parse_percent}))
        #   Pitch
        self.edge_menu.add(self._build_choice_menu(
            "Pitch", EDGE_PITCH_PRESETS,
            lambda: self.edge_pitch, self._set_edge_pitch,
            custom={"title": "Edge pitch",
                    "message": "Pitch shift in Hz, e.g. +20Hz or -15Hz.",
                    "parse": _parse_hertz}))
        #   Volume
        self.edge_menu.add(self._build_choice_menu(
            "Volume", EDGE_VOLUME_PRESETS,
            lambda: self.edge_volume, self._set_edge_volume,
            custom={"title": "Edge volume",
                    "message": "Volume as a percentage, e.g. +50% or -25%.",
                    "parse": _parse_percent}))

        # Text-to-speech actions
        self.read_selected_item = rumps.MenuItem(
            "Read selected text  ⌃D",
            callback=self.on_read_selected_text,
        )
        self.read_copied_item = rumps.MenuItem(
            "Read copied text  ⌃X",
            callback=self.on_read_copied_text,
        )
        self.stop_reading_item = rumps.MenuItem(
            "Stop reading  ⌃S",
            callback=self.on_stop_reading,
        )

        # Test speak
        self.test_item = rumps.MenuItem("Test Voice", callback=self.on_test_voice)

        # Language for STT
        self.lang_menu = rumps.MenuItem("Dictation Language")
        for code, label in [
            ("en", "English"), ("fr", "French"), ("es", "Spanish"),
            ("de", "German"), ("it", "Italian"), ("auto", "Auto-detect"),
        ]:
            mi = rumps.MenuItem(label, callback=self._make_lang_cb(code))
            if code == self._lang:
                mi.state = 1
            self.lang_menu.add(mi)

        # Microphone picker. The choice is Scribe's own, so a Bluetooth
        # headset that macOS makes the default again on reconnect doesn't
        # take dictation with it. Re-read from the system each time it opens.
        self.mic_menu = rumps.MenuItem("Microphone")
        self._fill_mic_menu()
        self._mic_menu_watcher = _MenuOpenWatcher.alloc().init()
        self._mic_menu_watcher.callback = self._refresh_inputs
        self.mic_menu._menu.setDelegate_(self._mic_menu_watcher)

        # History submenu (the "Paste last transcript  ⌃⌘V" entry lives
        # inside this submenu — see _refresh_history_menu).
        self.history_menu = rumps.MenuItem("History")
        self._refresh_history_menu()

        # Permissions submenu — the three TCC panes Scribe needs. When
        # something breaks (paste silently drops, hotkey stops firing) the
        # user's first stop is this menu, and one click opens the exact
        # pane that matters. Keeping entries separate (instead of one
        # "Open Permissions…" button) because Input Monitoring and
        # Accessibility failures look different from the outside.
        self.perms_item = rumps.MenuItem("Permissions")
        self.perms_item.add(rumps.MenuItem(
            "Input Monitoring (hotkey)",
            callback=self._make_perm_cb("Privacy_ListenEvent"),
        ))
        self.perms_item.add(rumps.MenuItem(
            "Accessibility (paste)",
            callback=self._make_perm_cb("Privacy_Accessibility"),
        ))
        self.perms_item.add(rumps.MenuItem(
            "Microphone",
            callback=self._make_perm_cb("Privacy_Microphone"),
        ))

        # Key status
        self.set_key_item = rumps.MenuItem("Set Groq API key…", callback=self.on_set_key)
        self.set_speechify_key_item = rumps.MenuItem(
            "Set Speechify API key…", callback=self.on_set_speechify_key
        )

        self.menu = [
            self.status_item,
            None,
            self.engine_menu,
            self.speechify_menu,
            self.edge_menu,
            self.read_selected_item,
            self.read_copied_item,
            self.stop_reading_item,
            self.test_item,
            None,
            self.hotkey_menu,
            self.lang_menu,
            self.mic_menu,
            self.history_menu,
            None,
            self.perms_item,
            self.set_key_item,
            self.set_speechify_key_item,
            None,
            rumps.MenuItem("Quit Scribe", callback=self._quit),
        ]

    def _refresh_history_menu(self) -> None:
        # Rebuild the submenu from the current jsonl file.
        # Skip .clear() if the submenu hasn't been attached to a parent yet
        # (rumps sets the underlying NSMenu only after attachment).
        try:
            if getattr(self.history_menu, "_menu", None) is not None:
                self.history_menu.clear()
            else:
                # Initial build: drop existing keys via rumps public API if any.
                for k in list(self.history_menu.keys()):
                    del self.history_menu[k]
        except Exception:
            pass
        rows = load_history(limit=30)
        if not rows:
            empty = rumps.MenuItem("(empty — nothing dictated yet)")
            empty.set_callback(None)
            self.history_menu.add(empty)
        else:
            for row in rows:
                text = row["text"]
                preview = text if len(text) <= 60 else text[:57] + "…"
                title = f"⧉  {preview}"
                mi = rumps.MenuItem(title, callback=self._make_copy_cb(text))
                self.history_menu.add(mi)
        self.history_menu.add(None)
        self.history_menu.add(rumps.MenuItem(
            "Paste last transcript  ⌃⌘V",
            callback=self.on_paste_last_menu,
        ))
        self.history_menu.add(rumps.MenuItem("Copy last", callback=self.on_copy_last))
        self.history_menu.add(
            rumps.MenuItem("Open history file", callback=self.on_open_history_file)
        )
        self.history_menu.add(rumps.MenuItem(
            "Recover failed recordings", callback=self.on_recover_unsent
        ))
        self.history_menu.add(
            rumps.MenuItem("Clear history", callback=self.on_clear_history)
        )

    # -- callbacks --------------------------------------------------------

    # -- voice pickers (per detected language, per engine) ----------------
    # Both engines share this builder so the two menus behave identically:
    # one checkable voice per language, plus a Default group used whenever
    # the language is unmapped or auto-detect is off/unsure.

    def _voice_groups(self, engine: str) -> list[tuple[str, str, list]]:
        """(submenu title, language code, [(label, voice_id), ...]) per group."""
        if engine == "speechify":
            return [(title, lang, list(voices))
                    for title, lang, voices in SPEECHIFY_VOICES
                    if lang in TTS_LANGS and voices]
        # Edge voices are locale-bound: keep the existing English (US/UK/AU),
        # French, … grouping and derive each group's language from its voices.
        groups = []
        for title, voices in VOICES.items():
            if not voices:
                continue
            lang = lang_of_voice(voices[0][1])
            if lang in TTS_LANGS:
                groups.append((title, lang, list(voices)))
        return groups

    def _all_voices(self, engine: str) -> list[tuple[str, str]]:
        if engine == "speechify":
            return [v for _title, _lang, voices in SPEECHIFY_VOICES
                    for v in voices]
        return [v for voices in VOICES.values() for v in voices]

    def _build_voice_menu(self, engine: str) -> rumps.MenuItem:
        menu = rumps.MenuItem("Voice")

        # The feature's off-switch. Unchecked, Scribe speaks everything with
        # the Default voice below — its behaviour before auto-detect existed.
        auto = rumps.MenuItem("Auto-detect language",
                              callback=self._toggle_autodetect)
        auto.state = 1 if self.tts_autodetect else 0
        menu.add(auto)
        self._autodetect_items.append(auto)
        menu.add(None)

        for title, lang, voices in self._voice_groups(engine):
            sub = rumps.MenuItem(title)
            for label, voice_id in voices:
                item = rumps.MenuItem(
                    label,
                    callback=self._make_lang_voice_cb(engine, lang, voice_id),
                )
                sub.add(item)
                # (language, voice, item) drives every check mark from config
                # in _refresh_voice_marks — no state is kept in the menu.
                self._voice_items[engine].append((lang, voice_id, item))
            menu.add(sub)

        menu.add(None)
        default_sub = rumps.MenuItem("Default — when language is unclear")
        for label, voice_id in self._all_voices(engine):
            item = rumps.MenuItem(
                label,
                callback=self._make_default_voice_cb(engine, voice_id),
            )
            default_sub.add(item)
            self._voice_items[engine].append((None, voice_id, item))
        menu.add(default_sub)

        self._refresh_voice_marks(engine)
        return menu

    def _refresh_voice_marks(self, engine: str) -> None:
        """Re-derive every check mark from the saved config.

        Marks the voice each language will *actually* be spoken with, not
        merely the one explicitly picked — so a language left alone still
        shows its default rather than looking unset.

        Rebuilding all of them (rather than moving one) is what keeps the
        three English Edge submenus consistent: they share the single 'en'
        slot, so picking William in English (AU) must clear Ava in
        English (US).
        """
        default = (self.speechify_voice if engine == "speechify"
                   else self.current_voice)
        for lang, voice_id, item in self._voice_items[engine]:
            if lang is None:
                item.state = 1 if voice_id == default else 0
            else:
                item.state = 1 if effective_tts_voice(engine, lang) == voice_id else 0

    def _refresh_autodetect_marks(self) -> None:
        for item in self._autodetect_items:
            item.state = 1 if self.tts_autodetect else 0

    def _toggle_autodetect(self, _sender: rumps.MenuItem) -> None:
        self.tts_autodetect = not self.tts_autodetect
        save_tts_autodetect(self.tts_autodetect)
        self._refresh_autodetect_marks()
        rumps.notification(
            "TTS language auto-detect",
            "On — each language uses its own voice" if self.tts_autodetect
            else "Off — always the default voice",
            "",
        )

    def _make_lang_voice_cb(self, engine: str, lang: str, voice_id: str):
        def cb(_sender: rumps.MenuItem) -> None:
            if engine == "speechify":
                save_speechify_voice_for_lang(lang, voice_id)
            else:
                save_edge_voice_for_lang(lang, voice_id)
            self._refresh_voice_marks(engine)
            label = "Speechify" if engine == "speechify" else "Edge"
            rumps.notification(
                f"{label} voice — {TTS_LANG_LABELS.get(lang, lang)}",
                voice_id, "",
            )
        return cb

    def _make_default_voice_cb(self, engine: str, voice_id: str):
        def cb(_sender: rumps.MenuItem) -> None:
            if engine == "speechify":
                self.speechify_voice = voice_id
                save_speechify_voice(voice_id)
            else:
                self.current_voice = voice_id
                save_voice(voice_id)
            self._refresh_voice_marks(engine)
            label = "Speechify" if engine == "speechify" else "Edge"
            rumps.notification(f"{label} default voice", voice_id, "")
        return cb

    # -- engine picker (per detected language, plus the default) ----------

    def _build_engine_menu(self) -> rumps.MenuItem:
        menu = rumps.MenuItem("TTS Engine")
        # (language or None for the default, engine, item): every check mark
        # is re-derived from config in _refresh_engine_marks.
        self._engine_items: list = []
        rows = [(lang, TTS_LANG_LABELS.get(lang, lang)) for lang in TTS_LANGS]
        rows.append((None, "Default — other or unclear language"))
        for lang, title in rows:
            if lang is None and len(rows) > 1:
                menu.add(None)
            sub = rumps.MenuItem(title)
            for eng_id, eng_label in _TTS_ENGINE_CHOICES:
                item = rumps.MenuItem(
                    eng_label, callback=self._make_engine_cb(lang, eng_id))
                sub.add(item)
                self._engine_items.append((lang, eng_id, item))
            menu.add(sub)
        self._refresh_engine_marks()
        return menu

    def _refresh_engine_marks(self) -> None:
        """Mark the engine each language will actually be read with: a
        language never given its own engine shows the default one."""
        for lang, eng_id, item in self._engine_items:
            item.state = 1 if effective_tts_engine(lang) == eng_id else 0

    def _make_engine_cb(self, lang: str | None, engine_id: str):
        def cb(_sender: rumps.MenuItem) -> None:
            if lang is None:
                self.tts_engine = engine_id
                save_tts_engine(engine_id)
            else:
                save_tts_engine_for_lang(lang, engine_id)
            self._refresh_engine_marks()
            where = TTS_LANG_LABELS.get(lang, lang) if lang else "default"
            rumps.notification(
                f"TTS engine — {where}",
                _TTS_ENGINE_NAMES.get(engine_id, engine_id), "")
        return cb

    # -- generic "pick a value" submenu builder ---------------------------
    # Used for every numeric/enum TTS parameter. Shows a live "now: X" header,
    # one checkable item per preset, and an optional "Custom…" entry that pops
    # a text box for an exact value. on_pick(value) persists + applies it.
    def _build_choice_menu(self, title, options, get_current, on_pick,
                           *, fmt=str, custom=None):
        menu = rumps.MenuItem(title)
        header = rumps.MenuItem(f"  now: {fmt(get_current())}")
        header.set_callback(None)
        menu.add(header)
        menu.add(None)

        items: list[tuple[object, rumps.MenuItem]] = []
        cur = get_current()

        def refresh(new_val):
            header.title = f"  now: {fmt(new_val)}"
            for val, it in items:
                it.state = 1 if str(val) == str(new_val) else 0

        def make_cb(value):
            def cb(_sender):
                on_pick(value)
                refresh(value)
            return cb

        for label, value in options:
            it = rumps.MenuItem(label, callback=make_cb(value))
            if str(value) == str(cur):
                it.state = 1
            menu.add(it)
            items.append((value, it))

        if custom:
            menu.add(None)

            def custom_cb(_sender):
                with _foreground_app():
                    win = rumps.Window(
                        title=custom["title"],
                        message=custom["message"],
                        default_text=str(get_current()),
                        ok="Save", cancel="Cancel",
                        dimensions=(220, 24),
                    )
                    resp = win.run()
                if not resp.clicked:
                    return
                value = custom["parse"](resp.text)
                if value is None:
                    rumps.notification(custom["title"], "Invalid value",
                                       resp.text.strip())
                    return
                on_pick(value)
                refresh(value)

            menu.add(rumps.MenuItem("Custom…", callback=custom_cb))
        return menu

    # -- setters: persist + apply, shared by presets and Custom… ----------
    def _set_speechify_speed(self, speed: float) -> None:
        self.speechify_speed = float(speed)
        save_speechify_speed(speed)
        rumps.notification("Speechify speed", f"{float(speed):g}×", "")

    def _set_edge_rate(self, rate: str) -> None:
        self.edge_rate = rate
        save_edge_prosody(rate=rate)
        rumps.notification("Edge speed", rate, "")

    def _set_edge_pitch(self, pitch: str) -> None:
        self.edge_pitch = pitch
        save_edge_prosody(pitch=pitch)
        rumps.notification("Edge pitch", pitch, "")

    def _set_edge_volume(self, volume: str) -> None:
        self.edge_volume = volume
        save_edge_prosody(volume=volume)
        rumps.notification("Edge volume", volume, "")

    def _make_lang_cb(self, code: str):
        def cb(sender: rumps.MenuItem) -> None:
            for item in self.lang_menu.values():
                item.state = 0
            sender.state = 1
            self._lang = code
            save_stt_language(code)
        return cb

    def _fill_mic_menu(self) -> None:
        if getattr(self.mic_menu, "_menu", None) is not None:
            self.mic_menu.clear()
        default = rumps.MenuItem("System default (follows macOS)",
                                 callback=self._make_mic_cb(""))
        default.state = int(not self.input_device)
        self.mic_menu.add(default)
        self.mic_menu.add(None)
        connected = self._input_names
        names = list(connected or [])
        if self.input_device and self.input_device not in names:
            names.append(self.input_device)
        for name in names:
            title = name
            if connected is not None and name not in connected:
                title = f"{name} — not connected, using the default"
            mi = rumps.MenuItem(title, callback=self._make_mic_cb(name))
            mi.state = int(name == self.input_device)
            self.mic_menu.add(mi)

    def _make_mic_cb(self, name: str):
        def cb(_sender: rumps.MenuItem) -> None:
            self.input_device = name
            save_input_device(name)
            self._fill_mic_menu()
        return cb

    def _refresh_inputs(self) -> None:
        # Listing starts a process and talks to CoreAudio: never on the main
        # thread. The menu is only rebuilt when the list actually changed.
        if self._listing_inputs:
            return
        self._listing_inputs = True

        def work() -> None:
            try:
                names = list_input_devices()
            finally:
                self._listing_inputs = False
            if names is None or names == self._input_names:
                return

            def ui() -> None:
                self._input_names = names
                self._fill_mic_menu()
            callAfter(ui)
        threading.Thread(target=work, daemon=True).start()

    def _make_copy_cb(self, text: str):
        def cb(_sender: rumps.MenuItem) -> None:
            _copy_with_notice(text, "Copied", text[:90])
        return cb

    def _make_hotkey_cb(self, hotkey_id: str):
        def cb(sender: rumps.MenuItem) -> None:
            for item in self.hotkey_menu.values():
                item.state = 0
            sender.state = 1
            self.hotkey_id = hotkey_id
            save_hotkey_id(hotkey_id)
            self.hotkey.set_hotkey(hotkey_id)
            label = HOTKEYS[hotkey_id][2]
            self.status_item.title = f"Ready — hold {label} to dictate"
            rumps.notification("Dictation hotkey", "", f"Hold {label} to record.")
        return cb

    def on_copy_last(self, _sender) -> None:
        rows = load_history(limit=1)
        if not rows:
            rumps.notification("History empty", "", "")
            return
        _copy_with_notice(rows[0]["text"], "Copied last", rows[0]["text"][:90])

    def on_paste_last_menu(self, _sender) -> None:
        """Menu-click equivalent of ⌃⌘V. Runs on the main thread already."""
        rows = load_history(limit=1)
        if not rows:
            rumps.notification("Nothing to paste", "", "History is empty.")
            return
        # Menu focus prevents reliable delivery to the previous field.
        _copy_with_notice(rows[0]["text"], "Copied to clipboard",
                          "⌘V to paste it wherever you want.")

    def _on_paste_last_shortcut(self) -> None:
        """
        ⌃⌘V global shortcut: paste the last transcript into the focused
        field while preserving the user's clipboard.

        Called from the event-tap callback thread. paste_text() sleeps
        ~280ms in total (clipboard settle + post-paste wait) — long
        enough to risk tripping macOS's callback-timeout watchdog, which
        would disable the tap and kill the hotkey until relaunch. So we
        dispatch the actual work to a background thread and return from
        the callback immediately.
        """
        threading.Thread(target=self._do_paste_last, daemon=True).start()

    def _do_paste_last(self) -> None:
        rows = load_history(limit=1)
        if not rows:
            callAfter(lambda: rumps.notification(
                "Nothing to paste", "", "History is empty."
            ))
            return
        # Small delay so the user's ⌃⌘V keyup is fully processed before we
        # synthesize ⌘V — otherwise the modifier state can bleed through.
        time.sleep(0.05)
        try:
            paste_text(rows[0]["text"])
        except Exception as exc:
            callAfter(rumps.notification, "Could not paste last transcript", "", str(exc))

    def on_open_history_file(self, _sender) -> None:
        if not HISTORY_FILE.exists():
            HISTORY_FILE.touch()
        subprocess.run(["open", str(HISTORY_FILE)])

    def on_recover_unsent(self, _sender) -> None:
        """Transcribe recordings saved after a failed upload, into History."""
        files = list_unsent_recordings()
        if not files:
            rumps.notification("Nothing to recover", "",
                               "No failed recordings are waiting.")
            return
        if not groq_api_key():
            rumps.notification("Groq key missing", "",
                               "Set the Groq API key in the menu first.")
            return
        if not self._recover_lock.acquire(blocking=False):
            rumps.notification("Recovery already running", "", "")
            return
        rumps.notification("Recovering recordings", "",
                           f"Transcribing {len(files)} saved recording(s)…")
        threading.Thread(target=self._recover_unsent, args=(files, False),
                         daemon=True).start()

    # Saved recordings (network was down) are retried in the background:
    # every 2 minutes at first, backing off to every 30 minutes per file.
    _AUTO_RECOVER_TICK = 120
    _AUTO_RECOVER_MAX_WAIT = 1800

    def _auto_recover_loop(self) -> None:
        while True:
            time.sleep(self._AUTO_RECOVER_TICK)
            try:
                if self._held_clip is not None or not groq_api_key():
                    continue
                now = time.monotonic()
                files = [f for f in list_unsent_recordings()
                         if self._recover_next.get(f.name, 0) <= now]
                if files and self._recover_lock.acquire(blocking=False):
                    self._recover_unsent(files, True)
            except Exception as exc:
                print(f"[recover] auto: {exc}", file=sys.stderr)

    def _recover_unsent(self, files, auto: bool) -> None:
        """Caller holds self._recover_lock; released here."""
        done, empty, failed = 0, 0, []
        default_lang = None if self._lang == "auto" else self._lang
        try:
            for path in files:
                try:
                    lang = unsent_language(path, default_lang)
                    text = _apply_voice_tokens(
                        transcribe_unsent(path, lang)).strip()
                    has_speech = bool(text) and not is_garbage(text)
                    if has_speech:
                        append_history(text, wav_duration_ms(path.read_bytes()),
                                       unsent_recorded_at(path), recording_id=path.stem)
                    mark_recovered(path)
                    if has_speech:
                        done += 1
                    else:
                        empty += 1
                    self._recover_fails.pop(path.name, None)
                    self._recover_next.pop(path.name, None)
                except Exception as exc:
                    print(f"[recover] {path.name}: {exc}", file=sys.stderr)
                    failed.append(path.name)
                    n = self._recover_fails.get(path.name, 0) + 1
                    self._recover_fails[path.name] = n
                    wait = min(self._AUTO_RECOVER_TICK * 2 ** (n - 1),
                               self._AUTO_RECOVER_MAX_WAIT)
                    self._recover_next[path.name] = time.monotonic() + wait
        finally:
            self._recover_lock.release()
        if auto and not (done or empty):
            return   # still offline: stay quiet, try again later
        msg = f"{done} recording(s) transcribed into History."
        if empty:
            msg += f" {empty} contained no recognized speech."
        if failed:
            msg += f" {len(failed)} still failing, will retry."
        title = "Recovery finished"

        def ui() -> None:
            self._refresh_history_menu()
            rumps.notification(title, "", msg)
        callAfter(ui)

    def on_clear_history(self, _sender) -> None:
        with _foreground_app():
            resp = rumps.alert(
                title="Clear dictation history?",
                message="This will delete every saved transcript.",
                ok="Clear", cancel="Cancel",
            )
        if resp == 1:
            try:
                clear_history()
                _redact_legacy_transcripts(APP_DIR / "menubar.log")
            except OSError as exc:
                rumps.notification("Could not finish clearing history", "", str(exc))
            self._refresh_history_menu()

    def _make_perm_cb(self, pane: str):
        """Each permissions submenu entry opens one specific TCC pane."""
        url = f"x-apple.systempreferences:com.apple.preference.security?{pane}"
        def cb(_sender: rumps.MenuItem) -> None:
            subprocess.run(["open", url])
        return cb

    def _on_tap_reenabled(self) -> None:
        # Finish the captured audio even if a disabled tap missed the release.
        self._on_fn_change(False)

    def _on_tap_silent(self, tap_failed=False) -> None:
        """
        Called from the tap thread after 20s of silence.

        Two things can cause 20s of silence:
          (a) Input Monitoring is genuinely not granted — the tap returns
              a handle but delivers zero events.
          (b) The user simply hasn't touched the keyboard since Scribe
              started. This is the norm at login: the LaunchAgent
              auto-starts Scribe and the user's hands are off the keys
              for the first minute while the desktop settles. This used
              to pop open System Settings on every boot — false positive.

        Before hijacking focus, confirm permission is actually denied
        via IOHIDCheckAccess. If granted, stay silent: the tap will
        wake up the instant the user types.
        """
        # Guard against the cold-boot false positive.
        # kIOHIDRequestTypeListenEvent = 1, kIOHIDAccessTypeGranted = 0.
        try:
            from Quartz import (
                IOHIDCheckAccess,
                kIOHIDRequestTypeListenEvent,
            )
            if IOHIDCheckAccess(kIOHIDRequestTypeListenEvent) == 0:
                if tap_failed:
                    callAfter(setattr, self.status_item, "title", "Keyboard listener unavailable — reopen Scribe")
                return
        except Exception:
            # If the API isn't importable on this macOS/pyobjc version,
            # fall back to just flagging it in the menubar — still
            # don't auto-open Settings, since the false positive is
            # worse than a missed warning (the user can see the ⚠
            # title and click the permissions menu manually).
            def _flag_only() -> None:
                self.status_item.title = "⚠ Grant Input Monitoring to Scribe"
            callAfter(_flag_only)
            return

        def _ui() -> None:
            hk_label = HOTKEYS[self.hotkey_id][2]
            self.status_item.title = "⚠ Grant Input Monitoring to Scribe"
            rumps.notification(
                "Scribe needs Input Monitoring",
                "Hotkey won't work until granted",
                f"System Settings → Privacy & Security → Input Monitoring. "
                f"Add Scribe, then dictation ({hk_label}) and ⌃⌘V will work.",
            )
            subprocess.run([
                "open",
                "x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent",
            ])
        callAfter(_ui)

    def on_set_key(self, _sender) -> None:
        # Under LSUIElement, we have to briefly activate the app for the
        # modal dialog to take focus — otherwise the user sees grayed-out
        # menus and can't dismiss the invisible modal.
        with _foreground_app():
            win = rumps.Window(
                title="Groq API key",
                message="Paste your Groq API key (used for Whisper STT).",
                default_text=groq_api_key(),
                ok="Save", cancel="Cancel",
                dimensions=(360, 24),
            )
            resp = win.run()
        if resp.clicked:
            new_key = resp.text.strip()
            save_groq_key_to_dotenv(new_key)
            os.environ["GROQ_API_KEY"] = new_key
            rumps.notification("Groq key saved", "", f"Written to {DOTENV_FILE}")

    def on_set_speechify_key(self, _sender) -> None:
        # Masked-ish entry: show only a hint of any existing key, never the
        # whole secret, in the prefilled field.
        existing = speechify_api_key()
        hint = (existing[:7] + "…" + existing[-4:]) if len(existing) > 12 else existing
        with _foreground_app():
            win = rumps.Window(
                title="Speechify API key",
                message="Paste your Speechify API key (used for natural TTS). "
                        f"Current: {hint or 'none'}",
                default_text="",
                ok="Save", cancel="Cancel",
                dimensions=(360, 24),
            )
            resp = win.run()
        if resp.clicked:
            new_key = resp.text.strip()
            if new_key:
                save_speechify_key(new_key)
                rumps.notification("Speechify key saved", "", "Stored securely (not in git).")

    def on_read_selected_text(self, _sender) -> None:
        threading.Thread(target=self._read_selected_text, daemon=True).start()

    def on_read_copied_text(self, _sender) -> None:
        threading.Thread(target=self._read_copied_text, daemon=True).start()

    def on_stop_reading(self, _sender) -> None:
        self._stop_reading()

    def _on_stop_reading_shortcut(self) -> None:
        threading.Thread(target=self._stop_reading, daemon=True).start()

    def _read_selected_text(self) -> None:
        if not CGPreflightPostEventAccess():
            callAfter(rumps.notification, "Cannot copy the selection", "",
                      "Grant Scribe Accessibility access to read selected text.")
            return
        text = ""
        with _pasteboard_lock:
            pb = NSPasteboard.generalPasteboard()
            before_change = int(pb.changeCount())
            snapshot = _snapshot_pasteboard()
            if int(pb.changeCount()) != before_change:
                callAfter(rumps.notification, "Could not copy the selection", "",
                          "The clipboard changed while Scribe prepared to copy.")
                return
            copied_change = None
            post_cmd_c()
            try:
                deadline = time.monotonic() + _COPY_WAIT_S
                while time.monotonic() < deadline:
                    change = int(pb.changeCount())
                    if change != before_change:
                        if copied_change is not None and change != copied_change:
                            break  # another copy superseded this selection
                        copied_change = change
                        text = _pasteboard_text().strip()
                        if text:
                            break
                    time.sleep(0.01)
            finally:
                # No change means the active app ignored Copy. A non-text
                # selection can still claim the board and needs restoring.
                if copied_change is not None and int(pb.changeCount()) == copied_change:
                    _restore_pasteboard(snapshot)
        if not text:
            callAfter(lambda: rumps.notification(
                "No selected text", "", "Select text first, then choose Read selected text."
            ))
            return
        self._speak_text(text)

    def _read_copied_text(self) -> None:
        text = _pasteboard_text().strip()
        if not text:
            callAfter(lambda: rumps.notification(
                "Clipboard empty", "", "Copy text first, then choose Read copied text."
            ))
            return
        self._speak_text(text)

    def _speak_text(self, text: str) -> None:
        # Pick the backend from the language of the text itself: the engine
        # chosen for that language, else the default one (also when
        # auto-detect is off or the detector is unsure). If Speechify is
        # picked but the key is missing, Edge reads instead, so Read aloud
        # still works.
        engine, lang = resolve_tts_engine(text)
        use_speechify = engine == "speechify"
        if use_speechify and not speechify_api_key():
            callAfter(lambda: rumps.notification(
                "Speechify key missing", "Falling back to Edge voice",
                "Set it via 'Set Speechify API key…'.",
            ))
            use_speechify = False

        helper = SPEECHIFY_TTS_STREAM if use_speechify else EDGE_TTS_STREAM
        if not helper.exists():
            callAfter(lambda: rumps.notification(
                "Read aloud unavailable", "", f"Missing {helper}"
            ))
            return

        # The voice follows the same language: the user's pick for it, then
        # the language's own voice, then the engine's default voice.
        engine = "speechify" if use_speechify else "edge"
        voice = effective_tts_voice(engine, lang)
        if lang:
            print(f"[tts] detected {lang} → {engine} · {voice}", file=sys.stderr)

        # Child inherits our env; for Speechify pass the key + chosen voice so
        # the helper needs no extra lookup. The voice also lives in
        # settings.json as a fallback for standalone use.
        env = os.environ.copy()
        cmd = [str(helper), "--stdin", "--voice", voice]
        if use_speechify:
            key = speechify_api_key()
            if key:
                env["SPEECHIFY_API_KEY"] = key
            cmd += ["--speed", str(self.speechify_speed)]

        # Replace any playback we already own before starting a new one.
        proc = None
        try:
            # start_new_session: the child is its own session/group leader
            # from birth, so Stop can killpg(child.pid) at any moment —
            # including the window before the helper registers itself —
            # without ever touching Scribe's own process group.
            with self._tts_lock:
                self._kill_tts_proc()
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                    env=env,
                )
                self._tts_proc = proc
            # Drains stderr (so the pipe can never fill and wedge the child)
            # and reports a helper that failed on its own.
            threading.Thread(
                target=self._watch_tts_proc, args=(proc, engine), daemon=True
            ).start()
            try:
                if proc.stdin is not None:
                    # errors="replace": clipboard text can carry lone
                    # surrogates; a strict-encode crash here used to leave
                    # stdin open and the child wedged in read() forever.
                    proc.stdin.write(text.encode("utf-8", errors="replace"))
            finally:
                # The child blocks on stdin EOF — close no matter what.
                try:
                    if proc.stdin is not None:
                        proc.stdin.close()
                except Exception:
                    pass
        except Exception as exc:
            msg = str(exc)[:160]
            print(f"[tts] start failed: {exc}", file=sys.stderr)
            with self._tts_lock:
                if proc is not None and proc is self._tts_proc:
                    self._kill_tts_proc()
            callAfter(lambda: rumps.notification(
                "Read aloud failed", "", msg
            ))

    def _watch_tts_proc(self, proc: subprocess.Popen, engine: str) -> None:
        """Tell the user why a read-aloud produced no sound.

        The helpers fall back on their own (Speechify → Edge → the Mac's voice)
        and exit 1 only when nothing could read the text. A Stop — ours or
        another helper's — kills them by signal, which shows up as a negative
        returncode and must stay quiet.
        """
        try:
            err = proc.stderr.read() if proc.stderr is not None else b""
        except Exception:
            err = b""
        code = proc.wait()
        name = _TTS_ENGINE_NAMES.get(engine, engine)
        if code == 0:
            # Spoke, but maybe through a fallback (Edge, the Mac's voice):
            # the helpers have notified the user, keep the cause in the log.
            for line in _RE_TTS_HELPER_ERROR.findall(err.decode("utf-8", "replace")):
                print(f"[tts] {name} fell back: {line.strip()[:200]}",
                      file=sys.stderr)
            return
        if code < 0:
            return
        reason = _tts_failure_reason(err.decode("utf-8", "replace"), code)
        print(f"[tts] {name} failed: {reason}", file=sys.stderr)
        callAfter(lambda: rumps.notification("Read aloud failed", name, reason))

    def _kill_tts_proc(self) -> bool:
        """Kill the playback child we spawned, hard. Safe to call anytime.
        True when there was one to kill."""
        with self._tts_lock:
            proc = self._tts_proc
            if proc is None or proc.poll() is not None:
                self._tts_proc = None
                return False
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=0.5)
            except ProcessLookupError:
                self._tts_proc = None
                return False
            self._tts_proc = None
            return True

    def _stop_reading(self) -> None:
        try:
            with self._tts_lock:
                stopped = self._kill_tts_proc()
                if TTS_PID_FILE.exists():
                    # Use this version's ownership verifier even if an older
                    # helper is still installed in the user's bin directory.
                    helper = APP_DIR / "bin" / "edge-tts-stream"
                    result = subprocess.run([str(helper), "--stop"], capture_output=True,
                                            timeout=5, check=True)
                    stopped = stopped or result.stdout.strip() == b"stopped"
        except (OSError, subprocess.SubprocessError) as exc:
            callAfter(rumps.notification, "Could not stop reading", "", str(exc))
            return
        if stopped:
            callAfter(rumps.notification, "Reading stopped", "", "")

    def on_test_voice(self, _sender) -> None:
        threading.Thread(target=self._speak_test, daemon=True).start()

    def _speak_test(self) -> None:
        # Route the sample through the normal speak path so the test exercises
        # the exact helper that Read aloud uses — including the Edge helper's
        # self-upgrade when Microsoft changes its protocol. The sample is
        # English, so resolve it the same way Read aloud would: the test then
        # previews the voice English actually speaks with, not whatever
        # happens to be the default.
        sample = "Notice how warm and natural this sounds."
        engine, lang = resolve_tts_engine(sample)
        if engine == "speechify" and speechify_api_key():
            voice = effective_tts_voice("speechify", lang)
            self._speak_text(f"This is {speechify_voice_name(voice)}. {sample}")
            return
        voice = effective_tts_voice("edge", lang)
        name = voice.split("-")[-1].replace("Neural", "")
        self._speak_text(f"This is {name}. {sample}")

    def _quit(self, _sender) -> None:
        with self._rec_lock:
            if self._quitting:
                return
            self._quitting = True
            if self._held_clip is not None:
                self._held_clip.released.set()
                self._held_clip = None
        self.status_item.title = "Finishing dictations before quitting…"

        def finish():
            self._captures.join()
            self._deliveries.join()
            try:
                self._kill_tts_proc()
            finally:
                callAfter(rumps.quit_application)
        threading.Thread(target=finish, daemon=True).start()

    def _on_fn_change(self, pressed: bool) -> None:
        # The event tap never opens a device or waits on a network request.
        with self._rec_lock:
            if self._quitting:
                return
            if pressed:
                if self._held_clip is not None:
                    return
                clip = _Dictation(self._lang)
                self._held_clip = self._latest_clip = clip
                self._show_clip(clip, self.OPENING_TITLE, "Opening mic… start speaking at 🔴")
                self._captures.put(clip)
            elif self._held_clip is not None:
                self._held_clip.released.set()
                self._held_clip = None

    def _show_clip(self, clip: _Dictation, icon: str, status: str) -> None:
        def ui():
            if clip is self._latest_clip and not self._quitting:
                self.title = icon
                self.status_item.title = status
        callAfter(ui)

    def _capture_loop(self) -> None:
        while True:
            clip = self._captures.get()
            try:
                self._capture(clip)
            except Exception as exc:
                detail = str(exc)
                print(f"[rec] {detail}", file=sys.stderr)
                self._show_clip(clip, self.IDLE_TITLE, "Microphone error")
                callAfter(rumps.notification, "Microphone error", "", detail)
            finally:
                self._captures.task_done()

    def _capture(self, clip: _Dictation) -> None:
        if clip.released.is_set():
            self._show_clip(clip, self.IDLE_TITLE, "Released before the microphone was ready")
            return
        rec = Recorder()
        rec.start()  # the shared capture service bounds open/stop times
        ready_while_held = not clip.released.is_set()
        try:
            if ready_while_held:
                label = HOTKEYS[self.hotkey_id][2]
                self._show_clip(clip, self.REC_TITLE, f"Listening… release {label} to paste")
                clip.released.wait()
                self._show_clip(clip, self.BUSY_TITLE, "Transcribing…")
        finally:
            # Always release the device, even if the UI failed. During a cold
            # open the child can capture buffers after the key is already up.
            wav, duration = rec.stop()
        if ready_while_held:
            self._deliveries.put((clip, rec, wav, duration))
        else:
            self._show_clip(clip, self.IDLE_TITLE, "Released before the microphone was ready")
        prewarm_recorder()

    def _delivery_loop(self) -> None:
        while True:
            clip, rec, wav, duration = self._deliveries.get()
            try:
                status = self._deliver(clip, rec, wav, duration)
            except Exception as exc:
                print(f"[dictation] {exc}", file=sys.stderr)
                callAfter(rumps.notification, "Dictation failed", "", str(exc))
                status = "Dictation failed"
            finally:
                self._deliveries.task_done()
            self._show_clip(clip, self.IDLE_TITLE, status)

    def _save_for_recovery(self, clip, rec, wav, reason: str) -> str:
        try:
            save_unsent_recording(wav, language=clip.language, when=rec.started_at)
        except OSError as exc:
            detail = f"{reason}. Could not save the recording: {exc}"
            callAfter(rumps.notification, "Recording could not be saved", "", detail)
            return "⚠ Recording could not be saved"
        callAfter(rumps.notification, "Recording saved for recovery", "", reason)
        return "Recording saved for recovery"

    def _deliver(self, clip, rec, wav: bytes, duration: int) -> str:
        if rec.capture_error:
            callAfter(rumps.notification, "Microphone capture problem", "", rec.capture_error)
            if not wav:
                return "⚠ Recording failed"
        if not wav or duration < 400:
            return "Too short — ignored"
        if not wav[44:].strip(b"\x00"):
            callAfter(rumps.notification, "Scribe heard nothing", "",
                      "The microphone delivered silence. Check the input device in Sound Settings.")
            return "⚠ Mic captured only silence"
        if self._quitting:
            return self._save_for_recovery(clip, rec, wav, "Scribe is quitting.")
        try:
            if not groq_api_key():
                return self._save_for_recovery(clip, rec, wav, "Set the Groq API key in the menu.")
            language = None if clip.language == "auto" else clip.language
            text = _apply_voice_tokens(transcribe(wav, language=language, raise_errors=True)).strip()
        except Exception as exc:
            return self._save_for_recovery(clip, rec, wav, str(exc))
        if not text or is_garbage(text):
            return "No speech detected"

        saved = True
        try:
            append_history(text, duration, rec.started_at)
            callAfter(self._refresh_history_menu)
        except OSError as exc:
            saved = False
            self._save_for_recovery(clip, rec, wav, f"Could not write to History: {exc}")
        if not self._quitting:
            bundle = self._frontmost_bundle()
            to_paste = self._maybe_prepend_space(text, bundle)
            try:
                paste_text(to_paste)
                self._record_paste(to_paste, bundle)
            except Exception as exc:
                detail = f"{exc}. " + ("The transcript is in History." if saved else
                                        "The transcript could not be written to History.")
                callAfter(rumps.notification, "Transcript could not be pasted", "", detail)
                return "⚠ Paste failed"
        if rec.capture_error:
            return "⚠ Recording was incomplete"
        if not saved:
            return "⚠ History write failed"
        return text if len(text) <= 40 else text[:37] + "…"

    # -- back-to-back space guard ----------------------------------------

    _SPACE_GUARD_WINDOW = 60.0  # seconds

    def _frontmost_bundle(self) -> str | None:
        """Bundle identifier of the app currently in the foreground, or
        None if we can't determine it. Read-only NSWorkspace query — safe
        to call from any thread."""
        try:
            app = NSWorkspace.sharedWorkspace().frontmostApplication()
            if app is None:
                return None
            bid = app.bundleIdentifier()
            return str(bid) if bid is not None else None
        except Exception:
            return None

    def _maybe_prepend_space(self, text: str, bundle: str | None) -> str:
        """
        Decide whether to prepend a space to `text` so back-to-back
        dictations don't smash together. Returns the text to actually
        paste. `bundle` is the frontmost app bundle read at call time
        (passed in rather than re-read so the decision and the tracker
        update agree on "which app").
        """
        if (not text or text[0].isspace() or self._last_paste_tail is None
                or self._last_paste_tail in _NO_SPACE_BEFORE
                or time.monotonic() - self._last_paste_ts > self._SPACE_GUARD_WINDOW
                or bundle is None or bundle != self._last_paste_bundle):
            return text
        return " " + text

    def _record_paste(self, pasted: str, bundle: str | None) -> None:
        """Remember what we just pasted so the next dictation can decide
        whether to lead with a space."""
        self._last_paste_tail = pasted[-1] if pasted else None
        self._last_paste_bundle = bundle
        self._last_paste_ts = time.monotonic()


# ---------- main ----------------------------------------------------------

def main() -> None:
    app = ScribeApp()
    app.run()


if __name__ == "__main__":
    main()
