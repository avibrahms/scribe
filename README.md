# Scribe

**A free, local, cross-platform menubar/tray app for push-to-talk dictation and text-to-speech. A drop-in replacement for [Wispr Flow](https://wisprflow.ai/).**

Hold a modifier key anywhere on your computer, speak, release → the transcript pastes into whatever text field you're looking at. Miss the text field? Press `⌃⌘V` (macOS) or `Ctrl+Alt+V` (Windows) to paste the last transcript again. Every transcript is kept in a scrollable history you can copy from.

Dictation sends the full recording to Groq for transcription, splitting long recordings into smaller uploads. Read-aloud sends the text you choose to the selected speech service. On macOS, Speechify can fall back to Microsoft Edge, and Edge can fall back to the Mac’s local voice.

**Supported:** macOS 12+ · Windows 10+

## Why I built it

Wispr Flow is great, but it's **$12/month**, proprietary, and sends your audio and transcripts to their servers. Scribe does the same core job — push-to-talk dictation with automatic paste — for $0, in ~1000 lines of Python you can read in one sitting.

| | Wispr Flow | Scribe |
|---|---|---|
| Push-to-talk anywhere | ✓ | ✓ |
| Auto-pastes into focused field | ✓ | ✓ |
| Transcript history | ✓ | ✓ |
| Multi-language dictation | ✓ | ✓ (Whisper-large-v3-turbo) |
| TTS read-aloud | ✗ | ✓ (Speechify or Microsoft Edge voices) |
| Per-language TTS voice | ✗ | ✓ (auto-detected, offline) |
| Clipboard preserved during paste | — | ✓ (macOS: full; Windows: text) |
| Open source | ✗ | ✓ (MIT) |
| Cost | $12 / month | **$0** |

## How it works

- **STT (dictation)**: hold a modifier key (default: Right ⌥/Alt) → record via `sounddevice` → send WAV to **Groq's free Whisper API** (`whisper-large-v3-turbo`) → snapshot the clipboard → paste the transcript → restore your clipboard.
- **Claude / cloud**: before saving or pasting, a local correction prefers **Claude** for ambiguous singular “cloud,” including “cloud code” → “Claude code.” Common cloud computing/weather phrases (such as “cloud storage,” “Google Cloud,” and “a cloud”) and addresses stay intact. Say **“literal cloud”** to force “cloud”; “literal” is removed. These lightweight English context rules add no API calls and cannot resolve every homophone perfectly.
- **TTS (read-aloud)**: any selected text → choose your engine from the menu (**TTS Engine**):
  - **Speechify** — `simba-3.5`: very natural voices, native to each language (Harper, Wyatt, Beatrice, Isabelle, Romain, …). Needs a Speechify API key (create one at platform.speechify.ai, set it via *Set Speechify API key…*); the free plan covers 333K characters a month and pauses until the next month once they are used.
  - **Microsoft Edge** (default) — free, unlimited Edge neural voices (Ava, Andrew, Brian, Emma, William, Sonia, Natasha, Denise, Elvira, Katja, Elsa, etc.), no API key.

  The engine can differ by language: *TTS Engine* lists each language (English, French, Spanish, German, Italian) with its own engine choice — for example Edge for French and Speechify for English — plus *Default — other or unclear language* for everything else. A language never given its own engine follows the default, and the ⌃D/⌃X helpers pick the same engine as the app (`bin/tts_engine.py`).

  The engines and per-engine voice are remembered across relaunch. Keys are stored only in the gitignored `.env` and a `0600` file under `~/.config/speak-selection/` — never committed.
- **Per-language voices**: the language of the text is detected before it is spoken, and each language uses the voice you picked for it — Henri for French, William for English, and so on, per engine. Set them under *Voice* in either engine's tuning menu: pick a voice inside a language's submenu and the ✓ stays there. A language you never pick still gets its own default voice, so every language submenu always shows a ✓ on the voice it will actually use — on Edge that is a voice of the matching locale (Spanish text is read by a Spanish voice, never by whatever the global default happens to be), and on Speechify it is Speechify's first pick for that language. Only genuinely unidentifiable text falls through to *Default — when language is unclear*, and *Auto-detect language* turns the whole thing off.

  Detection is offline and dependency-free (`bin/tts_lang.py`) — no text is sent anywhere to identify it. It covers the languages Scribe ships voices for (English, French, Spanish, German, Italian) and deliberately answers "unsure" rather than guessing, in which case the default voice is used. The app and the standalone ⌃D/⌃X helpers share the one detector, so both pick the same voice for the same text. macOS only for now — the Windows tray app keeps the single-voice behaviour.
- **Read aloud never goes silent**: when an engine can't speak, the next one takes over and a notification says why. Speechify (no key, the month's free characters used up, no network) hands the unread text to Edge. Edge tries every Microsoft endpoint, starting with the last one that worked; if Microsoft refuses them all (it changes its protocol every few months), the helper upgrades its own `edge-tts` — at most once an hour — and tries again. When even that fails, the Mac's built-in voice reads the text, in the text's language (`bin/tts_fallback.py`, macOS only). A *Read aloud failed* notification only appears when nothing at all could speak.
- **No stops in the middle of a word**: about one connection in thirty to Microsoft lands on a slow server that sends audio slower than the voice speaks. The Edge helper therefore cuts the text into groups of whole sentences, fetches two of them at a time ahead of the voice, and gives the player a group only once all of it has arrived: the voice can pause between two sentences, never inside a word. A connection that is slow to start or to finish is raced by a fresh one. Each read leaves one line in `~/.config/speak-selection/read-aloud.log` (time to first sound, pauses, raced and failed connections). `python3 tools/test_tts_buffer.py` covers the cutting, the order and the race.
- **A quick start**: loading the Edge library takes the helper 0.2 s, so each read leaves one standby process behind that has it loaded and reads the next text. It is replaced after each read, uses about 50 MB, and exits after 10 minutes without a read; the next read then loads the library itself.
- **The first words are heard**: between reads the audio output sleeps, and a Bluetooth headset plays nothing for about its first second of sound, so the first two or three words of every read used to be lost. Each read (Speechify, Edge, or the Mac's own voice) now starts a silent player the moment it begins, while the voice is still being fetched, and the voice starts once the output has been running for 1 s (0.3 s on the Mac's own speakers, no wait when something is already playing). The silent player stops with the read, and a Stop stops it too (`bin/tts_proc.py`). `python3 tools/test_tts_wake.py` covers it.
- **Stop only stops a read**: ⌃S is seen in every app, so Stop first looks whether anything is being read and stays silent otherwise. The file that names the read in progress is checked against the running processes before anything is killed, so a leftover one can never stop another program.
- **Read the way a person would**: before any engine speaks, the text is prepared for the ear (`bin/tts_text.py`, shared by both helpers). Markdown and URLs are tidied, `3s` / `500ms` / `1h30` are read as "3 seconds", "500 milliseconds", "1 hour 30" (in the text's language; "the 80s" stays a decade), and arrows (`->`, `→`, `⇒`, `➤`, …), emoji and bullets between words become a short pause instead of running the words together; `↑`/`↓` read as "up"/"down", and `⌘⇧V` as "Command Shift V". "AVI" is read as the name Avi, never spelled out, and short English acronyms are said as letters, "AI’s" as "A.I.’s", where the voice used to say "Ari’s"; short words in capitals ("NOT", "OK") and shouted lines are left alone. Tables are read so they can be followed with your eyes closed: first their size and columns ("Table with 3 rows. Columns: Free, Pro, and Enterprise."), then each row starting with its name ("Support. Free, no. Pro and Enterprise, yes."). The voice pauses between pairs, not inside one, and with Edge a real silence (0.7 s on top of the voice's own pause) separates rows; neighbouring columns with the same value are said once, a numbered row reads as "Step 1", and a ✓/✗ cell reads as "yes"/"no". `python3 tools/tts_table_check.py` times your Edge voices to confirm those pauses still fall in the right places, and that the copies in `~/bin` the hotkey runs match the repository (run `./install-read-aloud.sh` after a change). File paths are read the way a person dictates one, with a short pause on each side: `~/bin/app.py` is "home slash bin slash app dot PY" (`/Users/<you>` is "home" too, `C:\Users` is "C drive backslash Users"), where Edge used to say nothing or "or" for each slash. Fractions and pairs such as 24/7, and/or, km/h and dates are left to the voice, which reads them well. A symbol that is itself the subject is read by name: "starts with /, ~ or ." is "starts with slash, tilde or dot" (it used to come out as "starts with, or"), while prose like "and / or" or "5 + 3" is left alone, and "5 * 3" is "5 times 3". Headings and list items get a full stop, so a list isn't read as one long sentence.
- **Hotkey observation**: a listen-only global key watcher (`CGEventTap` on macOS, `pynput` on Windows) — never intercepts or blocks keystrokes.
- **Persistence**: auto-starts at login (`launchd` on macOS, Startup-folder shortcut on Windows).

