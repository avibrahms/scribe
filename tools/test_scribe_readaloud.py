"""Offline tests for read-aloud text, playback ownership, and macOS service entry points."""
import importlib.machinery
import importlib.util
import io
import os
from pathlib import Path
import plistlib
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import select
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "bin"
sys.path.insert(0, str(BIN))
import tts_text


def load_script(name):
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), str(BIN / name))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


class NarrationTest(unittest.TestCase):
    def test_markup_preserves_comparisons_addresses_and_tag_content(self):
        for engine in ("edge", "speechify"):
            actual = tts_text.clean_text_for_speech(
                'Alert when x < 3 or x > 10 and a<b or c>d. Send to <alex@example.org>. '
                '<b title="a > b">Now</b>.', engine=engine)
            self.assertEqual(actual, 'Alert when x < 3 or x > 10 and a<b or c>d. Send to <alex@example.org>. Now.')

    def test_all_requires_a_value_for_every_column(self):
        for gap in ("", "—", "n/a"):
            result = tts_text.clean_text_for_speech(
                f"||Mon|Tue|Wed|\n|---|---|---|---|\n|Sales|yes|{gap}|yes|")
            self.assertIn("Sales. Mon and Wed, yes.", result)
            self.assertNotIn("for all", result)
        result = tts_text.clean_text_for_speech(
            "|Name|Mon|Tue|\n|---|---|---|\n|Sales|yes|yes|")
        self.assertIn("Yes for all.", result)


@unittest.skipUnless(os.name == "posix", "standby uses a local Unix socket")
class StandbyTest(unittest.TestCase):
    def test_idle_standby_rejects_dependency_only_update(self):
        edge = load_script("edge-tts-stream")
        # Keep the socket under the macOS Unix-domain path length limit.
        with tempfile.TemporaryDirectory(dir="/tmp") as temp:
            root = Path(temp)
            for name in ("edge-tts-stream", "tts_proc.py", "tts_lang.py", "tts_fallback.py", "tts_text.py"):
                shutil.copy2(BIN / name, root / name)
            helper = root / "edge-tts-stream"
            helper_mtime = helper.stat().st_mtime_ns
            runner = """
import importlib.machinery, os, sys, types
sys.path.insert(0, os.environ['HOME'])
sys.modules['edge_tts'] = types.ModuleType('edge_tts')
from importlib.util import spec_from_loader, module_from_spec
loader = importlib.machinery.SourceFileLoader('edge', sys.argv[1])
edge = module_from_spec(spec_from_loader('edge', loader))
loader.exec_module(edge)
edge.spawn_standby_later = lambda: None
edge.os.killpg = lambda *_: None
edge.read_text = lambda *_: 0
edge.STANDBY_IDLE_S = 4
sys.exit(edge.standby())
"""
            proc = subprocess.Popen([sys.executable, "-B", "-c", runner, str(helper)],
                                    env=dict(os.environ, HOME=temp), start_new_session=True)
            try:
                address = root / ".config" / "speak-selection" / "standby.sock"
                deadline = time.monotonic() + 3
                while not address.exists() and time.monotonic() < deadline and proc.poll() is None:
                    time.sleep(0.01)
                self.assertTrue(address.exists())
                # Atomic replacement preserves the original mtime and size.
                dependency = root / "tts_text.py"
                replacement = root / "replacement"
                source = dependency.read_bytes()
                changed = source.replace(b"_CAPS_WORDS", b"_CAPS_TERMS")
                self.assertNotEqual(source, changed)
                replacement.write_bytes(changed)
                shutil.copystat(dependency, replacement)
                replacement.replace(dependency)
                with mock.patch.object(edge, "ME", str(helper)), socket.socket(socket.AF_UNIX) as client:
                    client.settimeout(3)
                    client.connect(str(address))
                    edge._send(client, {"version": edge.my_version(), "text": "test", "args": {}, "started": 0})
                    self.assertEqual(edge._receive(client), {"status": None})
                self.assertEqual(helper.stat().st_mtime_ns, helper_mtime)
                self.assertEqual(proc.wait(timeout=3), 0)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=3)


