"""Offline regressions for waking the audio output before the voice plays:
the first words of a read were lost while a Bluetooth headset woke up.

Nothing here touches a real audio device: the player and CoreAudio are faked.
"""
import importlib.machinery
import importlib.util
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

BIN = Path(__file__).resolve().parents[1] / "bin"
sys.path.insert(0, str(BIN))
import tts_fallback  # noqa: E402
import tts_proc  # noqa: E402


def load_script(name):
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), str(BIN / name))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


edge = load_script("edge-tts-stream")
speechify = load_script("speechify-tts-stream")

# Stands in for SoX: notes when its first input arrived and how much came.
FAKE_PLAY = """#!{python}
import os, sys, time
first, total = None, 0
while True:
    block = os.read(0, 65536)
    if not block:
        break
    if first is None:
        first = time.time()
    total += len(block)
    with open({out!r}, "w") as f:
        f.write(f"{{first}} {{total}}")
"""


class FakeOutput:
    """CoreAudio's answers: the output's transport, and whether it runs.

    `running`: something already plays on it. `runs_after`: seconds after the
    first question (asked before the silence) from which it says it runs."""

    def __init__(self, transport, running=False, runs_after=None):
        self.transport = transport
        self.running = running
        self.runs_after = runs_after
        self.asked = None
        self.started_running = None
        self.gate = threading.Event()
        self.gate.set()

    def __call__(self):
        self.gate.wait(5)
        now = time.time()
        first = self.asked is None
        if first:
            self.asked = now
        running = self.running or (
            not first and self.runs_after is not None
            and now - self.asked >= self.runs_after)
        if running and self.started_running is None:
            self.started_running = now
        return self.transport, running


class WakeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = os.path.join(tmp.name, "heard")
        play = os.path.join(tmp.name, "play")
        with open(play, "w") as f:
            f.write(FAKE_PLAY.format(python=sys.executable, out=self.out))
        os.chmod(play, 0o755)
        for name, value in (("player_command", lambda: [play, "-t", "mp3", "-q", "-"]),
                            ("WAKE_S", 0.4), ("WAKE_BUILT_IN_S", 0.1),
                            ("WAKE_START_MAX_S", 0.6)):
            patcher = mock.patch.object(tts_proc, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(tts_proc.stop_waking)

    def output(self, *args, **kwargs):
        fake = FakeOutput(*args, **kwargs)
        patcher = mock.patch.object(tts_proc, "output_device", fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        return fake

    def heard(self, timeout=3):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                with open(self.out) as f:
                    first, total = f.read().split()
                return float(first), int(total)
            except (OSError, ValueError):
                time.sleep(0.01)
        return None, 0

    def test_bluetooth_voice_waits_until_the_output_has_run_a_while(self):
        output = self.output("blue", runs_after=0.3)
        tts_proc.wake_output()
        delay = tts_proc.awake_in()
        self.assertIsNotNone(output.started_running)
        allowed = time.time() + delay
        self.assertAlmostEqual(allowed - output.started_running, tts_proc.WAKE_S, delta=0.05)
        self.assertEqual(self.heard()[1], len(tts_proc.WAKER_SILENCE))

    def test_the_macs_own_speakers_wait_less(self):
        output = self.output("bltn", runs_after=0.0)
        tts_proc.wake_output()
        delay = tts_proc.awake_in()
        self.assertAlmostEqual(time.time() + delay - output.started_running,
                               tts_proc.WAKE_BUILT_IN_S, delta=0.05)

    def test_an_output_already_playing_needs_no_wait(self):
        self.output("blue", running=True)
        tts_proc.wake_output()
        self.assertLess(tts_proc.awake_in(), 0.05)
        self.assertEqual(self.heard()[1], len(tts_proc.WAKER_SILENCE))

    def test_the_output_is_looked_at_before_the_silence_starts(self):
        # The silence makes the output look busy: asked after it, CoreAudio
        # would always answer "already playing".
        output = self.output("blue", runs_after=0.0)
        output.gate.clear()
        tts_proc.wake_output()
        self.assertEqual(self.heard(timeout=0.4), (None, 0))
        output.gate.set()
        self.assertEqual(self.heard()[1], len(tts_proc.WAKER_SILENCE))

    def test_an_output_that_never_says_it_runs_holds_the_voice_no_longer(self):
        self.output(None)
        started = time.time()
        tts_proc.wake_output()
        delay = tts_proc.awake_in()
        self.assertLess(time.time() + delay - started, tts_proc.WAKE_START_MAX_S + 0.3)

    def test_no_player_means_no_wait(self):
        self.output("blue")
        with mock.patch.object(tts_proc, "player_command", lambda: ["/nonexistent/play"]):
            tts_proc.wake_output()
        self.assertEqual(tts_proc.awake_in(), 0.0)

    def test_stop_ends_the_silent_player_and_the_wait(self):
        self.output("blue", runs_after=0.0)
        tts_proc.wake_output()
        player = tts_proc._waking.player
        self.assertEqual(os.getpgid(player.pid), os.getpgrp())   # a Stop reaches it
        tts_proc.stop_waking()
        self.assertIsNotNone(player.poll())
        self.assertEqual(tts_proc.awake_in(), 0.0)
        tts_proc.stop_waking()   # twice is harmless

    def test_one_silent_player_per_read(self):
        self.output("blue", runs_after=0.0)
        tts_proc.wake_output()
        waking = tts_proc._waking
        tts_proc.wake_output()
        self.assertIs(tts_proc._waking, waking)


def fake_waking(seconds):
    """Pretend the output needs `seconds` more to wake up."""
    waking = mock.Mock()
    waking.awake_at = time.time() + seconds
    return waking


class VoiceWaitsTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, tts_proc, "_waking", None)

    def test_speechify_starts_its_player_only_once_the_output_is_awake(self):
        tts_proc._waking = fake_waking(0.3)
        started = []
        player = mock.Mock()
        player.wait.return_value = 0

        def launch(*args, **kwargs):
            started.append(time.time())
            return player
        frame = b"\xff\xf3\x64\xc0" + bytes(140)
        asked = time.time()
        with mock.patch.object(speechify.urllib.request, "urlopen",
                               side_effect=[__import__("io").BytesIO(frame)]), \
             mock.patch.object(speechify.subprocess, "Popen", side_effect=launch):
            reason, _ = speechify.stream_tts("Hello.", "voice", 1.0, None, "key")
        self.assertIsNone(reason)
        self.assertGreaterEqual(started[0] - asked, 0.29)

    def edge_player(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        out = os.path.join(tmp.name, "audio")
        script = os.path.join(tmp.name, "player.py")
        with open(script, "w") as f:
            f.write("import os, sys\nwith open(sys.argv[1], 'wb') as out:\n"
                    "    while True:\n        block = os.read(0, 1 << 20)\n"
                    "        if not block:\n            break\n        out.write(block)\n")
        patcher = mock.patch.object(edge, "PLAYER_CMD", [sys.executable, script, out])
        patcher.start()
        self.addCleanup(patcher.stop)
        return out

    def test_edge_starts_its_player_only_once_the_output_is_awake(self):
        out = self.edge_player()
        tts_proc._waking = fake_waking(0.3)
        playback = edge.Playback()
        fed = time.time()
        playback.feed(b"unit one")
        playback.feed(b"unit two")
        playback.finish()
        self.assertGreaterEqual(playback.first_sound - fed, 0.29)
        with open(out, "rb") as f:
            self.assertEqual(f.read(), b"unit oneunit two")

    def test_edge_stopped_while_waking_never_starts_a_player(self):
        self.edge_player()
        tts_proc._waking = fake_waking(5)
        playback = edge.Playback()
        playback.feed(b"unit")
        time.sleep(0.05)
        started = time.time()
        playback.close()
        self.assertLess(time.time() - started, 0.5)
        self.assertIsNone(playback.player)

    def test_the_macs_own_voice_waits_too(self):
        calls = []
        with mock.patch.object(tts_fallback, "wait_awake", lambda: calls.append("wait")), \
             mock.patch.object(tts_fallback, "system_voice", lambda locale: None), \
             mock.patch.object(tts_fallback.subprocess, "run",
                               side_effect=lambda *a, **k: calls.append("say") or mock.Mock(returncode=0)):
            self.assertTrue(tts_fallback.speak_with_system_voice("Bonjour.", "fr-FR"))
        self.assertEqual(calls, ["wait", "say"])


class ReadLifecycleTest(unittest.TestCase):
    """Each read wakes the output as it starts and lets it sleep when done."""

    def test_edge_read_wakes_then_stops(self):
        calls = []
        with mock.patch.object(edge, "wake_output", lambda: calls.append("wake")), \
             mock.patch.object(edge, "stop_waking", lambda: calls.append("stop")), \
             mock.patch.object(edge, "_read_text", lambda text, args: calls.append("read") or 0):
            self.assertEqual(edge.read_text("Hello.", {}), 0)
        self.assertEqual(calls, ["wake", "read", "stop"])

    def test_edge_read_that_fails_still_stops(self):
        calls = []

        def broken(text, args):
            raise RuntimeError("boom")
        with mock.patch.object(edge, "wake_output", lambda: calls.append("wake")), \
             mock.patch.object(edge, "stop_waking", lambda: calls.append("stop")), \
             mock.patch.object(edge, "_read_text", broken):
            with self.assertRaises(RuntimeError):
                edge.read_text("Hello.", {})
        self.assertEqual(calls, ["wake", "stop"])

    def test_edge_restart_after_an_upgrade_stops_waking_first(self):
        calls = []
        refused = mock.Mock(status=403)
        fallback = mock.Mock()
        fallback.exec_with_stdin.side_effect = lambda *a: calls.append("exec")
        with mock.patch.object(edge, "load_tools", lambda: None), \
             mock.patch.object(edge, "tts_text", None), \
             mock.patch.object(edge, "tts_fallback", fallback), \
             mock.patch.object(edge, "speak_edge", lambda *a: (False, [refused], False)), \
             mock.patch.object(edge, "upgrade_edge_tts", lambda: True), \
             mock.patch.object(edge, "stop_waking", lambda: calls.append("stop")), \
             mock.patch.object(edge, "load_settings", lambda: {
                 "voice": "en-US-BrianNeural", "rate": "+0%", "pitch": "+0Hz",
                 "volume": "+0%", "tts_autodetect": False}):
            edge._read_text("Hello.", {"voice": None, "rate": None,
                                       "pitch": None, "volume": None})
        self.assertEqual(calls[:2], ["stop", "exec"])

    def test_speechify_read_wakes_before_fetching_and_stops_after(self):
        calls = []
        with mock.patch.object(speechify, "claim", lambda: calls.append("claim")), \
             mock.patch.object(speechify, "release", lambda: calls.append("release")), \
             mock.patch.object(speechify, "wake_output", lambda: calls.append("wake")), \
             mock.patch.object(speechify, "stop_waking", lambda: calls.append("stop")), \
             mock.patch.object(speechify, "load_api_key", lambda: "key"), \
             mock.patch.object(speechify, "stream_tts",
                               lambda *a: calls.append("fetch") or (None, "")), \
             mock.patch.object(sys, "argv", ["speechify-tts-stream", "--text", "Hello there."]):
            speechify.main()
        self.assertEqual(calls, ["claim", "wake", "fetch", "stop", "release"])

    def test_speechify_hands_over_to_edge_without_its_silent_player(self):
        calls = []
        fallback = mock.Mock()
        fallback.exec_with_stdin.side_effect = lambda *a: calls.append("exec")
        with mock.patch.object(speechify, "tts_fallback", fallback), \
             mock.patch.object(speechify.os, "access", lambda *a: True), \
             mock.patch.object(speechify, "stop_waking", lambda: calls.append("stop")):
            speechify.hand_off_to_edge("Hello.", "no key")
        self.assertEqual(calls, ["stop", "exec"])


if __name__ == "__main__":
    unittest.main()