## Repo layout

```
scribe_core.py            — platform-agnostic: audio, transcription, history, voices
scribe.py                 — macOS entry (rumps / AppKit / Quartz)
scribe_windows.py         — Windows entry (pystray / pynput / pyperclip)
bin/tts_lang.py           — offline language detector, shared by the app + helpers
bin/tts_proc.py           — one read at a time: the stop logic shared by the helpers, and waking the audio output
bin/tts_fallback.py       — fallbacks shared by the helpers (Mac voice, notifications)
bin/tts_text.py           — text preparation shared by the helpers (tables, symbols, units)
bin/edge-tts-stream       — standalone Edge TTS helper (⌃D / ⌃X Quick Actions)
bin/speechify-tts-stream  — standalone Speechify TTS helper
bin/tts_engine.py         — picks the engine for a text's language (used by speak-selection.sh)
bin/speak-selection.sh    — routes the Quick Actions to the selected engine
setup.py                  — macOS .app build recipe (py2app)
install.sh                — macOS installer
install-read-aloud.sh     — installs/updates the helpers in ~/bin and the Quick Actions
services/                 — the Quick Actions the ⌃D / ⌃X / ⌃S shortcuts are bound to
install.bat               — Windows installer
Launch Scribe.command     — macOS launcher (alternative to .app)
Scribe.bat                — Windows launcher
requirements.txt          — shared deps
requirements-mac.txt      — macOS-only deps
requirements-windows.txt  — Windows-only deps
```