class SpeechifyFailureTest(unittest.TestCase):
    def setUp(self):
        self.speech = load_script("speechify-tts-stream")

    def read(self, bodies, player, text="First sentence."):
        with mock.patch.object(self.speech.urllib.request, "urlopen", side_effect=bodies), \
             mock.patch.object(self.speech.subprocess, "Popen", return_value=player) as launch:
            return self.speech.stream_tts(text, "voice", 1, None, "stub"), launch

    def test_missing_or_invalid_audio_never_starts_playback(self):
        for body in (b"", b"ID3\x04\0\0\0\0\0\0", b'{"error": "unavailable"}'):
            (reason, unread), launch = self.read([io.BytesIO(body)], None)
            self.assertTrue(reason)
            self.assertEqual(unread, "First sentence.")
            launch.assert_not_called()

    def test_player_failure_keeps_a_nonempty_fallback(self):
        player = mock.Mock()
        player.wait.return_value = 1
        (reason, unread), _ = self.read([io.BytesIO(b"\xff\xf3\x64\xc0" + bytes(140))], player)
        self.assertIn("player", reason)
        self.assertEqual(unread, "First sentence.")

    def test_truncated_response_recovers_its_text(self):
        response = io.BytesIO(b"\xff\xf3\x64\xc0" + bytes(140))
        response.headers = {"Content-Length": "288"}
        player = mock.Mock()
        player.wait.return_value = 0
        (reason, unread), _ = self.read([response], player)
        self.assertIn("incomplete audio", reason)
        self.assertEqual(unread, "First sentence.")

    def test_drain_previous_audio_before_recovering_failed_next_chunk(self):
        player = mock.Mock()
        player.wait.return_value = 0
        text = "Sentence number one contains many words. " * 14
        chunks = self.speech.chunk_text(text)
        self.assertEqual(len(chunks), 2)
        (reason, unread), _ = self.read(
            [io.BytesIO(b"\xff\xf3\x64\xc0" + bytes(140)), io.BytesIO(b"")], player, text)
        self.assertTrue(reason)
        self.assertEqual(unread, chunks[1])
        player.stdin.close.assert_called_once()
        player.wait.assert_called_once()
        player.kill.assert_not_called()


