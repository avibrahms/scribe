#!/usr/bin/env python3
"""
scribe_core — platform-agnostic pieces of Scribe.

Both the macOS entry point (scribe.py) and the Windows entry point
(scribe_windows.py) import from here. This module MUST NOT import any
OS-specific GUI / global-hotkey / clipboard libraries. Only pure-Python
and cross-platform deps (sounddevice, httpx, numpy, edge-tts).

Everything that can be shared lives here:
  • paths + config   (platform-aware CONFIG_DIR)
  • .env loader
  • voice catalog (Microsoft Edge neural voices)
  • history (append / load / clear)
  • Groq Whisper transcription
  • garbage-detector for Whisper's silent-clip hallucinations
  • Recorder (sounddevice is cross-platform)

The per-OS files handle only the things that cannot be shared:
menubar/tray UI, global hotkey observation, and synthetic paste.
"""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import wave
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import httpx


# ---------- paths / config ------------------------------------------------

APP_NAME = "scribe"
APP_DIR = Path(__file__).resolve().parent
DOTENV_FILE = APP_DIR / ".env"


def _config_dir() -> Path:
    """
    Per-OS application-data directory.
      • Windows  — %APPDATA%\\scribe
      • macOS    — ~/.config/scribe   (under .config for parity with the
                   shared "speak-selection" tool ecosystem)
      • Linux    — $XDG_CONFIG_HOME/scribe or ~/.config/scribe
    """
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
    elif sys.platform == "darwin":
        base = Path.home() / ".config"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / APP_NAME


CONFIG_DIR = _config_dir()
CONFIG_DIR.mkdir(parents=True, exist_ok=True)
HISTORY_FILE = CONFIG_DIR / "history.jsonl"
CONFIG_FILE = CONFIG_DIR / "config.json"

# Shared voice config. On macOS this path is historically consumed by a
# separate "speak selection" hotkey tool, so we keep it at the well-known
# location. On other OSes there is no such ecosystem; we keep the voice
# config inside our own config dir.
if sys.platform == "darwin":
    SPEAK_SELECTION_DIR = Path.home() / ".config" / "speak-selection"
else:
    SPEAK_SELECTION_DIR = CONFIG_DIR / "speak-selection"
SPEAK_SELECTION_DIR.mkdir(parents=True, exist_ok=True)
VOICE_CONFIG_FILE = SPEAK_SELECTION_DIR / "config"
SETTINGS_FILE = SPEAK_SELECTION_DIR / "settings.json"


def load_dotenv(path: Path = DOTENV_FILE) -> None:
    """Minimal .env loader — no extra dependency. Existing env wins."""
    if not path.exists():
        return
    try:
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            k = k.strip()
            v = v.strip()
            if (v.startswith('"') and v.endswith('"')) or (
                v.startswith("'") and v.endswith("'")
            ):
                v = v[1:-1]
            if k and k not in os.environ:
                os.environ[k] = v
    except Exception as exc:
        print(f"[.env] load error: {exc}", file=sys.stderr)


# ---------- voices --------------------------------------------------------
# A curated subset of Microsoft's Edge neural voices. All free, no key.
VOICES: dict[str, list[tuple[str, str]]] = {
    "English (US)": [
        ("Ava · warm, expressive",         "en-US-AvaMultilingualNeural"),
        ("Andrew · natural male",          "en-US-AndrewMultilingualNeural"),
        ("Emma · friendly female",         "en-US-EmmaMultilingualNeural"),
        ("Brian · clear male",             "en-US-BrianMultilingualNeural"),
        ("Aria · news anchor",             "en-US-AriaNeural"),
        ("Jenny · casual female",          "en-US-JennyNeural"),
        ("Guy · confident male",           "en-US-GuyNeural"),
    ],
    "English (UK)":  [
        ("Sonia · UK female",              "en-GB-SoniaNeural"),
        ("Ryan · UK male",                 "en-GB-RyanNeural"),
    ],
    "English (AU)":  [
        # Microsoft does not ship an `en-US-William`. William is AU-only.
        ("William · AU male",              "en-AU-WilliamNeural"),
        ("Natasha · AU female",            "en-AU-NatashaNeural"),
    ],
    "French":        [
        ("Denise · France female",         "fr-FR-DeniseNeural"),
        ("Henri · France male",            "fr-FR-HenriNeural"),
        ("Vivienne · FR multilingual",     "fr-FR-VivienneMultilingualNeural"),
        ("Remy · FR multilingual",         "fr-FR-RemyMultilingualNeural"),
    ],
    "Spanish":       [
        ("Elvira · ES female",             "es-ES-ElviraNeural"),
        ("Alvaro · ES male",               "es-ES-AlvaroNeural"),
    ],
    "German":        [
        ("Katja · DE female",              "de-DE-KatjaNeural"),
        ("Conrad · DE male",               "de-DE-ConradNeural"),
    ],
    "Italian":       [
        ("Elsa · IT female",               "it-IT-ElsaNeural"),
        ("Diego · IT male",                "it-IT-DiegoNeural"),
    ],
}

DEFAULT_VOICE = "en-US-AvaMultilingualNeural"


# ---------- history -------------------------------------------------------

_history_lock = threading.RLock()


def _utc_naive(when: datetime | None) -> datetime:
    if when is None:
        when = datetime.now(timezone.utc)
    return when.astimezone(timezone.utc).replace(tzinfo=None) if when.tzinfo else when


def _history_rows(file):
    for line in file:
        try:
            row = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(row, dict) and isinstance(row.get("text"), str):
            yield row