Both OS entry points import from `scribe_core`, so logic fixes land in one place.

---

## macOS install

**Requirements:**
- macOS 12 (Monterey) or newer — Scribe uses `CGEventTap`, `NSPasteboard`, `NSEvent`.
- Python 3.11+ (tested on 3.12). `brew install python@3.12`.
- A free Groq API key from [console.groq.com/keys](https://console.groq.com/keys).

```bash
git clone https://github.com/avibrahms/scribe.git ~/Applications/Scribe
cd ~/Applications/Scribe
./install.sh
```

`install.sh` will:
1. Create a `venv/` and install `requirements.txt` + `requirements-mac.txt`.
2. Prompt for your Groq API key and write it to `.env` (gitignored, `chmod 600`).
3. Build `Scribe.app` via `py2app`, ad-hoc signed as `com.avi.scribe`, install to `~/Applications/Scribe.app`.
4. Install a `launchd` agent so it starts at login and restarts after a crash. **Quit Scribe** keeps it closed until you start it again or log in again.
5. Install the read-aloud helpers in `~/bin` and the ⌃D / ⌃X / ⌃S Quick Actions (`install-read-aloud.sh`; needs `pipx`, and `sox` for playback).
6. Open the Input Monitoring pane so you can grant the first permission.

After install, look for 🎙 in your menubar.

### macOS permissions (one-time)

Scribe needs three standard permissions under **System Settings → Privacy & Security**:

- **Input Monitoring** — to observe the push-to-talk hotkey
- **Accessibility** — to synthesize ⌘V and paste the transcript
- **Microphone** — to record

Because Scribe is a signed bundle with a stable identifier, you grant these **once** — they persist across reboots, relaunches, and Python upgrades.

---

## Windows install

**Requirements:**
- Windows 10 or 11.
- Python 3.11+ from [python.org/downloads](https://www.python.org/downloads/) — **during install, tick "Add python.exe to PATH".**
- A free Groq API key from [console.groq.com/keys](https://console.groq.com/keys).

**Install:**
1. Download the repo as a ZIP (green *Code* button → *Download ZIP*) and extract it somewhere like `C:\Scribe\`. (Or `git clone` if you have Git installed.)
2. Open the extracted folder in File Explorer.
3. Double-click **`install.bat`**.
4. When prompted, paste your Groq API key and press Enter.
5. Scribe launches and pins itself to start at login.

Look for the mic icon in the **system tray** (bottom-right of the taskbar). Windows hides tray icons by default — click the `^` chevron and drag Scribe out to make it permanently visible.

### Windows permissions

Windows has no TCC/permissions system to grant — Scribe just works. Caveats:

- **Antivirus**: some AV products (Defender, Kaspersky) may flag `pynput` as a keylogger the first time it observes a key. This is a false positive — `pynput` only watches for your hotkey locally and never sends anything anywhere. Whitelist `pythonw.exe` in your repo's `venv\Scripts\` if it gets blocked.
- **Microphone**: Windows 10/11 may prompt the first time Scribe records. Allow it under Settings → Privacy & security → Microphone.

---

## Usage (both OSes)

- **Dictate**: hold your chosen hotkey → speak → release. Transcript pastes where your cursor is.
- **Re-paste the last transcript**: `⌃⌘V` on macOS, `Ctrl+Alt+V` on Windows.
- **Change hotkey**: tray menu → *Dictation Hotkey*. Options differ slightly per OS (macOS has Fn/🌐 + left/right modifiers; Windows has left/right Alt/Ctrl/Shift/Win).
- **Change dictation language**: tray menu → *Dictation Language*.
- **Choose the microphone** (macOS): menu → *Microphone*. The choice is kept even when macOS makes a reconnecting Bluetooth headset the default input again; *System default* follows macOS. A Bluetooth mic needs a moment to wake up, so wait for 🔴 before speaking, and Scribe keeps listening 0.4s after you release the key to catch the words still on their way. Built-in and USB mics get neither delay.
- **Speak text aloud on Mac** using *Read selected text*, *Read copied text* or *Test Voice*. The installer also adds Quick Actions for ⌃D (selection), ⌃X (clipboard) and ⌃S (stop). Assign their shortcuts once in System Settings → Keyboard → Keyboard Shortcuts → Services. The Windows tray includes *Test Voice*.
- **Set a voice per language**: tray menu → *Speechify TTS — tuning* or *Microsoft Edge TTS — tuning* → *Voice* → pick a voice inside a language's submenu.
- **Browse history**: tray menu → *History*. Click any entry to copy it.
- **Recover a Mac dictation** from *History → Recover failed recordings*. Scribe also retries saved recordings automatically. A recovered transcript appears at its original recording time, using the language selected when you dictated it.

## File locations

| | macOS | Windows |
|---|---|---|
| Config + history | `~/.config/scribe/` | `%APPDATA%\scribe\` |
| `.env` (API key) | repo dir, `chmod 600` | repo dir |
| Auto-start | `~/Library/LaunchAgents/com.avi.scribe.plist` | `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\Scribe.lnk` |

## Privacy

- Audio: sent to `api.groq.com` for transcription. Groq's policy is on [their site](https://groq.com/privacy-policy/).
- TTS text: sent to the selected engine — Microsoft's Edge read-aloud endpoint (free) or Speechify's `api.speechify.ai` (when the Speechify engine is selected).
- TTS language detection runs entirely on your machine (`bin/tts_lang.py`, no dependencies, no network) — text is never sent anywhere just to identify its language.
- Nothing else leaves your machine. No analytics, no crash reporting, no phone-home.
- Transcript history is stored locally as plain JSON Lines — easy to grep or delete.
- On Mac, a failed upload is saved under `~/.config/scribe/unsent-recordings/`. Pending recordings stay there until recovered. Scribe keeps the latest 20 recovered audio files in the `recovered/` subdirectory. Clear History removes the transcript history and redacts old transcript entries in the app log.

## Uninstall

**macOS:**
```bash
launchctl bootout gui/$(id -u)/com.avi.scribe
rm -rf ~/Applications/Scribe ~/Applications/Scribe.app
rm -f ~/Library/LaunchAgents/com.avi.scribe.plist
rm -rf ~/.config/scribe
```

**Windows:** delete the Scribe folder, then delete the Startup shortcut:
```
%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\Scribe.lnk
%APPDATA%\scribe\
```

## Contributing cross-platform changes

All shared logic goes in `scribe_core.py`. If you add a feature:

- If it's pure logic (audio, networking, history, config) → `scribe_core.py`, used by both.
- If it's UI / global hotkey / paste / clipboard → per-OS file (`scribe.py` or `scribe_windows.py`).
- If it's a new OS port → add `scribe_<os>.py` and a matching `requirements-<os>.txt`.

## License

MIT — see [LICENSE](LICENSE). Do whatever you want with it.

## Acknowledgements

- [rumps](https://github.com/jaredks/rumps) — the macOS menubar framework.
- [pystray](https://github.com/moses-palmer/pystray) — the cross-platform tray framework (used on Windows).
- [pynput](https://github.com/moses-palmer/pynput) — cross-platform keyboard observation.
- [edge-tts](https://github.com/rany2/edge-tts) — Microsoft Edge read-aloud voices, no API key.
- [Groq](https://groq.com/) — fast, free Whisper inference.
- [Wispr Flow](https://wisprflow.ai/) — the commercial product that inspired this one.