@unittest.skipUnless(os.name == "posix", "macOS helper ownership uses process groups")
class OwnershipTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def owner(self, pgid):
        owner = load_script("tts_proc.py")
        owner.CONFIG_DIR = self.tmp.name
        owner.PID_FILE = str(Path(self.tmp.name, "speak.pid"))
        owner.os = mock.Mock(wraps=os)
        owner.os.environ = {}
        owner.os.O_CREAT, owner.os.O_RDWR, owner.os.O_EXCL = os.O_CREAT, os.O_RDWR, os.O_EXCL
        owner.os.getpid.return_value = owner.os.getpgrp.return_value = pgid
        owner.os.killpg.side_effect = AssertionError("Unexpected group signal")
        return owner

    def test_overlapping_claims_only_stop_the_current_owner(self):
        readers = [self.owner(12340), self.owner(12341)]
        stopped = []
        def simulate_signal(pgid, sig):
            self.assertEqual(sig, signal.SIGTERM)
            old = next(r for r in readers if r.os.getpid() == pgid)
            os.close(old._lease_descriptor)   # kernel releases a dying helper's lock
            old._lease_descriptor = None
            stopped.append(pgid)
        for owner in readers:
            owner.os.killpg.side_effect = simulate_signal
        gate = threading.Barrier(2)
        errors = []
        def start(owner):
            try:
                gate.wait(timeout=2)
                owner.claim()
            except Exception as exc:
                errors.append(exc)
        threads = [threading.Thread(target=start, args=(r,)) for r in readers]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=3)
        self.assertFalse(errors)
        self.assertEqual(len(stopped), 1)
        old, new = sorted(readers, key=lambda r: r.os.getpid() != stopped[0])
        old.release()
        self.assertEqual(old._owner(), new.os.getpid())
        self.assertTrue(old.stop_existing())
        self.assertIsNone(old._owner())
        self.assertFalse(old.stop_existing())
        new.release()

    def test_stale_registration_and_unrelated_audio_are_ignored(self):
        owner = self.owner(1200)
        pid = Path(owner.PID_FILE)
        pid.write_text("1201 leased")
        self.assertFalse(owner.stop_existing())
        pid.write_text("1201")
        with mock.patch.object(owner.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 0, "1201 /usr/local/bin/play -t mp3 unrelated.mp3", "")):
            self.assertFalse(owner.stop_existing())
        pid.write_text("1201")
        with mock.patch.object(owner.subprocess, "run", side_effect=OSError("ps failed")):
            with self.assertRaises(OSError):
                owner.stop_existing()
        owner.os.killpg.assert_not_called()

    def test_fallback_exec_keeps_lease_and_releases_it(self):
        # The ONLY process here is our own short-lived Python child, and all
        # group-signal calls are stubbed in both interpreter images.
        setup = (
            f"import os,sys;sys.path.insert(0,{str(BIN)!r});import tts_proc as p;"
            "from unittest.mock import Mock;p.os.killpg=Mock(side_effect=AssertionError);"
        )
        after = setup + "assert p._owner()==os.getpid();p.claim();p.release();assert p._owner() is None"
        before = setup + f"p.claim();os.execv(sys.executable,[sys.executable,'-B','-c',{after!r}])"
        subprocess.run([sys.executable, "-B", "-c", before], check=True,
                       env=dict(os.environ, HOME=self.tmp.name), start_new_session=True, timeout=5)

    def test_stop_releases_gracefully_and_cleans_stubborn_player(self):
        stopper = load_script("tts_proc.py")
        config = Path(self.tmp.name, ".config", "speak-selection")
        stopper.CONFIG_DIR, stopper.PID_FILE = str(config), str(config / "speak.pid")
        player_code = "import signal;signal.signal(signal.SIGTERM,signal.SIG_IGN);print('ready',flush=True);signal.pause()"
        start = f"""
import signal, subprocess, sys
sys.path.insert(0, {str(BIN)!r})
import tts_proc
tts_proc.claim()
def finish(*_):
    tts_proc.release()
    sys.exit(0)
signal.signal(signal.SIGTERM, finish)
if sys.argv[1] == "player":
    subprocess.Popen([sys.executable, "-c", {player_code!r}], pass_fds=tts_proc.player_lease())
else:
    print("ready", flush=True)
signal.pause()
"""
        for mode in ("helper", "player"):
            child = subprocess.Popen([sys.executable, "-B", "-c", start, mode],
                                     env=dict(os.environ, HOME=self.tmp.name), stdout=subprocess.PIPE,
                                     start_new_session=True)
            original_kill = os.killpg
            signals = []
            def signal_fixture(pgid, sig):
                self.assertEqual(pgid, child.pid)   # only our new, isolated session
                signals.append(sig)
                original_kill(pgid, sig)
            try:
                self.assertTrue(select.select([child.stdout], [], [], 5)[0])
                self.assertEqual(child.stdout.readline(), b"ready\n")
                with mock.patch.object(stopper.os, "killpg", side_effect=signal_fixture):
                    self.assertTrue(stopper.stop_existing())
                self.assertEqual(child.wait(timeout=3), 0)
                self.assertEqual(signals, [signal.SIGTERM] + ([signal.SIGKILL] if mode == "player" else []))
                self.assertTrue(select.select([child.stdout], [], [], 3)[0])
                self.assertEqual(child.stdout.read(), b"")   # the player exited too
            finally:
                if child.poll() is None or not select.select([child.stdout], [], [], 0)[0]:
                    try:
                        original_kill(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                child.wait(timeout=3)
                child.stdout.close()


@unittest.skipUnless(os.name == "posix", "macOS services run shell scripts")
class QuickActionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.bin = self.home / "bin"
        self.bin.mkdir()
        shutil.copy2(BIN / "speak-selection.sh", self.bin)
        self.stub("osascript", 'printf "%s" "$*" > "$HOME/notification"')
        self.stub("tts_engine.py", 'cat >/dev/null; echo edge')

    def stub(self, name, command):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + command + "\n")
        path.chmod(0o755)

    def run_action(self, name, selection=""):
        path = next((ROOT / "services").glob(name + "*.workflow/Contents/document.wflow"))
        workflow = plistlib.loads(path.read_bytes())
        params = workflow["actions"][0]["action"]["ActionParameters"]
        if name == "Speak Selection":
            self.assertEqual(params["inputMethod"], 0)
        return subprocess.run(["/bin/bash", "-c", params["COMMAND_STRING"]],
                              env=dict(HOME=str(self.home), PATH=f"{self.bin}:/usr/bin:/bin"),
                              input=selection, capture_output=True, text=True, timeout=3)

    def test_full_selection_and_clipboard(self):
        selection = "First paragraph\nSecond paragraph."
        self.stub("edge-tts-stream", 'cat > "$HOME/spoken"')
        result = self.run_action("Speak Selection", selection)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.home / "spoken").read_text(), selection)
        self.stub("pbpaste", "echo clipboard-text")
        result = self.run_action("Speak Clipboard")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.home / "spoken").read_text(), "clipboard-text")

    def test_launch_failure_reported_but_stop_quiet(self):
        result = self.run_action("Speak Selection", "Read this")
        self.assertEqual(result.returncode, 127)
        self.assertIn("Could not start", result.stderr)
        notification = self.home / "notification"
        self.assertIn("Could not start", notification.read_text())
        notification.unlink()
        self.stub("edge-tts-stream", "cat >/dev/null; exit 143")
        self.assertEqual(self.run_action("Speak Selection", "Read this").returncode, 0)
        self.assertFalse(notification.exists())


if __name__ == "__main__":
    unittest.main()