def append_history(text: str, duration_ms: int,
                   when: datetime | None = None, *, recording_id: str | None = None) -> None:
    """`when` is a UTC time; defaults to now (recovered audio passes the
    moment it was recorded)."""
    row = {
        "ts": _utc_naive(when).isoformat(timespec="microseconds") + "Z",
        "text": text,
        "duration_ms": duration_ms,
    }
    with _history_lock, HISTORY_FILE.open("a+b") as f:
        if sys.platform == "darwin":
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX)
        if recording_id:
            f.seek(0)
            if any(r.get("recording_id") == recording_id for r in _history_rows(f)):
                os.fsync(f.fileno())
                return
            row["recording_id"] = recording_id
        f.write((json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8"))
        f.flush()
        if recording_id:
            os.fsync(f.fileno())  # recovery may now move the only pending audio


def load_history(limit: int = 50) -> list[dict]:
    if limit <= 0:
        return []
    try:
        with _history_lock, HISTORY_FILE.open("rb") as f:
            rows = list(_history_rows(f))
    except FileNotFoundError:
        return []
    # Older rows have whole-second UTC timestamps. Reverse first so later
    # appends still win ties, then rank recovered audio by recording time.
    rows.reverse()
    rows.sort(key=lambda r: str(r.get("ts", "")).removesuffix("Z"), reverse=True)
    return rows[:limit]


def clear_history() -> None:
    with _history_lock:
        HISTORY_FILE.unlink(missing_ok=True)


# ---------- config & API key ---------------------------------------------

def _atomic_write(path: Path, contents: bytes) -> None:
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
            tmp = Path(f.name)
            f.write(contents)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _write_json(path: Path, data: dict) -> None:
    _atomic_write(path, json.dumps(data, indent=2).encode("utf-8"))


def _read_json_object(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("the settings must be a JSON object")
    return data


def _load_settings(path: Path, backup: Path | None = None) -> dict:
    try:
        return _read_json_object(path)
    except FileNotFoundError:
        if not backup or not backup.exists():
            return {}
    except ValueError as exc:
        damaged = path.with_name(f"{path.name}.damaged-{uuid.uuid4().hex}")
        path.replace(damaged)
        print(f"[settings] Preserved unreadable settings at {damaged}: {exc}", file=sys.stderr)
    if backup and backup.exists():
        data = _load_settings(backup)
        _write_json(path, data)
        return data
    return {}


_config_lock = threading.RLock()


def load_cfg() -> dict:
    with _config_lock:
        return _load_settings(CONFIG_FILE, CONFIG_FILE.with_suffix(".last-good.json"))


def save_cfg(cfg: dict) -> None:
    with _config_lock:
        _write_json(CONFIG_FILE, cfg)
        try:
            _write_json(CONFIG_FILE.with_suffix(".last-good.json"), cfg)
        except OSError as exc:
            # The active config was saved. Its helper mirror must still be
            # updated even when the extra recovery copy cannot be refreshed.
            print(f"[settings] Could not refresh the settings backup: {exc}", file=sys.stderr)


SUPPORTED_STT_LANGS = {"en", "fr", "es", "de", "it", "auto"}


def load_stt_language(default: str = "en") -> str:
    cfg = load_cfg()
    lang = str(cfg.get("stt_language", "")).strip().lower()
    if lang in SUPPORTED_STT_LANGS:
        return lang
    return default


def save_stt_language(language: str) -> None:
    language = language.strip().lower()
    if language not in SUPPORTED_STT_LANGS:
        return
    cfg = load_cfg()
    cfg["stt_language"] = language
    save_cfg(cfg)


# The microphone dictation records from, by device name; "" follows the
# system default. Kept by Scribe rather than left to the OS because macOS
# makes a reconnecting Bluetooth headset the default input again, and that
# headset is the slowest, most clipped input there is.
def load_input_device() -> str:
    return str(load_cfg().get("input_device", "")).strip()


def save_input_device(name: str) -> None:
    cfg = load_cfg()
    cfg["input_device"] = name.strip()
    save_cfg(cfg)


# Run in a throwaway interpreter: PortAudio lists devices once per process, so
# a fresh one sees the headset that connected a minute ago, and a query hung
# in CoreAudio can simply be abandoned (see _RecordService). The list goes on
# the last line: PortAudio may print warnings to stdout.
_LIST_INPUTS_SCRIPT = (
    "import json, sounddevice as sd\n"
    "names = []\n"
    "for d in sd.query_devices():\n"
    "    if d['max_input_channels'] > 0 and d['name'] not in names:\n"
    "        names.append(d['name'])\n"
    "print(json.dumps(names))\n"
)


def list_input_devices(timeout: float = 5.0) -> list[str] | None:
    """Names of the connected input devices, or None if they couldn't be read."""
    try:
        out = subprocess.run(
            [_child_python(), "-c", _LIST_INPUTS_SCRIPT],
            capture_output=True, timeout=timeout,
        ).stdout.decode(errors="replace").strip().splitlines()
        names = json.loads(out[-1]) if out else None
        return [str(n) for n in names] if isinstance(names, list) else None
    except Exception as exc:
        print(f"[mic] could not list input devices: {exc}", file=sys.stderr)
        return None


def groq_api_key() -> str:
    k = (os.environ.get("GROQ_API_KEY") or "").strip()
    if k:
        return k
    cfg = load_cfg()
    return str(cfg.get("groq_api_key", "")).strip()


def save_groq_key_to_dotenv(key: str) -> None:
    """Upsert GROQ_API_KEY into the app's .env file with 0600 perms."""
    key = key.strip()
    existing: list[str] = []
    if DOTENV_FILE.exists():
        existing = DOTENV_FILE.read_text().splitlines()
    out: list[str] = []
    replaced = False
    for line in existing:
        if line.strip().startswith("GROQ_API_KEY="):
            out.append(f"GROQ_API_KEY={key}")
            replaced = True
        else:
            out.append(line)
    if not replaced:
        out.append(f"GROQ_API_KEY={key}")
    DOTENV_FILE.write_text("\n".join(out) + "\n")
    try:
        os.chmod(DOTENV_FILE, 0o600)
    except Exception:
        # Windows ignores POSIX perms; chmod can raise on some FSes.
        pass


# ---------- Edge TTS voice ------------------------------------------------
# Kept in config.json like every other setting, and mirrored for the helpers
# in settings.json (_write_speak_settings).

def _legacy_voice() -> str:
    """The voice in VOICE_CONFIG_FILE, where Scribe kept it (as VOICE="…")
    before it moved to config.json."""
    try:
        for line in VOICE_CONFIG_FILE.read_text().splitlines():
            key, _, value = line.strip().partition("=")
            if key.strip() == "VOICE":
                return value.strip().strip("\"'")
    except Exception:
        pass
    return ""


def load_voice() -> str:
    return (str(load_cfg().get("edge_voice") or "").strip()
            or _legacy_voice() or DEFAULT_VOICE)


def save_voice(voice: str) -> None:
    cfg = load_cfg()
    cfg["edge_voice"] = voice
    save_cfg(cfg)
    _write_speak_settings(voice=voice)
    # config.json has it now: the old copy must not be found again.
    try:
        VOICE_CONFIG_FILE.unlink()
    except OSError:
        pass


# ---------- TTS engine selection (Edge vs Speechify) ---------------------
# Two backends, switchable from the menu, choice persisted across relaunch:
# a default engine, and optionally one per detected language.
#   • "edge"      — free Microsoft Edge neural voices (no key, see VOICES)
#   • "speechify" — simba-3.5, the most natural voices (needs a key; the free
#                   plan covers 333K characters a month)

TTS_ENGINES = ("speechify", "edge")
DEFAULT_TTS_ENGINE = "edge"

SPEECHIFY_TTS_MODEL = "simba-3.5"
DEFAULT_SPEECHIFY_VOICE = "harper_32"

# Speechify's own picks per language: (menu title, language, [(label, id)]).
# Every voice can speak every language, with the accent of its recording, so
# each language lists the voices native to it.
SPEECHIFY_VOICES: list[tuple[str, str, list[tuple[str, str]]]] = [
    ("English (US)", "en", [
        ("Harper · US female",   "harper_32"),
        ("Wyatt · US male",      "wyatt_32"),
        ("Geffen · US female",   "geffen_32"),
        ("Dominic · US male",    "dominic_32"),
        ("George · US male",     "george"),
        ("Henry · US male",      "henry"),
        ("Carly · US female",    "carly"),
        ("Oliver · US male",     "oliver"),
    ]),
    ("English (UK)", "en", [
        ("Beatrice · UK female", "beatrice_32"),
        ("Imogen · UK female",   "imogen_32"),
        ("Edmund · UK male",     "edmund_32"),
        ("Hugh · UK male",       "hugh_32"),
    ]),
    ("French", "fr", [
        ("Isabelle · France female", "isabelle-agent"),
        ("Romain · France male",     "romain-agent"),
        ("Augustin · France male",   "augustin-agent"),
    ]),
    ("Spanish", "es", [
        ("Vega · ES female",     "vega"),
        ("Guille · ES male",     "guille"),
        ("Unai · ES male",       "unai"),
        ("Inés · ES female",     "iness"),
        ("Lola · ES female",     "lola"),
    ]),
    ("German", "de", [
        ("Henrik · DE male",     "henrik-agent"),
        ("Runa · DE female",     "runa-agent"),
        ("Benedikt · DE male",   "benedikt-agent"),
    ]),
    ("Italian", "it", [
        ("Benedetta · IT female", "benedetta-agent"),
        ("Daniele · IT male",     "daniele-agent"),
        ("Rosanna · IT female",   "rosanna"),
        ("Stefano · IT male",     "stefano-agent"),
        ("Vittoria · IT female",  "vittoria"),
    ]),
]

# Speed multiplier, sent as an SSML prosody rate (which starts at -50%).
DEFAULT_SPEECHIFY_SPEED = 1.0
SPEECHIFY_SPEED_MIN, SPEECHIFY_SPEED_MAX = 0.5, 4.0

# Edge prosody (SSML-style strings edge-tts accepts verbatim).
DEFAULT_EDGE_RATE = "+0%"
DEFAULT_EDGE_PITCH = "+0Hz"
DEFAULT_EDGE_VOLUME = "+0%"

def edge_failure_reason(exc: Exception) -> str:
    """One short, user-facing line for a failed Edge synthesis."""
    # aiohttp's handshake error stringifies to the whole signed URL; the
    # status alone says everything worth showing.
    status = getattr(exc, "status", None)
    if status:
        return f"Microsoft's voice service refused the request (HTTP {status})."
    return (str(exc) or type(exc).__name__)[:160]


def load_tts_engine() -> str:
    cfg = load_cfg()
    eng = str(cfg.get("tts_engine", "")).strip().lower()
    return eng if eng in TTS_ENGINES else DEFAULT_TTS_ENGINE


def save_tts_engine(engine: str) -> None:
    engine = engine.strip().lower()
    if engine not in TTS_ENGINES:
        return
    cfg = load_cfg()
    cfg["tts_engine"] = engine
    save_cfg(cfg)
    _write_speak_settings(engine=engine)


def load_tts_engine_map() -> dict[str, str]:
    """{language: engine} for the languages given an engine of their own."""
    raw = load_cfg().get("tts_engine_by_lang")
    if not isinstance(raw, dict):
        return {}
    return {str(k): v for k, v in raw.items()
            if k in TTS_LANGS and v in TTS_ENGINES}


def save_tts_engine_for_lang(lang: str, engine: str) -> None:
    engine = engine.strip().lower()
    if lang not in TTS_LANGS or engine not in TTS_ENGINES:
        return
    mapping = load_tts_engine_map()
    mapping[lang] = engine
    cfg = load_cfg()
    cfg["tts_engine_by_lang"] = mapping
    save_cfg(cfg)
    _write_speak_settings(engine_by_lang=mapping)


def effective_tts_engine(lang: str | None) -> str:
    """Engine that text of language `lang` is read with: the one chosen for
    that language, else the default engine. Shared by the speak path and the
    menu's check marks."""
    mapping, default = load_tts_engine_map(), load_tts_engine()
    if tts_lang:
        return tts_lang.engine_for_lang(mapping, lang, default)
    return (mapping.get(lang) if lang else None) or default


def resolve_tts_engine(text: str) -> tuple[str, str | None]:
    """(engine, detected_lang) for speaking `text`. Auto-detect off or an
    unsure detector end at the default engine."""
    lang = detect_tts_language(text) if load_tts_autodetect() else None
    return effective_tts_engine(lang), lang


def load_speechify_voice() -> str:
    cfg = load_cfg()
    v = str(cfg.get("speechify_voice", "")).strip()
    return v or DEFAULT_SPEECHIFY_VOICE


def save_speechify_voice(voice: str) -> None:
    voice = voice.strip()
    if not voice:
        return
    cfg = load_cfg()
    cfg["speechify_voice"] = voice
    save_cfg(cfg)
    _write_speak_settings(speechify_voice=voice)


def speechify_voice_name(voice_id: str) -> str:
    """'harper_32' -> 'Harper', as the menu names it."""
    for _title, _lang, voices in SPEECHIFY_VOICES:
        for label, vid in voices:
            if vid == voice_id:
                return label.split(" · ")[0]
    return voice_id


def load_speechify_speed() -> float:
    try:
        s = float(load_cfg().get("speechify_speed", DEFAULT_SPEECHIFY_SPEED))
    except (TypeError, ValueError):
        return DEFAULT_SPEECHIFY_SPEED
    return min(SPEECHIFY_SPEED_MAX, max(SPEECHIFY_SPEED_MIN, s))


def save_speechify_speed(speed: float) -> None:
    try:
        s = min(SPEECHIFY_SPEED_MAX, max(SPEECHIFY_SPEED_MIN, float(speed)))
    except (TypeError, ValueError):
        return
    cfg = load_cfg()
    cfg["speechify_speed"] = s
    save_cfg(cfg)
    _write_speak_settings(speechify_speed=s)


# ---------- Edge prosody (rate / pitch / volume) -------------------------

def load_edge_rate() -> str:
    return str(load_cfg().get("edge_rate") or DEFAULT_EDGE_RATE)


def load_edge_pitch() -> str:
    return str(load_cfg().get("edge_pitch") or DEFAULT_EDGE_PITCH)


def load_edge_volume() -> str:
    return str(load_cfg().get("edge_volume") or DEFAULT_EDGE_VOLUME)


def save_edge_prosody(*, rate: str | None = None,
                      pitch: str | None = None,
                      volume: str | None = None) -> None:
    """Persist Edge prosody to cfg and to the helpers' mirror."""
    cfg = load_cfg()
    if rate is not None:
        cfg["edge_rate"] = rate
    if pitch is not None:
        cfg["edge_pitch"] = pitch
    if volume is not None:
        cfg["edge_volume"] = volume
    save_cfg(cfg)

    mirror = {}
    if rate is not None:
        mirror["rate"] = rate
    if pitch is not None:
        mirror["pitch"] = pitch
    if volume is not None:
        mirror["volume"] = volume
    if mirror:
        _write_speak_settings(**mirror)


# ---------- per-language TTS voices --------------------------------------
# The language of the text being spoken is detected at speak time and used to
# look up a voice chosen for that language, per engine. Anything not mapped
# (or not confidently detected) falls back to the single default voice, which
# is exactly how Scribe behaved before this existed.

def _load_tts_lang():
    """Import the shared detector from bin/, or ~/bin where it is deployed.

    Loaded by path rather than as a package because the same file is imported
    by the two standalone helpers as a plain sibling module — one detector,
    three consumers, no duplicated word tables.
    """
    import importlib.util
    for cand in (APP_DIR / "bin" / "tts_lang.py", Path.home() / "bin" / "tts_lang.py"):
        try:
            if not cand.exists():
                continue
            spec = importlib.util.spec_from_file_location("tts_lang", cand)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
        except Exception as exc:
            print(f"[tts_lang] load failed from {cand}: {exc}", file=sys.stderr)
    return None


tts_lang = _load_tts_lang()

# Languages offered in the menus. Sourced from the detector so the two can
# never disagree about what "supported" means; empty if it failed to load,
# which degrades to the old single-voice behaviour instead of crashing.
TTS_LANGS: tuple[str, ...] = tuple(tts_lang.SUPPORTED_LANGS) if tts_lang else ()
TTS_LANG_LABELS: dict[str, str] = dict(tts_lang.LANG_LABELS) if tts_lang else {}

DEFAULT_TTS_AUTODETECT = True


def detect_tts_language(text: str) -> str | None:
    """Language code for `text`, or None when the detector is unsure/absent."""
    if not tts_lang:
        return None
    try:
        return tts_lang.detect_language(text)
    except Exception as exc:
        print(f"[tts_lang] detect failed: {exc}", file=sys.stderr)
        return None


def lang_of_voice(voice_id: str) -> str:
    """Language code an Edge voice belongs to ('fr-FR-HenriNeural' -> 'fr').

    Derived from the id instead of a hand-kept table, so the three English
    submenus (US/UK/AU) all correctly resolve to one 'en' slot.
    """
    return (voice_id or "").split("-")[0].lower()


def load_tts_autodetect() -> bool:
    val = load_cfg().get("tts_autodetect", DEFAULT_TTS_AUTODETECT)
    return bool(val)


def save_tts_autodetect(enabled: bool) -> None:
    cfg = load_cfg()
    cfg["tts_autodetect"] = bool(enabled)
    save_cfg(cfg)
    _write_speak_settings(tts_autodetect=bool(enabled))


def _load_voice_map(key: str) -> dict[str, str]:
    raw = load_cfg().get(key)
    if not isinstance(raw, dict):
        return {}
    return {
        str(k): str(v) for k, v in raw.items()
        if k in TTS_LANGS and isinstance(v, str) and v.strip()
    }


def load_edge_voice_map() -> dict[str, str]:
    return _load_voice_map("edge_voice_by_lang")


def load_speechify_voice_map() -> dict[str, str]:
    return _load_voice_map("speechify_voice_by_lang")


def _save_voice_for_lang(key: str, lang: str, voice: str) -> dict[str, str]:
    if lang not in TTS_LANGS or not voice:
        return _load_voice_map(key)
    cfg = load_cfg()
    current = cfg.get(key)
    mapping = dict(current) if isinstance(current, dict) else {}
    mapping[lang] = voice
    cfg[key] = mapping
    save_cfg(cfg)
    # Mirror for the standalone helpers, which read settings.json only.
    _write_speak_settings(**{key: mapping})
    return mapping


def save_edge_voice_for_lang(lang: str, voice: str) -> dict[str, str]:
    return _save_voice_for_lang("edge_voice_by_lang", lang, voice)


def save_speechify_voice_for_lang(lang: str, voice: str) -> dict[str, str]:
    return _save_voice_for_lang("speechify_voice_by_lang", lang, voice)


def edge_lang_defaults() -> dict[str, str]:
    """{language: first Edge voice of that language}, derived from VOICES.

    The catalogue is the only place this is declared, so adding a language to
    VOICES gives it a sensible default automatically. Edge voices are
    locale-bound, so a language the user has not picked a voice for must still
    fall back to a voice that actually speaks it — not to whatever the global
    default happens to be.
    """
    out: dict[str, str] = {}
    for voices in VOICES.values():
        for _label, voice_id in voices:
            lang = lang_of_voice(voice_id)
            if lang in TTS_LANGS:
                out.setdefault(lang, voice_id)
    return out


def speechify_lang_defaults() -> dict[str, str]:
    """{language: Speechify's first pick for it}, derived from
    SPEECHIFY_VOICES, so a language never falls back to a voice with another
    language's accent."""
    out: dict[str, str] = {}
    for _title, lang, voices in SPEECHIFY_VOICES:
        if lang in TTS_LANGS and voices:
            out.setdefault(lang, voices[0][1])
    return out


def speechify_voice_langs() -> dict[str, str]:
    """{voice id: its own language}, derived from SPEECHIFY_VOICES. The helper
    names the language to Speechify only when a voice reads another one."""
    return {voice_id: lang
            for _title, lang, voices in SPEECHIFY_VOICES
            for _label, voice_id in voices}


def lang_defaults_for(engine: str) -> dict[str, str]:
    """Per-language default voices for the engine."""
    return (speechify_lang_defaults() if engine == "speechify"
            else edge_lang_defaults())


def effective_tts_voice(engine: str, lang: str | None) -> str:
    """Voice that `lang` will actually be spoken with, given current config.

    Shared by the resolver and the menu so a check mark can never disagree
    with what is about to come out of the speakers.
    """
    speechify = engine == "speechify"
    default = load_speechify_voice() if speechify else load_voice()
    mapping = load_speechify_voice_map() if speechify else load_edge_voice_map()
    if tts_lang:
        return tts_lang.voice_for_lang(mapping, lang, default, lang_defaults_for(engine))
    if not lang:
        return default
    return mapping.get(lang) or lang_defaults_for(engine).get(lang) or default


def sync_speak_settings() -> None:
    """Push the app's whole TTS state into the settings.json mirror.

    The app reads config.json; the standalone ⌃D/⌃X helpers read only
    settings.json. Any config written without going through a save_* helper —
    or any config predating a newly added key — leaves the hotkey resolving a
    different voice than the menu displays. Called at startup so the two
    stores cannot silently drift apart.
    """
    if not load_cfg().get("edge_voice"):
        save_voice(load_voice())  # from where it was kept before config.json
    _drop_openai_settings()
    _write_speak_settings(
        engine=load_tts_engine(),
        engine_by_lang=load_tts_engine_map(),
        voice=load_voice(),
        rate=load_edge_rate(),
        pitch=load_edge_pitch(),
        volume=load_edge_volume(),
        speechify_voice=load_speechify_voice(),
        speechify_speed=load_speechify_speed(),
        tts_autodetect=load_tts_autodetect(),
        edge_voice_by_lang=load_edge_voice_map(),
        speechify_voice_by_lang=load_speechify_voice_map(),
    )


def _drop_openai_settings() -> None:
    """Remove what the OpenAI engine, replaced by Speechify, left in both
    stores. The speed chosen there is kept as the Speechify speed."""
    cfg = load_cfg()
    stale = [k for k in cfg if k.startswith("openai_")]
    if stale:
        if "speechify_speed" not in cfg and "openai_speed" in cfg:
            cfg["speechify_speed"] = cfg["openai_speed"]
        for k in stale:
            del cfg[k]
        save_cfg(cfg)
    mirror = _load_settings(SETTINGS_FILE)
    kept = {k: v for k, v in mirror.items() if not k.startswith("openai_")}
    if len(kept) != len(mirror):
        _write_json(SETTINGS_FILE, kept)


def resolve_tts_voice(engine: str, text: str) -> tuple[str, str | None]:
    """(voice, detected_lang) for speaking `text` with `engine`.

    The single place the fallback chain lives: auto-detect off or a detector
    that is unsure end at the configured default; a detected language resolves
    through the user's pick, then the language's own default voice.
    """
    if not load_tts_autodetect():
        return effective_tts_voice(engine, None), None
    lang = detect_tts_language(text)
    return effective_tts_voice(engine, lang), lang


def _write_speak_settings(**fields) -> None:
    """Mirror TTS settings into the speak-selection settings.json, the only
    place the standalone helpers (and so the hotkeys) read them from."""
    settings = _load_settings(SETTINGS_FILE)
    # Ensure the helper always has sane values present.
    settings.setdefault("speechify_voice", DEFAULT_SPEECHIFY_VOICE)
    # Always refreshed rather than defaulted: these are derived from the voice
    # catalogues, so they must follow VOICES / SPEECHIFY_VOICES rather than
    # whatever was written to disk by an older build.
    settings["edge_lang_defaults"] = edge_lang_defaults()
    settings["speechify_lang_defaults"] = speechify_lang_defaults()
    settings["speechify_voice_langs"] = speechify_voice_langs()
    for k, v in fields.items():
        if v is not None:
            settings[k] = v
    _write_json(SETTINGS_FILE, settings)


def speechify_api_key() -> str:
    k = (os.environ.get("SPEECHIFY_API_KEY") or "").strip()
    if k:
        return k
    # Standalone key file (0600), shared with the helper.
    try:
        kf = SPEAK_SELECTION_DIR / "speechify_key"
        if kf.exists():
            return kf.read_text().strip()
    except Exception:
        pass
    return ""


def save_speechify_key(key: str) -> None:
    """Persist the Speechify key OUT of the repo: the app's gitignored .env
    (so the running app inherits it via env) plus a 0600 key file for the
    helper."""
    key = key.strip()
    if not key:
        return
    # .env upsert (mirrors save_groq_key_to_dotenv).
    existing = DOTENV_FILE.read_text().splitlines() if DOTENV_FILE.exists() else []
    out, replaced = [], False
    for line in existing:
        if line.strip().startswith("SPEECHIFY_API_KEY="):
            out.append(f"SPEECHIFY_API_KEY={key}")
            replaced = True
        else:
            out.append(line)
    if not replaced:
        out.append(f"SPEECHIFY_API_KEY={key}")
    DOTENV_FILE.write_text("\n".join(out) + "\n")
    try:
        os.chmod(DOTENV_FILE, 0o600)
    except Exception:
        pass
    # 0600 standalone key file.
    try:
        kf = SPEAK_SELECTION_DIR / "speechify_key"
        kf.write_text(key)
        os.chmod(kf, 0o600)
    except Exception:
        pass
    # Make it live in this process immediately.
    os.environ["SPEECHIFY_API_KEY"] = key


# ---------- audio recorder ------------------------------------------------

import collections  # noqa: E402  (grouped with Recorder which needs it)
import queue      # noqa: E402  (grouped with Recorder which needs it)


# The audio capture subprocess — embedded as a string so there's no extra
# file to package / locate at runtime. This child owns PortAudio; when
# it hangs (Pa_StopStream / Pa_CloseStream wedging on macOS), we SIGKILL
# it and the kernel tears down its audio unit, instantly releasing the
# microphone (the "orange mic icon" stays on until the audio unit is
# released — killing the process IS the release).
_AUDIO_CHILD_SCRIPT = r"""
import os, sys, threading, time

# PortAudio's CoreAudio backend writes warnings straight to fd 1 with C-level
# printf ("||PaMacCore (AUHAL)|| Warning on line 521..."), bypassing
# sys.stdout entirely. Sharing fd 1 with the parent protocol means such a
# warning gets read as a command response: the parent sees something that is
# not "ok", SIGKILLs a perfectly healthy child and retries — and if the fresh
# child warns too, the recording never starts at all.
#
# So the protocol gets a private duplicate of fd 1, and fd 1 itself is pointed
# at stderr where library chatter is harmless. Done before importing
# sounddevice, so PortAudio never sees the original descriptor.
try:
    _PROTO = os.fdopen(os.dup(1), "w", buffering=1)
    os.dup2(2, 1)
except Exception:
    _PROTO = sys.stdout

import collections
import sounddevice as sd

SR = int(sys.argv[1])
# Frames per callback. Left at 0, PortAudio's CoreAudio backend picks ~15
# frames here, i.e. it runs this Python callback about 1060 times a second
# on the real-time audio thread. At 512 frames that drops to ~31/s for the
# same audio — 34x less interpreter work on the one thread that must never
# fall behind.
#
# PortAudio only hands over whole blocks, so a bigger block also means more
# of the tail can be left undelivered when the key is released: on average
# half a block, 16ms here. Inaudible, and there is always some trailing
# silence before a hand comes off the key. 512 keeps that margin while still
# removing the pathological callback rate.
BLOCKSIZE = int(sys.argv[2]) if len(sys.argv) > 2 else 512

_stream = None
_stream_rate = SR
# Strong refs to streams whose close is still in flight (or wedged), so
# Python's GC can't run __del__ → Pa_CloseStream underneath us.
_leaked = []
_lock = threading.Lock()

# Roughly ten minutes of audio. A bound, not a target: the writer keeps the
# deque near-empty in practice, and it only stops the queue growing without
# limit if the disk stops accepting writes entirely.
_MAX_QUEUED = (SR * 600) // BLOCKSIZE


# One recording's buffer, writer thread and output file.
#
# Per-recording rather than module-wide on purpose. The callback runs on
# CoreAudio's real-time thread and used to write straight to the file from
# there — a write() syscall on the RT thread, which on a machine that is
# paging parks the thread for as long as the disk takes, with no slack for
# PortAudio to absorb it. So a writer thread does the disk I/O instead.
# The parent bounds the stop command. Each stream retains its own callback
# and buffer until the last writer has closed its file.
class _Capture(object):
    def __init__(self, f):
        self.file = f
        self.chunks = collections.deque()
        self.event = threading.Event()
        # Set by the first callback: proof the device is really delivering
        # audio, as opposed to merely having accepted Pa_StartStream.
        self.live = threading.Event()
        # Set by the first buffer holding a non-zero sample. See AUDIBLE_TIMEOUT.
        self.audible = threading.Event()
        self.capturing = True
        self.thread = None
        self.error = ""

    def fail(self, reason):
        if not self.error:
            self.error = " ".join(str(reason).splitlines())[:160]

    def drain(self):
        while self.chunks:
            try:
                chunk = self.chunks.popleft()
            except IndexError:
                break
            try:
                if self.file.write(chunk) != len(chunk):
                    self.fail("The audio file was only partly written.")
            except OSError as exc:
                self.fail(exc)

    def run(self):
        while self.capturing:
            self.event.wait(0.2)
            self.event.clear()
            self.drain()
            # Push it to the OS every pass. The parent SIGKILLs this process
            # when a stop wedges, and anything still in Python's file buffer
            # (up to a quarter second of speech) would die with it.
            try:
                self.file.flush()
            except OSError as exc:
                self.fail(exc)

    # Stop accepting audio, flush everything captured so far, close the file.
    def finish(self):
        self.capturing = False
        self.event.set()
        if self.thread is not None:
            # Only one writer may touch the file at once. The parent bounds
            # the entire stop command and preserves whatever reached disk.
            self.thread.join()
            self.thread = None
        try:
            self.drain()       # whatever the writer hadn't picked up yet
            self.file.flush()
        except OSError as exc:
            self.fail(exc)
        try:
            self.file.close()
        except OSError as exc:
            self.fail(exc)
        return self.error

    def callback(self, indata, frames, t, status):
        # Bound to this capture so a late callback from a closing device
        # cannot write audio for the previous clip into the next one.
        if not self.capturing:
            return
        if status.input_overflow:
            self.fail("The input lost audio samples.")
        if len(self.chunks) >= _MAX_QUEUED:
            self.fail("The audio write buffer filled up.")
            return
        chunk = bytes(indata)
        self.chunks.append(chunk)
        self.event.set()
        if not self.live.is_set():
            self.live.set()
        if not self.audible.is_set() and chunk.count(0) != len(chunk):
            self.audible.set()


_cap = None   # the in-flight _Capture, or None

def _do_start(arg):
    global _stream, _cap
    # "start <path>" or "start <path>\t<input device name>". Temp paths never
    # hold a tab; device names may hold spaces.
    path, _, device = arg.partition("\t")
    with _lock:
        if _stream is not None or _cap is not None:
            # Previous recording never got a "stop". Roll it over.
            _stop_locked()
        cap = None
        try:
            cap = _Capture(open(path, "wb"))
            cap.thread = threading.Thread(target=cap.run, daemon=True)
            cap.thread.start()
            _cap = cap
            err = None
            for attempt in (1, 2):
                t0 = time.monotonic()
                _refresh_portaudio()
                refreshed = time.monotonic()
                err = _open_verified(cap, device)
                elapsed = time.monotonic() - t0
                if elapsed > 0.75:
                    sys.stderr.write("[child] start timing: refresh=%.3fs open=%.3fs\n"
                                     % (refreshed - t0, time.monotonic() - refreshed))
                    sys.stderr.flush()
                if err is None:
                    return "ok rate=%d" % _stream_rate
                sys.stderr.write("[child] open attempt %d failed: %s\n"
                                 % (attempt, err))
                sys.stderr.flush()
            raise RuntimeError(err)
        except Exception as exc:
            _stream = None
            _cap = None
            if cap is not None:
                cap.finish()
            return "err start " + str(exc)[:160]

# How long a freshly started stream gets to produce its first buffer. One
# buffer is 32ms; a Bluetooth headset switching profile can take a couple of
# seconds. Anything beyond this is a stream that opened but is not wired to a
# working device.
FIRST_AUDIO_TIMEOUT = 2.5

# How long a stream that is delivering buffers gets to deliver actual sound.
# A Bluetooth headset hands over its first buffers before its microphone link
# is up, and they are pure digital zeros: measured on an "Air Free" headset,
# 0.5-0.8s of exact zeros after the first callback whenever the headset had
# gone idle, where the built-in mic has room noise in its very first buffer.
# Replying "ok" on the first callback turned 🔴 on while the headset was still
# sending nothing, so the first words spoken at 🔴 were never recorded.
#
# Nothing is added for a mic that is already sending sound: the wait ends on
# the first non-zero sample, which for the built-in mic is the first buffer.
# A mic that stays at exact zero (muted, or a dead input) still gets its "ok"
# when this runs out, and the parent's silence check reports it as before.
AUDIBLE_TIMEOUT = 2.0

# Seconds of capture kept after the key is released, for Bluetooth inputs
# only. Bluetooth delivers the voice late, and the headset reports a latency
# of 0.03s it doesn't have, so the device can't be asked. Stopping the instant
# the key came up cut off the last words ("...is it clear?") still in flight
# over the radio. A built-in, USB or virtual input gets no tail: its audio is
# already in hand when the key comes up.
BLUETOOTH_TAIL = float(sys.argv[3]) if len(sys.argv) > 3 else 0.0
_tail = 0.0   # the tail for the stream now in _stream


def _input_index(name):
    # PortAudio renumbers devices on every refresh, so a chosen input is
    # remembered by name and looked up again for each open. None means the
    # system default, which is also the answer when the chosen one is gone.
    if not name:
        return None
    for i, d in enumerate(sd.query_devices()):
        if d["name"] == name and d["max_input_channels"] > 0:
            return i
    sys.stderr.write("[child] %r is not connected; using the system default input\n"
                     % name)
    sys.stderr.flush()
    return None


_ca = None   # (PortAudio, CoreAudio, AudioObjectPropertyAddress) via ctypes

def _is_bluetooth(s):
    # Asks CoreAudio how the device the stream actually opened is attached,
    # rather than guessing from its name. macOS only; elsewhere, no tail.
    global _ca
    if sys.platform != "darwin":
        return False
    try:
        import ctypes, struct
        code = lambda s4: struct.unpack(">I", s4.encode())[0]
        if _ca is None:
            class Addr(ctypes.Structure):
                _fields_ = [("selector", ctypes.c_uint32),
                            ("scope", ctypes.c_uint32),
                            ("element", ctypes.c_uint32)]
            pa = ctypes.CDLL(sd._libname)
            pa.PaMacCore_GetStreamInputDevice.restype = ctypes.c_uint32
            pa.PaMacCore_GetStreamInputDevice.argtypes = [ctypes.c_void_p]
            ca = ctypes.CDLL("/System/Library/Frameworks/CoreAudio.framework/CoreAudio")
            ca.AudioObjectGetPropertyData.argtypes = [
                ctypes.c_uint32, ctypes.POINTER(Addr), ctypes.c_uint32,
                ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
            _ca = (pa, ca, Addr)
        pa, ca, Addr = _ca
        dev = pa.PaMacCore_GetStreamInputDevice(
            int(sd._ffi.cast("uintptr_t", s._ptr)))
        addr = Addr(code("tran"), code("glob"), 0)
        val, size = ctypes.c_uint32(0), ctypes.c_uint32(4)
        if ca.AudioObjectGetPropertyData(dev, ctypes.byref(addr), 0, None,
                                         ctypes.byref(size), ctypes.byref(val)):
            return False
        return val.value in (code("blue"), code("blea"))   # Classic, LE
    except Exception as exc:
        sys.stderr.write("[child] transport check failed: %s\n" % exc)
        sys.stderr.flush()
        return False


def _refresh_portaudio():
    # PortAudio enumerates CoreAudio devices once, at Pa_Initialize, and keeps
    # those device object IDs for the life of the process. This child lives for
    # days. Across a sleep, a lid close, or AirPods coming and going, CoreAudio
    # hands out new IDs and the cached ones point at nothing: the next open
    # fails with AUHAL '!obj' / -10851 / PaErrorCode -9986. That was the "first
    # press of the day never records" bug — every one of those errors in the
    # log followed an idle gap of 30 minutes to several hours.
    #
    # Re-initialising costs a few milliseconds, so do it before every open
    # rather than trying to guess when the device list went stale.
    #
    # Pa_Terminate closes every open stream itself, so it must not race a
    # close still running on a helper thread. Give those a moment to finish,
    # and skip the refresh rather than risk a double close.
    deadline = time.time() + 0.5
    while _leaked and time.time() < deadline:
        time.sleep(0.02)
    if _leaked:
        sys.stderr.write("[child] close still in flight; PortAudio not refreshed\n")
        sys.stderr.flush()
        return
    try:
        sd._terminate()
        sd._initialize()
    except Exception as exc:
        sys.stderr.write("[child] PortAudio refresh failed: %s\n" % exc)
        sys.stderr.flush()


def _open_verified(cap, device):
    # Open and start a stream, then wait for audio to actually arrive. Returns
    # None on success (the stream is installed as _stream), otherwise a reason.
    # Replying "ok" only once a buffer has landed is what lets the parent's
    # recording indicator mean "you are being heard" rather than "we asked".
    global _stream, _tail, _stream_rate
    t0 = time.monotonic()
    try:
        index = _input_index(device)
        # Capture in the device's native format on macOS. Asking CoreAudio
        # for 16kHz on a 48kHz microphone creates a converter and an extra
        # ring buffer during every open. Windows retains its existing path.
        rate = (int(sd.query_devices(index, "input")["default_samplerate"])
                if sys.platform == "darwin" else SR)
        s = sd.InputStream(
            samplerate=rate, channels=1, dtype="int16",
            blocksize=BLOCKSIZE, callback=cap.callback, device=index,
        )
    except Exception as exc:
        return str(exc)
    constructed = time.monotonic()
    try:
        s.start()
    except Exception as exc:
        _release(s)
        return str(exc)
    started = time.monotonic()
    if not cap.live.wait(FIRST_AUDIO_TIMEOUT):
        _release(s)
        return "input device opened but delivered no audio"
    _stream = s
    _stream_rate = int(s.samplerate)
    delivered = time.monotonic()
    _tail = BLUETOOTH_TAIL if BLUETOOTH_TAIL > 0 and _is_bluetooth(s) else 0.0
    if delivered - t0 > 0.75:
        sys.stderr.write("[child] input timing: construct=%.3fs start=%.3fs first-buffer=%.3fs\n"
                         % (constructed - t0, started - constructed, delivered - started))
        sys.stderr.flush()
    t0 = time.time()
    heard = cap.audible.wait(AUDIBLE_TIMEOUT)
    waited = time.time() - t0
    if not heard or waited > 0.25:
        sys.stderr.write("[child] input sent only zeros for %.2fs after opening%s\n"
                         % (waited, "" if heard else " (muted or dead input?)"))
        sys.stderr.flush()
    return None


def _release(s):
    # Close on a helper thread, holding a strong ref. Closing releases the
    # audio unit instead of stranding it for the life of the child; doing it
    # off to the side means that even if Pa_CloseStream ever does wedge, it
    # costs the parent nothing.
    _leaked.append(s)
    def _close(stream=s):
        try:
            stream.close()
        except Exception:
            pass
        finally:
            # Whether or not it raised, the close is over: holding the ref any
            # longer would only block every later PortAudio refresh.
            try: _leaked.remove(stream)
            except ValueError: pass
    threading.Thread(target=_close, daemon=True).start()


def _stop_locked():
    global _stream, _cap
    if _stream is not None:
        s = _stream
        _stream = None
        try:
            # Preserve graceful stopping. On CoreAudio, abort() uses the
            # same underlying stop/reset path and does not avoid its stalls.
            # Bluetooth's delivery tail has already elapsed in _do_stop.
            s.stop()
        except Exception as exc:
            if _cap is not None:
                _cap.fail(exc)
        _release(s)
    # After s.stop() no further callback can fire, so nothing more will be
    # appended and finish() sees the complete recording.
    cap = _cap
    _cap = None
    if cap is not None:
        return cap.finish()
    return ""

def _do_stop():
    # Outside the lock: the callback keeps appending meanwhile, and the
    # parent holds its own lock for the whole command, so no start can slip
    # in before this stop has finished.
    if _stream is not None and _tail > 0:
        time.sleep(_tail)
    with _lock:
        error = _stop_locked()
        return "err capture " + error if error else "ok"

def _reply(msg):
    _PROTO.write(msg + "\n")
    _PROTO.flush()

def _main():
    _reply("ready")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        cmd = parts[0]
        arg = parts[1] if len(parts) > 1 else ""
        if cmd == "start":
            resp = _do_start(arg)
        elif cmd == "stop":
            resp = _do_stop()
        elif cmd == "quit":
            with _lock:
                _stop_locked()   # no tail: nobody is mid-sentence at quit
            _reply("ok")
            break
        else:
            resp = "err unknown"
        _reply(resp)

_main()
"""


def _child_python() -> str:
    """
    Path to a Python interpreter that has sounddevice available.

    Inside the Scribe.app bundle, sys.executable resolves to the shared
    Homebrew Python and does NOT pick up the venv's site-packages when
    spawned as a subprocess. Point directly at the venv binary — pyvenv.cfg
    next to it makes site-packages discoverable automatically.
    """
    venv_py = APP_DIR / "venv" / "bin" / "python"
    if venv_py.exists():
        return str(venv_py)
    return sys.executable


class _RecordService:
    """
    Long-lived audio-capture subprocess.

    All PortAudio/CoreAudio state lives in the child. On any hang
    (Pa_StopStream, Pa_CloseStream, Pa_OpenStream), the parent SIGKILLs
    the child — this ALWAYS succeeds and causes the kernel to tear down
    the audio unit, which is the only reliable way to make the orange
    mic indicator disappear and to release the device for the next
    recording. The next recording spawns a fresh child, so no zombie
    state ever leaks between recordings.
    """

    CMD_TIMEOUT = 2.0     # seconds: how long to wait for a "ok"/"err"
    KILL_WAIT = 2.0       # seconds: how long to wait for SIGKILL to reap

    # Opening the input stream is the one command that is legitimately slow:
    # a cold or contended CoreAudio device routinely needs longer than
    # CMD_TIMEOUT, and treating that as "the service is sick" used to kill a
    # perfectly healthy child mid-open. The retry then paid the same cold
    # cost, blew the caller's watchdog budget and returned failure — which is
    # what made the mic indicator appear late, or not at all until the hotkey
    # was pressed a second time. Stop keeps the short timeout on purpose: a
    # hung stop must be SIGKILLed quickly or the mic is never released.
    #
    # The child now also waits for the first audio buffer and, failing that,
    # refreshes PortAudio and opens once more. Opens have been logged at up to
    # 3.7s, so two attempts plus their first-audio waits need this much room,
    # plus the child's AUDIBLE_TIMEOUT for a successful open.
    START_TIMEOUT = 14.0

    # Frames per PortAudio callback in the child. See BLOCKSIZE there.
    BLOCKSIZE = 512

    # Capture kept after the key comes up when the input is Bluetooth. See
    # BLUETOOTH_TAIL in the child. Spent inside the stop command, so the stop
    # timeout grows by the same amount.
    BLUETOOTH_TAIL = 0.4

    # Lines the protocol recognises. Anything else on the channel is library
    # chatter and must be skipped rather than mistaken for a response.
    _TOKENS = ("ok", "ready")

    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None
        self._lines: "queue.Queue[str | None]" = queue.Queue()
        self._lock = threading.Lock()
        # Warm-up runs on its own thread and must not be able to block, or
        # deadlock with, a press that arrives while it is in flight — hence
        # its own lock, held only to deduplicate warm-up threads.
        self._warm_lock = threading.Lock()
        self._warming: threading.Thread | None = None
        self._closed = False
        self._active: Recorder | None = None

    # -- lifecycle ----------------------------------------------------

    def _spawn(self) -> None:
        if self._proc is not None:
            self._terminate_child(self._proc)
            self._proc = None
        proc = subprocess.Popen(
            [_child_python(), "-u", "-c", _AUDIO_CHILD_SCRIPT,
             str(Recorder.SAMPLE_RATE), str(self.BLOCKSIZE),
             str(self.BLUETOOTH_TAIL)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        # One reader for the child's whole life, feeding a queue. A
        # thread-per-read would strand itself inside readline() whenever a
        # command timed out, and that stranded thread would later swallow a
        # response meant for the next command.
        self._lines = queue.Queue()
        threading.Thread(target=self._pump, args=(proc, self._lines),
                         daemon=True).start()
        # The child's stderr now carries PortAudio's chatter as well as its
        # own. Nobody reading it would let a noisy driver fill the pipe
        # buffer and block the child mid-callback, so drain it continuously
        # and keep the tail for diagnostics.
        self._errtail = collections.deque(maxlen=20)
        threading.Thread(target=self._pump_stderr, args=(proc, self._errtail),
                         daemon=True).start()
        line = self._await(timeout=5.0)
        if line != "ready":
            self._terminate_child(proc)
            raise RuntimeError(
                f"audio service did not start (got {line!r}); "
                f"stderr: {' | '.join(self._errtail)[:200]}"
            )
        self._proc = proc

    @staticmethod
    def _pump(proc: subprocess.Popen, q: "queue.Queue[str | None]") -> None:
        """Drain the child's protocol channel into `q` until it exits."""
        try:
            out = proc.stdout
            if out is not None:
                for raw in iter(out.readline, b""):
                    q.put(raw.decode(errors="replace").strip())
        except Exception:
            pass
        finally:
            q.put(None)   # EOF sentinel: the child is gone

    @staticmethod
    def _pump_stderr(proc: subprocess.Popen, tail) -> None:
        """Keep the child's stderr flowing so it can never block on a full pipe."""
        try:
            err = proc.stderr
            if err is not None:
                for raw in iter(err.readline, b""):
                    msg = raw.decode(errors="replace").rstrip()
                    if msg:
                        tail.append(msg)
                        print(f"[rec child] {msg}", file=sys.stderr)
        except Exception:
            pass

    def _await(self, timeout: float):
        """Next protocol response, skipping noise. None on timeout or EOF.

        Skipping rather than failing is what stops a stray line — a PortAudio
        warning that beat the child's fd redirect, a Python warning — from
        costing a healthy child a SIGKILL and the user a lost recording.
        """
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                line = self._lines.get(timeout=remaining)
            except queue.Empty:
                return None
            if line is None:
                return None
            if line in self._TOKENS or line.startswith(("err", "ok rate=")):
                return line
            print(f"[rec svc] ignoring stray output: {line[:120]!r}",
                  file=sys.stderr)

    # -- keeping a child warm -----------------------------------------

    def ensure_warm(self) -> None:
        """
        Make sure a live child is standing by, spawning one in the background
        if not. Returns immediately; never blocks the caller.

        This is the difference between a press that costs ~0.16s and one that
        costs ~0.60s or worse. Spawning the child means starting a Python
        interpreter, importing sounddevice and running Pa_Initialize, and
        that used to land squarely on the press path every time the previous
        recording ended with a SIGKILL — which is exactly the "hold the key
        and the mic indicator takes ages to show up, but the second press is
        fine" symptom: the second press was simply the one that found a warm
        child. Warming after the kill instead of before the next open moves
        that whole cost off the hot path.
        """
        if self._closed:
            return
        with self._warm_lock:
            if self._warming is not None and self._warming.is_alive():
                return
            self._warming = threading.Thread(target=self._warm, daemon=True)
            self._warming.start()

    def _warm(self) -> None:
        with self._lock:
            if self._closed:
                return
            if self._proc is not None and self._proc.poll() is None:
                return
            t0 = time.monotonic()
            try:
                self._spawn()
            except Exception as exc:
                print(f"[rec svc] warm-up failed: {exc}", file=sys.stderr)
                return
        print(f"[rec svc] warm child ready in {time.monotonic() - t0:.2f}s",
              file=sys.stderr)

    def _send(self, cmd: str, timeout: float):
        if self._proc is None or self._proc.poll() is not None:
            if cmd == "stop":
                return None
            self._spawn()
        try:
            assert self._proc is not None and self._proc.stdin is not None
            self._proc.stdin.write((cmd + "\n").encode())
            self._proc.stdin.flush()
        except Exception as exc:
            print(f"[rec svc] write failed: {exc}", file=sys.stderr)
            return None
        return self._await(timeout)

    def _terminate_child(self, proc: subprocess.Popen) -> None:
        proc.kill()
        proc.wait(timeout=self.KILL_WAIT)
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()

    def _kill(self) -> None:
        """Kill and reap the child before replacing it."""
        if self._proc is None:
            return
        self._terminate_child(self._proc)
        self._proc = None
        # Rebuild the standby child right away rather than leaving the next
        # press to pay for it. The warm thread takes the same lock we are
        # holding, so it can't race a start/stop already in progress: it
        # waits, then finds either a live child (no-op) or spawns one.
        self.ensure_warm()

    # -- public API ---------------------------------------------------

    def _accept_start(self, recorder: Recorder, response: str | None) -> bool:
        if response is None or not response.startswith("ok rate="):
            return False
        try:
            rate = int(response.removeprefix("ok rate="))
        except ValueError:
            return False
        if rate <= 0:
            return False
        recorder._sample_rate = rate
        self._active = recorder
        return True

    def start(self, recorder: Recorder, path: str, device: str = "") -> bool:
        """
        Begin capture to `path` (raw 16-bit mono PCM) from the input named
        `device`, or the system default when empty or not connected. Returns
        True on success.
        """
        cmd = f"start {path}\t{device}" if device else f"start {path}"
        with self._lock:
            if self._closed:
                return False
            if self._active is not None:
                self._stop_active()
            t0 = time.monotonic()
            warm = self._proc is not None and self._proc.poll() is None
            resp = self._send(cmd, timeout=self.START_TIMEOUT)
            if self._accept_start(recorder, resp):
                # The number to look at when "the mic icon took ages": this
                # is the whole press-to-capture cost, and whether the child
                # had to be built first.
                took = time.monotonic() - t0
                if took > 0.75 or not warm:
                    print(f"[rec svc] mic open took {took:.2f}s "
                          f"({'warm' if warm else 'COLD — had to spawn'})",
                          file=sys.stderr)
                return True

            # The child must not be left holding the device: it may still be
            # inside Pa_OpenStream and would go on recording into a file the
            # caller is about to delete, with the orange mic indicator stuck
            # on. SIGKILL is the only thing guaranteed to free it.
            alive = self._proc is not None and self._proc.poll() is None
            print(f"[rec svc] start got {resp!r}; killing child", file=sys.stderr)
            self._kill()

            # Retry only when the failure was cheap. A timeout means we have
            # already spent the caller's budget, and a second open would be
            # just as slow — better to fail now and let the next hotkey press
            # meet a warm device than to stack another wait on top.
            if resp is None and alive:
                return False
            try:
                resp = self._send(cmd, timeout=self.START_TIMEOUT)
            except Exception as exc:
                print(f"[rec svc] respawn start failed: {exc}", file=sys.stderr)
                resp = None
            if self._accept_start(recorder, resp):
                return True
            self._kill()  # a timed-out retry can still open the microphone
            return False

    def stop(self, recorder: Recorder) -> None:
        with self._lock:
            if self._active is recorder:
                self._stop_active()

    def _stop_active(self) -> None:
        # Caller owns the lock. A new start may get here before the previous
        # recording's finalizer: stop and flush that exact clip first.
        recorder = self._active
        self._active = None
        t0 = time.monotonic()
        resp = self._send("stop", timeout=self.CMD_TIMEOUT + self.BLUETOOTH_TAIL)
        if resp == "ok":
            took = time.monotonic() - t0
            if took > 0.75 + self.BLUETOOTH_TAIL:
                print(f"[rec svc] slow stop: {took:.2f}s", file=sys.stderr)
            return
        if resp and resp.startswith("err capture "):
            recorder.capture_error = resp.removeprefix("err capture ")
        else:
            recorder.orphaned = True
            recorder.capture_error = "The audio device stopped responding. The recording may be incomplete."
        print(f"[rec svc] {recorder.capture_error}", file=sys.stderr)
        self._kill()

    def shutdown(self) -> None:
        # Set before anything else: _kill() re-warms by default, and a
        # shutdown that keeps respawning children never finishes.
        self._closed = True
        with self._lock:
            if self._proc is None:
                return
            try:
                if self._proc.stdin is not None:
                    self._proc.stdin.write(b"quit\n")
                    self._proc.stdin.flush()
                try:
                    self._proc.wait(timeout=1.0)
                except Exception:
                    pass
            except Exception:
                pass
            self._kill()


# Module-level singleton. Spawned lazily on first recording.
_svc = _RecordService()


def prewarm_recorder() -> None:
    """
    Build the capture child ahead of time so the first hotkey press doesn't.

    Safe to call repeatedly and from any thread; returns immediately.
    """
    _svc.ensure_warm()


class Recorder:
    """
    Audio recorder with PortAudio running in a separate subprocess.

    Thin facade over _RecordService. Keeps the same .start() / .stop()
    API that scribe.py expects. The critical invariant: whether or not
    PortAudio hangs, stop() always returns in bounded time AND the
    microphone is always released by the end of stop() — via SIGKILL on
    the child when the graceful path times out. That is what makes the
    orange mic indicator actually disappear, and what lets the very next
    FN press start a new recording without a relaunch.
    """

    SAMPLE_RATE = 16000
    STOP_TIMEOUT = 3.0  # retained for API compatibility; unused in subprocess path

    def __init__(self) -> None:
        self._tmp_path: str | None = None
        self.started_at: datetime | None = None
        self._sample_rate = self.SAMPLE_RATE
        self.capture_error = ""
        # True when the service had to be SIGKILLed because it hung.
        # Whatever PCM made it to disk is still read and transcribed.
        self.orphaned: bool = False

    def start(self) -> None:
        tmp = tempfile.NamedTemporaryFile(
            suffix=".pcm", prefix="scribe-rec-", delete=False,
        )
        self._tmp_path = tmp.name
        tmp.close()
        self.started_at = _utc_naive(None)
        try:
            if not _svc.start(self, tmp.name, load_input_device()):
                raise RuntimeError("audio service failed to start recording")
        except BaseException:
            Path(tmp.name).unlink(missing_ok=True)
            self._tmp_path = None
            raise

    def stop(self, timeout: float | None = None) -> tuple[bytes, int]:
        _svc.stop(self)
        if self._tmp_path is None:
            return b"", 0
        path = Path(self._tmp_path)
        try:
            data = path.read_bytes()
        except OSError as exc:
            self.capture_error = f"Could not read recorded audio at {path}: {exc}"
            print(f"[rec] {self.capture_error}", file=sys.stderr)
            return b"", 0

        duration_ms = len(data) * 1000 // (2 * self._sample_rate)
        wav_bytes = b""
        if data:
            buf = io.BytesIO()
            with wave.open(buf, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(self._sample_rate)
                w.writeframes(data)
            wav_bytes = buf.getvalue()
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            print(f"[rec] Could not remove temporary audio at {path}: {exc}", file=sys.stderr)
        self._tmp_path = None
        return wav_bytes, duration_ms


# ---------- Whisper STT via Groq ------------------------------------------

GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
STT_MODEL = "whisper-large-v3-turbo"


class TranscriptionError(RuntimeError):
    """The audio could not be transcribed (network, API), as opposed to
    containing no speech."""


# Seconds to wait before each retry of a failed upload. Right after a wake the
# Wi-Fi is often still reconnecting and DNS fails outright ("nodename nor
# servname provided"); a few seconds later the same request goes through.
_STT_RETRY_DELAYS = (2.0, 4.0, 8.0)


_CLOUD_WORD = re.compile(r"\bcloud\b", re.IGNORECASE)
_LITERAL_CLOUD = re.compile(r"\bliteral\s+cloud\b", re.IGNORECASE)
_CLOUD_BRAND_BEFORE = re.compile(
    r"\b(?:google|amazon|aws|azure|microsoft|alibaba|oracle)\s+$",
    re.IGNORECASE,
)
_CLOUD_BEFORE = re.compile(
    r"(?:\b(?:google|icloud|amazon|aws|azure|microsoft|alibaba|oracle|"
    r"public|private|hybrid|multi|the|a|storm|rain|dark|white|fluffy|"
    r"cumulus|cumulonimbus|cirrus|stratus)\s+|"
    r"\b(?:in|to|from|on|into)\s+the\s+)$", re.IGNORECASE,
)
_CLOUD_AFTER = re.compile(
    r"^[\s-]+(?:computing|storage|infrastructure|hosting|hosted|provider|"
    r"providers|platform|platforms|service|services|server|servers|"
    r"deployment|migration|native|based|backup|backups|security|"
    r"architecture|engineer|engineering|costs|billing|resources|"
    r"function|functions|run|sql|console|formation|cover|"
    r"of|in\s+the\s+sky)\b", re.IGNORECASE,
)
_CLAUDE_AFTER = re.compile(
    r"^[\s-]+(?:code|cowork|opus|sonnet|haiku)\b", re.IGNORECASE,
)


def correct_dictation_terms(text: str) -> str:
    """Prefer Avi's frequent 'Claude', preserving local cloud contexts.

    Runs once before history/paste on both platforms. No model, network,
    or full-transcript topic inference: one mention of storage must not
    prevent a separate mention of Claude from being corrected.
    Say 'literal cloud' to force the ordinary word in any context.
    Plurals, compound words, and already-correct 'Claude' are untouched.
    """
    literal_spans = {m.end() - 5: m.start()
                     for m in _LITERAL_CLOUD.finditer(text)}

    def replace(match: re.Match) -> str:
        start, end = match.span()
        before, after = text[max(0, start - 60):start], text[end:end + 60]
        if start in literal_spans:
            return match.group()
        # Protect addresses, paths, and identifiers from prose corrections.
        if ((start and text[start - 1] in "/.@_-")
                or (end < len(text) and text[end] in "/@_")
                or re.match(r"^\.[A-Za-z0-9]", after)):
            return match.group()
        if _CLOUD_BRAND_BEFORE.search(before):
            return match.group()
        if _CLAUDE_AFTER.match(after):
            return "Claude"
        if _CLOUD_BEFORE.search(before) or _CLOUD_AFTER.match(after):
            return match.group()
        return "Claude"

    corrected = _CLOUD_WORD.sub(replace, text)
    return _LITERAL_CLOUD.sub(lambda m: m.group()[-5:], corrected)


def transcribe(wav_bytes: bytes, language: str | None = "en",
               raise_errors: bool = False) -> str:
    """
    Transcribe WAV bytes with Groq Whisper, of any length.

    Long recordings are downsampled and, if still too big for Groq's upload
    limit, sent in parts whose transcripts are joined. With `raise_errors`,
    any failed part raises, so the caller keeps the whole recording.
    """
    if not wav_bytes:
        return ""
    key = groq_api_key()
    if not key:
        if raise_errors:
            raise TranscriptionError("The Groq API key is missing.")
        return ""
    texts = [_transcribe_one(p, language, raise_errors, key).strip()
             for p in wav_upload_parts(wav_bytes)]
    return " ".join(t for t in texts if t)


def _transcribe_one(wav_bytes: bytes, language: str | None,
                    raise_errors: bool, key: str) -> str:
    """
    Transcribe one upload-sized WAV with Groq Whisper.

    Returns "" for no speech. A request that fails
    (after retrying transient network errors) also returns "" unless
    `raise_errors` is set, in which case TranscriptionError is raised so the
    caller can keep the audio instead of silently discarding it.
    """
    data = {
        "model": STT_MODEL,
        "response_format": "json",
        "temperature": "0",
    }
    # Omitting `language` lets Whisper auto-detect the spoken language.
    if language:
        data["language"] = language
    last: Exception | None = None
    for attempt, delay in enumerate((0.0,) + _STT_RETRY_DELAYS):
        if delay:
            time.sleep(delay)
        try:
            with httpx.Client(timeout=30.0) as c:
                r = c.post(
                    GROQ_URL,
                    headers={"Authorization": f"Bearer {key}"},
                    files={"file": ("rec.wav", wav_bytes, "audio/wav")},
                    data=data,
                )
                r.raise_for_status()
                result = r.json()
                if not isinstance(result, dict) or not isinstance(result.get("text"), str):
                    raise ValueError("Groq did not return a transcript field.")
                return correct_dictation_terms(result["text"].strip())
        except httpx.TransportError as exc:
            # Connection, DNS, timeouts: worth another go.
            last = exc
            print(f"[stt] attempt {attempt + 1}: {exc}", file=sys.stderr)
        except httpx.HTTPStatusError as exc:
            last = exc
            print(f"[stt] {exc}", file=sys.stderr)
            code = exc.response.status_code
            if code != 429 and code < 500:
                break   # bad key, bad request: retrying won't change it
        except Exception as exc:
            last = exc
            print(f"[stt] {exc}", file=sys.stderr)
            break
    if raise_errors:
        raise TranscriptionError(str(last) or type(last).__name__)
    return ""


UNSENT_DIR = CONFIG_DIR / "unsent-recordings"


def save_unsent_recording(wav_bytes: bytes, *, language: str | None = None,
                          when: datetime | None = None) -> Path:
    """Atomically publish a pending WAV with its capture time and language."""
    UNSENT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = _utc_naive(when).strftime("%Y%m%d-%H%M%S.%fZ")
    lang = language if language in SUPPORTED_STT_LANGS else "auto"
    path = UNSENT_DIR / f"scribe-{stamp}-{lang}-{uuid.uuid4().hex}.wav"
    _atomic_write(path, wav_bytes)
    return path


# Groq rejects uploads above 25 MB with "413 Payload Too Large". Recordings
# are 48 kHz 16-bit mono (~5.5 MB a minute), so anything past ~4.5 minutes
# fails. Whisper resamples to 16 kHz itself, so downsampling loses nothing.
STT_MAX_UPLOAD_BYTES = 24 * 1024 * 1024
_STT_RATE = 16000
# Parts of at most 10 minutes at 16 kHz (~19 MB) when even that is too big.
# Any length works: a 30-minute dictation goes up as three parts.
_STT_PART_SECONDS = 600


def wav_upload_parts(wav_bytes: bytes) -> list[bytes]:
    """The recording as one or more WAVs that each fit Groq's upload limit."""
    if len(wav_bytes) <= STT_MAX_UPLOAD_BYTES:
        return [wav_bytes]
    with wave.open(io.BytesIO(wav_bytes), "rb") as w:
        rate, width, chans = w.getframerate(), w.getsampwidth(), w.getnchannels()
        raw = w.readframes(w.getnframes())
    if width != 2:
        raise ValueError(f"unsupported sample width {width}")
    pcm = np.frombuffer(raw, dtype="<i2").astype(np.float32)
    if chans > 1:
        pcm = pcm.reshape(-1, chans).mean(axis=1)
    if rate > _STT_RATE:
        # Box filter as a cheap anti-alias low-pass, then resample.
        k = int(np.ceil(rate / _STT_RATE))
        if k > 1:
            pcm = np.convolve(pcm, np.ones(k, dtype=np.float32) / k, "same")
        n_out = int(len(pcm) * _STT_RATE / rate)
        pcm = np.interp(np.arange(n_out) * (rate / _STT_RATE),
                        np.arange(len(pcm)), pcm)
        rate = _STT_RATE
    pcm16 = np.clip(np.round(pcm), -32768, 32767).astype("<i2")
    parts = []
    for seg in _split_at_pauses(pcm16, rate):
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(seg.tobytes())
        parts.append(buf.getvalue())
    return parts


def _split_at_pauses(pcm16, rate: int) -> list:
    """Cut into parts of at most _STT_PART_SECONDS, each cut placed at the
    quietest 100 ms of the 30 s before the limit, so words aren't split."""
    limit, search, win = rate * _STT_PART_SECONDS, rate * 30, rate // 10
    parts, start = [], 0
    while len(pcm16) - start > limit:
        lo = start + limit - search
        zone = pcm16[lo:start + limit].astype(np.float32) ** 2
        n = len(zone) // win
        energy = zone[:n * win].reshape(n, win).mean(axis=1)
        cut = lo + int(np.argmin(energy)) * win + win // 2
        parts.append(pcm16[start:cut])
        start = cut
    parts.append(pcm16[start:])
    return parts


def wav_duration_ms(wav_bytes: bytes) -> int:
    with wave.open(io.BytesIO(wav_bytes), "rb") as w:
        return int(w.getnframes() * 1000 / w.getframerate())


RECOVERED_DIR = UNSENT_DIR / "recovered"
_UNSENT_NAME = re.compile(r"scribe-(\d{8}-\d{6}\.\d{6}Z)-([a-z]+)-[0-9a-f]{32}\.wav")


def list_unsent_recordings() -> list[Path]:
    """Saved recordings still waiting for a transcript, oldest first."""
    if not UNSENT_DIR.exists():
        return []
    return sorted(UNSENT_DIR.glob("scribe-*.wav"),
                  key=lambda p: (unsent_recorded_at(p) or datetime.min, p.name))


def unsent_recorded_at(path: Path) -> datetime | None:
    """UTC capture time, or the save time encoded by older Scribe versions."""
    try:
        match = _UNSENT_NAME.fullmatch(path.name)
        if match:
            return datetime.strptime(match[1], "%Y%m%d-%H%M%S.%fZ")
        local = datetime.strptime(path.stem, "scribe-%Y%m%d-%H%M%S")
    except ValueError:
        return None
    return local.astimezone(timezone.utc).replace(tzinfo=None)


def unsent_language(path: Path, default: str | None) -> str | None:
    match = _UNSENT_NAME.fullmatch(path.name)
    lang = match[2] if match else default
    return None if lang == "auto" else lang


def transcribe_unsent(path: Path, language: str | None) -> str:
    """Transcribe a saved recording, splitting it to fit the upload limit.

    Raises TranscriptionError if any part fails, so nothing half-done is
    treated as recovered.
    """
    wav_bytes = path.read_bytes()
    if not wav_bytes:
        raise TranscriptionError("The saved recording is empty.")
    return transcribe(wav_bytes, language=language, raise_errors=True).strip()


def mark_recovered(path: Path) -> Path:
    """Move a transcribed recording aside (kept, not deleted)."""
    RECOVERED_DIR.mkdir(parents=True, exist_ok=True)
    dest = RECOVERED_DIR / path.name
    path.replace(dest)
    for old in sorted(RECOVERED_DIR.glob("scribe-*.wav"))[:-20]:
        try:
            old.unlink()
        except Exception:
            pass
    return dest


# Whisper is famous for hallucinating these on silent / noisy clips.
_JUNK = {
    "you", "thanks", "thankyou", "bye", "okay", "ok",
    "thanksforwatching", "subscribe", "thanksforwatchingthevideo",
    "pleasesubscribe", "music",
}


def is_garbage(text: str) -> bool:
    if not text.strip():
        return True
    norm = "".join(ch for ch in text.lower() if ch.isalnum())
    return norm in _JUNK


# ---------- PortAudio hard reset ------------------------------------------

def reset_portaudio() -> bool:
    """
    No-op kept for import compatibility.

    Previously the parent process owned PortAudio and this function
    cycled the library after a hang. Since Recorder now runs PortAudio
    in a subprocess, recovery is handled by SIGKILLing that subprocess —
    which is what _RecordService does on a stop-timeout. There's no
    parent-side PortAudio state to reset anymore.
    """
    return True
