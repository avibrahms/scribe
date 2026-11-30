"""Mac client regression tests; no live clipboard, keyboard, audio, or network."""
import contextlib
import io
import os
import queue
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


@unittest.skipUnless(sys.platform == "darwin", "macOS client")
class MacClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        cls.addClassCleanup(sys.path.pop, 0)
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        with patch.object(Path, "home", return_value=Path(temp.name)):
            import scribe_core
            with patch.object(scribe_core, "load_dotenv"):
                import scribe
        cls.mac = scribe

    def setUp(self):
        m = self.mac
        self.notify = self.enter(m.rumps, "notification")
        self.enter(m, "callAfter", side_effect=lambda fn, *args: fn(*args))
        self.wav = bytes(44) + bytes([1]) * 100
        self.rec = SimpleNamespace(started_at=datetime(2026, 1, 1), capture_error="")
        self.clip = m._Dictation("fr")

        class Client:
            pass
        for name in ("_on_fn_change", "_save_for_recovery", "_deliver", "_show_clip",
                     "_capture", "_capture_loop", "_delivery_loop", "_recover_unsent"):
            setattr(Client, name, getattr(m.ScribeApp, name))
        self.app = Client()
        self.app._quitting = False
        self.app._lang = "fr"
        self.app._held_clip = self.app._latest_clip = None
        self.app._rec_lock = threading.Lock()
        self.app._captures, self.app._deliveries = queue.Queue(), queue.Queue()
        self.app._frontmost_bundle = lambda: "test"
        self.app._maybe_prepend_space = lambda text, bundle: text
        self.app._record_paste = Mock()
        self.app._refresh_history_menu = Mock()
        self.app.status_item = SimpleNamespace(title="")
        self.app.hotkey_id = "right_option"
        for name in ("OPENING_TITLE", "REC_TITLE", "BUSY_TITLE", "IDLE_TITLE"):
            setattr(self.app, name, getattr(m.ScribeApp, name))

    def enter(self, target, name, **kwargs):
        p = patch.object(target, name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def test_failed_upload_and_failed_backup(self):
        m = self.mac
        self.enter(m, "groq_api_key", return_value="test")
        self.enter(m, "transcribe", side_effect=RuntimeError("offline"))
        save = self.enter(m, "save_unsent_recording", side_effect=OSError("disk full"))
        status = self.app._deliver(self.clip, self.rec, self.wav, 1000)
        self.assertIn("could not be saved", status)
        save.assert_called_once_with(self.wav, language="fr", when=self.rec.started_at)
        self.assertIn("disk full", self.notify.call_args.args[-1])

    def test_unreadable_key_settings_still_save_audio(self):
        self.enter(self.mac, "groq_api_key", side_effect=PermissionError("unreadable key settings"))
        save = self.enter(self.mac, "save_unsent_recording")
        result = self.app._deliver(self.clip, self.rec, self.wav, 1000)
        self.assertEqual(result, "Recording saved for recovery")
        save.assert_called_once_with(self.wav, language="fr", when=self.rec.started_at)

    def test_capture_and_publication_stay_ordered_while_upload_is_slow(self):
        m, app = self.mac, self.app
        started = [threading.Event(), threading.Event()]
        first_upload = threading.Event()
        finish_upload = threading.Event()
        order = []
        recordings = []
        for i, word in enumerate(("first", "second")):
            rec = SimpleNamespace(started_at=self.rec.started_at, capture_error="")
            def start(index=i, name=word):
                order.append("start " + name)
                started[index].set()
            def stop(name=word):
                order.append("stop " + name)
                return bytes(44) + name.encode(), 1000
            rec.start, rec.stop = start, stop
            recordings.append(rec)
        self.enter(m, "Recorder", side_effect=recordings)
        self.enter(m, "prewarm_recorder")
        self.enter(m, "groq_api_key", return_value="test")
        def transcribe(wav, **kwargs):
            word = wav[44:].decode()
            if word == "first":
                first_upload.set()
                if not finish_upload.wait(3):
                    raise AssertionError("first upload did not unblock")
            return word
        self.enter(m, "transcribe", side_effect=transcribe)
        hist = self.enter(m, "append_history")
        paste = self.enter(m, "paste_text")

        # A finite input queue drives the same loops used by the menu app.
        sentinel = object()
        def run_loop(loop, q):
            get = q.get
            def next_job():
                item = get()
                if item is sentinel:
                    raise StopIteration
                return item
            with patch.object(q, "get", next_job):
                with contextlib.suppress(StopIteration):
                    loop()
        captures = threading.Thread(target=run_loop, args=(app._capture_loop, app._captures), daemon=True)
        delivery = threading.Thread(target=run_loop, args=(app._delivery_loop, app._deliveries), daemon=True)
        captures.start()
        delivery.start()
        try:
            app._on_fn_change(True)
            self.assertTrue(started[0].wait(2))
            app._on_fn_change(False)
            self.assertTrue(first_upload.wait(2))
            app._on_fn_change(True)
            self.assertTrue(started[1].wait(2))
            old = self.clip
            app._show_clip(old, app.IDLE_TITLE, "old completion")
            self.assertNotEqual(app.status_item.title, "old completion")
            app._on_fn_change(False)
            finish_upload.set()
        finally:
            app._on_fn_change(False)
            finish_upload.set()
            app._captures.put(sentinel)
            captures.join(3)
            app._deliveries.put(sentinel)
            delivery.join(3)
        self.assertFalse(captures.is_alive() or delivery.is_alive())
        self.assertEqual(order, ["start first", "stop first", "start second", "stop second"])
        self.assertEqual([c.args[0] for c in hist.call_args_list], ["first", "second"])
        self.assertEqual([c.args[0] for c in paste.call_args_list], ["first", "second"])

    def test_release_during_cold_open_stops_without_uploading_late_audio(self):
        rec = Mock()
        rec.start.side_effect = self.clip.released.set
        rec.stop.return_value = self.wav, 900
        self.enter(self.mac, "Recorder", return_value=rec)
        self.enter(self.mac, "prewarm_recorder")
        self.app._capture(self.clip)
        rec.stop.assert_called_once_with()
        self.assertTrue(self.app._deliveries.empty())

    def test_crossed_modifier_release_and_reconfigure(self):
        m = self.mac
        callback = Mock()
        watcher = m.HotkeyWatcher("right_option", callback, Mock())
        self.enter(m, "CGEventGetIntegerValueField", side_effect=lambda event, _: event[0])
        self.enter(m, "CGEventGetFlags", side_effect=lambda event: event[1])
        right, left, option = 0x40, 0x20, m._FLAG_OPTION
        for event in ((61, option | right), (58, option | left | right),
                      (61, option | left), (58, 0), (61, option | right)):
            watcher._callback(None, m.kCGEventFlagsChanged, event, None)
        watcher.set_hotkey("right_shift")
        self.assertEqual([c.args[0] for c in callback.call_args_list], [True, False, True, False])

    def test_lost_release_recovers_and_synthetic_paste_keeps_held_key(self):
        m = self.mac
        change = Mock()
        watcher = m.HotkeyWatcher("right_option", change, Mock())
        self.enter(m, "CGEventGetIntegerValueField", side_effect=lambda event, _: event[0])
        self.enter(m, "CGEventGetFlags", side_effect=lambda event: event[1])
        held = self.enter(m, "CGEventSourceKeyState", return_value=True)
        watcher._callback(None, m.kCGEventFlagsChanged, (61, m._FLAG_OPTION | 0x40), None)
        watcher._callback(None, m.kCGEventKeyDown, (9, m._FLAG_COMMAND), None)
        change.assert_called_once_with(True)
        held.return_value = False
        watcher._callback(None, m.kCGEventKeyDown, (17, 0), None)
        self.assertEqual([c.args[0] for c in change.call_args_list], [True, False])

    def test_sleep_or_session_switch_releases_held_capture(self):
        m = self.mac
        callback = Mock()
        watcher = m.HotkeyWatcher("right_option", callback, Mock())
        center = self.enter(m, "NSWorkspace").sharedWorkspace.return_value.notificationCenter.return_value
        with patch.object(m.threading, "Thread"):
            watcher.start()
        registered = {call.args[0]: call.args[-1] for call in
                      center.addObserverForName_object_queue_usingBlock_.call_args_list}
        for name in (m.NSWorkspaceWillSleepNotification,
                     m.NSWorkspaceSessionDidResignActiveNotification):
            watcher._pressed = True
            registered[name](None)
            self.assertFalse(watcher._pressed)
        self.assertEqual([c.args[0] for c in callback.call_args_list], [False, False])

    def test_new_user_copy_survives_paste_and_untouched_clipboard_is_restored(self):
        m = self.mac
        pb = Mock()
        pb.changeCount.side_effect = [3, 3, 4, 5, 3, 3, 4, 4]
        pb.clearContents.return_value = 4
        self.enter(m, "CGPreflightPostEventAccess", return_value=True)
        self.enter(m, "NSPasteboard").generalPasteboard.return_value = pb
        self.enter(m, "_snapshot_pasteboard", return_value="prior")
        self.enter(m, "post_cmd_v")
        self.enter(m.time, "sleep")
        restore = self.enter(m, "_restore_pasteboard")
        m.paste_text("clip")
        restore.assert_not_called()
        m.paste_text("clip")
        restore.assert_called_once_with("prior")

    def test_private_native_pasteboard_round_trip(self):
        m = self.mac
        pb = m.NSPasteboard.pasteboardWithUniqueName()
        self.addCleanup(pb.releaseGlobally)
        pb.clearContents()
        pb.setString_forType_("initial", m.NSPasteboardTypeString)
        self.enter(m, "CGPreflightPostEventAccess", return_value=True)
        self.enter(m, "NSPasteboard").generalPasteboard.return_value = pb
        pasted = []
        self.enter(m, "post_cmd_v", side_effect=lambda: pasted.append(
            str(pb.stringForType_(m.NSPasteboardTypeString))))
        self.enter(m.time, "sleep")
        m.paste_text("dictated")
        self.assertEqual(pasted, ["dictated"])
        self.assertEqual(str(pb.stringForType_(m.NSPasteboardTypeString)), "initial")

    def test_read_nontext_selection_restores_previous_private_clipboard(self):
        m = self.mac
        pb = m.NSPasteboard.pasteboardWithUniqueName()
        self.addCleanup(pb.releaseGlobally)
        pb.clearContents()
        pb.setString_forType_("prior text", m.NSPasteboardTypeString)
        self.enter(m, "CGPreflightPostEventAccess", return_value=True)
        self.enter(m, "NSPasteboard").generalPasteboard.return_value = pb
        def copy_nontext():
            pb.clearContents()
            pb.setData_forType_(b"binary", "example.nontext")
        self.enter(m, "post_cmd_c", side_effect=copy_nontext)
        self.enter(m.time, "monotonic", side_effect=[0, 0, 1])
        self.enter(m.time, "sleep")
        self.app._speak_text = Mock()
        m.ScribeApp._read_selected_text(self.app)
        self.app._speak_text.assert_not_called()
        self.assertEqual(str(pb.stringForType_(m.NSPasteboardTypeString)), "prior text")

    def test_recovery_distinguishes_no_speech_and_keeps_original_language(self):
        m, app = self.mac, self.app
        app._recover_lock = threading.Lock()
        app._recover_lock.acquire()
        app._recover_fails, app._recover_next = {}, {}
        app._lang = "it"
        self.enter(m, "unsent_language", return_value="fr")
        transcribe = self.enter(m, "transcribe_unsent", return_value="")
        append = self.enter(m, "append_history")
        mark = self.enter(m, "mark_recovered")
        path = Path("synthetic.wav")
        app._recover_unsent([path], True)
        transcribe.assert_called_once_with(path, "fr")
        append.assert_not_called()
        mark.assert_called_once_with(path)
        self.assertIn("0 recording(s)", self.notify.call_args.args[-1])
        self.assertIn("1 contained no recognized speech", self.notify.call_args.args[-1])

    def test_stop_only_invokes_the_owned_helper_and_reports_actual_result(self):
        m, app = self.mac, self.app
        app._tts_lock = threading.RLock()
        app._kill_tts_proc = Mock(return_value=False)
        self.enter(m, "TTS_PID_FILE").exists.return_value = True
        result = self.enter(m.subprocess, "run", return_value=SimpleNamespace(stdout=b""))
        m.ScribeApp._stop_reading(app)
        self.notify.assert_not_called()
        cmd = result.call_args.args[0]
        self.assertEqual(cmd, [str(m.APP_DIR / "bin" / "edge-tts-stream"), "--stop"])
        result.return_value.stdout = b"stopped\n"
        m.ScribeApp._stop_reading(app)
        self.assertEqual(self.notify.call_args.args[0], "Reading stopped")

    def test_quit_releases_held_clip_and_waits_for_delivery(self):
        m, app = self.mac, self.app
        self.enter(m.rumps, "quit_application")
        app._kill_tts_proc = Mock()
        app._on_fn_change(True)
        clip = app._captures.get_nowait()
        app._deliveries.put("pending")
        m.ScribeApp._quit(app, None)
        self.assertTrue(clip.released.is_set())
        self.assertTrue(app._quitting)
        app._captures.task_done()
        m.rumps.quit_application.assert_not_called()
        completed = threading.Event()
        m.rumps.quit_application.side_effect = completed.set
        app._deliveries.get_nowait()
        app._deliveries.task_done()
        self.assertTrue(completed.wait(2))

    def test_clear_redacts_only_legacy_text_even_during_append(self):
        m = self.mac
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "menubar.log"
            path.write_bytes(b"first\n[voice-tokens] private text -> more private text\nlast\n")
            inode = path.stat().st_ino
            write = os.pwrite
            def append_then_redact(fd, data, offset):
                with path.open("ab") as log:
                    log.write(b"simultaneous diagnostic\n")
                return write(fd, data, offset)
            with (patch.object(os, "pwrite", side_effect=append_then_redact),
                  patch.object(m, "APP_DIR", Path(tmp)),
                  patch.object(m, "_foreground_app", contextlib.nullcontext),
                  patch.object(m.rumps, "alert", return_value=1),
                  patch.object(m, "clear_history") as clear):
                m.ScribeApp.on_clear_history(self.app, None)
                clear.assert_called_once_with()
            data = path.read_bytes()
            self.assertEqual(inode, path.stat().st_ino)
            self.assertTrue(data.startswith(b"first\n[redacted]"))
            self.assertTrue(data.endswith(b"last\nsimultaneous diagnostic\n"))
            self.assertNotIn(b"private", data)
        with contextlib.redirect_stderr(io.StringIO()) as log:
            self.assertEqual(m._apply_voice_tokens("my private slash word"), "my private/word")
        self.assertEqual(log.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
