import contextlib
import io
import os
import shutil
import subprocess
import sys
import shlex
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import mac_launch, read_aloud_helpers, tts_table_check


REPO = Path(__file__).resolve().parents[1]


class InstallTests(unittest.TestCase):
    def test_login_agent_encodes_checkout_and_keeps_quit_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "Library/LaunchAgents/com.avi.scribe.plist"
            root = Path(tmp) / "Tools & Apps/Scribe"
            with patch.object(mac_launch, "AGENT", dest), patch.object(mac_launch, "REPO", root):
                mac_launch.write_agent()
            settings = plistlib.loads(dest.read_bytes())
            self.assertEqual(settings["WorkingDirectory"], str(root))
            self.assertTrue(settings["RunAtLoad"])
            self.assertEqual(settings["KeepAlive"], {"SuccessfulExit": False})

    def test_existing_legacy_edge_can_update_without_pipx_on_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            py = Path(tmp) / ".local/pipx/venvs/edge-tts/bin/python"
            py.parent.mkdir(parents=True)
            py.symlink_to(sys.executable)
            with patch.dict(os.environ, {"HOME": tmp, "PATH": ""}):
                self.assertEqual(read_aloud_helpers.edge_python(), py)

    def test_missing_installed_helpers_fail_check(self):
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(tts_table_check, "DEPLOYED_BIN", tmp), \
             patch.object(read_aloud_helpers, "edge_python", return_value=Path(sys.executable)), \
             contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(tts_table_check.check_deployed())

    def test_installed_edge_runs_with_relocated_interpreter_and_checker_covers_picker(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "bin"
            py = Path(tmp) / "custom pipx" / "python"
            py.parent.mkdir()
            py.symlink_to(sys.executable)
            read_aloud_helpers.sync_helpers(dest, py, check=False)
            ok = subprocess.run([dest / "edge-tts-stream", "--stop"],
                                env=dict(os.environ, HOME=tmp), capture_output=True)
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertTrue(read_aloud_helpers.sync_helpers(dest, py, check=True))
            (dest / "tts_engine.py").unlink()
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertFalse(read_aloud_helpers.sync_helpers(dest, py, check=True))

    def test_failed_restart_returns_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            commands = Path(tmp)
            for name, script in {
                "launchctl": 'case "$1" in list|print) exit 0;; *) exit 1;; esac',
                "osascript": "exit 0",
            }.items():
                cmd = commands / name
                cmd.write_text("#!/bin/sh\n" + script + "\n")
                cmd.chmod(0o700)
            env = dict(os.environ, HOME=tmp, PATH=tmp + ":/usr/bin:/bin")
            result = subprocess.run(
                ["bash", REPO / "Launch Scribe.command"], env=env, capture_output=True)
            self.assertNotEqual(result.returncode, 0)

    def test_adding_groq_key_preserves_other_dotenv_values(self):
        # Run the installer's credential phase, halting at the stub app build.
        # Use the real core module with a temporary checkout and user directory.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            project = base / "repo"
            bins = project / "venv/bin"
            bins.mkdir(parents=True)
            for name in ("install.sh", "scribe_core.py"):
                shutil.copy(REPO / name, project / name)
            py = bins / "python"
            py.write_text('#!/bin/sh\n[ "$1" = setup.py ] && exit 23\nexec ' +
                          shlex.quote(sys.executable) + ' "$@"\n')
            py.chmod(0o700)
            (bins / "pip").symlink_to("/usr/bin/true")
            dotenv = project / ".env"
            dotenv.write_text("SPEECHIFY_API_KEY=example\nOTHER=yes\nGROQ_API_KEY=\n")
            env = dict(os.environ, HOME=tmp, PYTHONDONTWRITEBYTECODE="1")
            env.pop("GROQ_API_KEY", None)
            result = subprocess.run(["bash", project / "install.sh"], env=env,
                                    input="example-groq\n", capture_output=True, text=True)
            self.assertEqual(result.returncode, 23, result.stderr)
            self.assertEqual(dotenv.read_text().splitlines(),
                             ["SPEECHIFY_API_KEY=example", "OTHER=yes",
                              "GROQ_API_KEY=example-groq"])
            self.assertEqual(dotenv.stat().st_mode & 0o777, 0o600)
