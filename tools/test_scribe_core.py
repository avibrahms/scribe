"""Offline dictation tests. The recorder child runs with a simulated input device."""
import importlib.util
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch
import wave


CORE_PATH = Path(__file__).resolve().parents[1] / "scribe_core.py"
FAKE_DEVICE = """
from pathlib import Path
import os, time, types

root = Path(os.environ["SCRIBE_TEST_DEVICE"])

def query_devices(*args):
    return {"default_samplerate": 16000}
def _initialize(): pass
def _terminate(): pass

class InputStream:
    def __init__(self, samplerate, callback, **kwargs):
        self.callback = callback
        self.samplerate = samplerate
        if (root / "retry").exists():
            with (root / "attempts").open("a") as f:
                f.write("x")
            if len((root / "attempts").read_bytes()) <= 2:
                raise RuntimeError("device unavailable")
    def start(self):
        if (root / "retry").exists():
            (root / "retry-pid").write_text(str(os.getpid()))
            time.sleep(2)
        (root / "stream-active").touch()
        self.callback(b"ab"*512, 512, None, types.SimpleNamespace(input_overflow=False))
    def stop(self):
        (root / "stream-active").unlink(missing_ok=True)
    def close(self): pass
"""


class DictationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        # Import a separate core instance so this suite cannot initialize
        # PortAudio or inspect the real user's settings, even during discovery.
        spec = importlib.util.spec_from_file_location("isolated_scribe_core", CORE_PATH)
        self.core = importlib.util.module_from_spec(spec)
        with patch.object(Path, "home", return_value=self.root), \
             patch.dict(os.environ, {"APPDATA": temp.name, "XDG_CONFIG_HOME": temp.name}):
            spec.loader.exec_module(self.core)

    def use_recorder_child(self):
        (self.root / "sounddevice.py").write_text(FAKE_DEVICE)
        env = patch.dict(os.environ, {"PYTHONPATH": str(self.root),
                                      "SCRIBE_TEST_DEVICE": str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        tmp = patch.object(tempfile, "tempdir", str(self.root))
        tmp.start()
        self.addCleanup(tmp.stop)
        child_python = patch.object(self.core, "_child_python", return_value=sys.executable)
        child_python.start()
        self.addCleanup(child_python.stop)
        svc = self.core._svc
        svc.BLUETOOTH_TAIL = 0
        self.addCleanup(svc.shutdown)
        return svc

    def test_delayed_stop_reads_its_clip_and_leaves_next_stream_running(self):
        self.use_recorder_child()
        first, second = self.core.Recorder(), self.core.Recorder()
        first.start()
        second.start()
        first_wav, duration = first.stop()
        self.assertTrue((self.root / "stream-active").exists())
        self.assertEqual(duration, 32)
        with wave.open(io.BytesIO(first_wav)) as reader:
            self.assertEqual(reader.readframes(512), b"ab" * 512)
        second_wav, _ = second.stop()
        self.assertTrue(second_wav)
        self.assertFalse((self.root / "stream-active").exists())

    def test_slow_retry_reaps_the_child_before_reporting_failure(self):
        svc = self.use_recorder_child()
        svc.START_TIMEOUT = 0.3
        (self.root / "retry").touch()
        with self.assertRaisesRegex(RuntimeError, "failed to start"):
            self.core.Recorder().start()
        pid = int((self.root / "retry-pid").read_text())
        if sys.platform != "win32":
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
        self.assertFalse((self.root / "stream-active").exists())
        self.assertEqual(list(self.root.glob("scribe-rec-*.pcm")), [])

    def test_disk_write_error_reaches_recorder_with_partial_audio(self):
        self.use_recorder_child()
        # Fail after writing a prefix of a callback into the child's PCM file.
        inject = """
import builtins
_open_file = builtins.open
class FullDisk:
    def __init__(self, file): self.file = file
    def write(self, chunk):
        self.file.write(chunk[:8])
        raise OSError(28, "Disk full")
    def flush(self): self.file.flush()
    def close(self): self.file.close()
def open(path, mode):
    return FullDisk(_open_file(path, mode))
"""
        self.core._AUDIO_CHILD_SCRIPT = self.core._AUDIO_CHILD_SCRIPT.replace(
            "def _do_start(arg):", inject + "\ndef _do_start(arg):")
        rec = self.core.Recorder()
        rec.start()
        wav, _ = rec.stop()
        self.assertIn("Disk full", rec.capture_error)
        with wave.open(io.BytesIO(wav)) as reader:
            self.assertEqual(reader.getnframes(), 4)

    def test_recovery_preserves_every_pending_recording_and_language(self):
        when = datetime(2026, 5, 1, 12, 34, 56, 789)
        paths = [self.core.save_unsent_recording(bytes([i]), when=when, language="fr")
                 for i in range(21)]
        self.assertCountEqual(self.core.list_unsent_recordings(), paths)
        self.assertEqual([p.read_bytes() for p in paths], [bytes([i]) for i in range(21)])
        self.assertEqual(self.core.unsent_recorded_at(paths[0]), when)
        self.assertEqual(self.core.unsent_language(paths[0], "en"), "fr")
        auto = self.core.save_unsent_recording(b"audio", language="auto")
        self.assertIsNone(self.core.unsent_language(auto, "fr"))
        old = Path("scribe-20260501-123456.wav")
        self.assertEqual(self.core.unsent_language(old, "de"), "de")
        self.assertEqual(self.core.unsent_recorded_at(old),
                         when.replace(microsecond=0).astimezone(self.core.timezone.utc)
                         .replace(tzinfo=None))

    def test_failed_recovery_write_leaves_no_pending_file(self):
        with patch.object(os, "fsync", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.core.save_unsent_recording(b"audio")
        self.assertEqual(list(self.core.UNSENT_DIR.iterdir()), [])

    def test_history_orders_by_recording_time_and_recovery_is_idempotent(self):
        now = datetime(2026, 5, 1, 13)
        self.core.append_history("most recent", 1000, when=now)
        old = now - timedelta(hours=1)
        for _ in range(2):
            self.core.append_history("recovered", 1000, when=old, recording_id="id")
        self.assertEqual([r["text"] for r in self.core.load_history()],
                         ["most recent", "recovered"])
        self.assertEqual(self.core.load_history(1)[0]["text"], "most recent")
        self.assertEqual(self.core.load_history(0), [])

    def test_speech_filter_keeps_digits_symbols_and_single_letter_words(self):
        for text in ("42", "123-456", "/", "I", "à", "OK 42"):
            self.assertFalse(self.core.is_garbage(text), text)
        self.assertTrue(self.core.is_garbage(" "))
        self.assertTrue(self.core.is_garbage("Thanks for watching."))

    def test_recovery_requires_a_key_and_an_explicit_transcript_field(self):
        with patch.object(self.core, "groq_api_key", return_value=""):
            with self.assertRaisesRegex(self.core.TranscriptionError, "key"):
                self.core.transcribe(b"audio", raise_errors=True)
        client = MagicMock()
        response = client.return_value.__enter__.return_value.post.return_value
        with patch.object(self.core, "groq_api_key", return_value="test"), \
             patch.object(self.core.httpx, "Client", client):
            response.json.return_value = {"message": "unavailable"}
            with self.assertRaisesRegex(self.core.TranscriptionError, "transcript field"):
                self.core.transcribe(b"audio", raise_errors=True)
            response.json.return_value = {"text": ""}
            self.assertEqual(self.core.transcribe(b"audio", raise_errors=True), "")

    def test_damaged_settings_keep_original_and_restore_last_good(self):
        self.core.save_cfg({"stt_language": "fr"})
        self.core.CONFIG_FILE.write_text('{"bad":')
        self.core.sync_speak_settings()
        self.assertEqual(self.core.load_stt_language(), "fr")
        damaged, = self.core.CONFIG_FILE.parent.glob("config.json.damaged-*")
        self.assertEqual(damaged.read_text(), '{"bad":')
        self.core.SETTINGS_FILE.write_text("[]")
        self.core.sync_speak_settings()
        self.assertEqual(len(list(self.core.SETTINGS_FILE.parent.glob("settings.json.damaged-*"))), 1)


if __name__ == "__main__":
    unittest.main()
