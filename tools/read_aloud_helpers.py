"""Install the standalone speech helpers and verify the exact files Scribe runs."""
import os
import shlex
import stat
import subprocess
import sys
import tempfile
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[1] / "bin"


def edge_python():
    try:
        venvs = subprocess.check_output(
            ["pipx", "environment", "--value", "PIPX_LOCAL_VENVS"], text=True).strip()
    except (FileNotFoundError, subprocess.CalledProcessError):
        # Earlier versions used this location. An existing install still
        # works when Finder's shorter PATH doesn't include the pipx command.
        legacy = Path.home() / ".local/pipx/venvs/edge-tts/bin/python"
        if legacy.is_file() and os.access(legacy, os.X_OK):
            return legacy
        raise RuntimeError("Cannot locate the Edge interpreter. Install pipx or put it on PATH.")
    if not venvs or not Path(venvs).is_absolute():
        raise ValueError("pipx did not report a virtual environment directory")
    return Path(venvs) / "edge-tts/bin/python"


def sync_helpers(destination, interpreter, *, check):
    if not check:
        destination.mkdir(parents=True, exist_ok=True)
    ok = True
    for src in sorted(SOURCE.iterdir()):
        if not src.is_file() or not (src.suffix in (".sh", ".py") or src.name.endswith("-tts-stream")):
            continue
        data = src.read_bytes()
        if src.name == "edge-tts-stream":
            # The kernel splits a shebang at a space. This shell/Python header
            # also works for a pipx home whose path contains spaces.
            command = shlex.quote(str(interpreter))
            header = f"""#!/bin/sh
'''exec' {command} "$0" "$@"
' '''
"""
            data = header.encode() + data.split(b"\n", 1)[1]
        target = destination / src.name
        mode = stat.S_IMODE(src.stat().st_mode)
        matches = (target.is_file() and target.read_bytes() == data
                   and os.access(target, os.X_OK) == bool(mode & 0o111))
        if matches:
            continue
        if check:
            print(f"Missing, changed, or wrong permissions: {target}", file=sys.stderr)
            ok = False
            continue
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(dir=destination, delete=False) as f:
                tmp = Path(f.name)
                f.write(data)
                os.fchmod(f.fileno(), mode)
            tmp.replace(target)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
    return ok


def check_deployed(destination):
    try:
        interpreter = edge_python()
        subprocess.run([str(interpreter), "-c", "import edge_tts"], check=True)
        return sync_helpers(Path(destination), interpreter, check=True)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Cannot verify the Edge interpreter: {exc}", file=sys.stderr)
        return False


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] == "--interpreter":
        try:
            print(edge_python())
        except (RuntimeError, ValueError) as exc:
            sys.exit(str(exc))
    else:
        sync_helpers(Path.home() / "bin", Path(sys.argv[1]), check=False)
