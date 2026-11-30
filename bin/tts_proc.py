"""Serialize read-aloud starts and stops, and identify the active helper."""
import contextlib
import os
import re
import shutil
import signal
import subprocess
import time

CONFIG_DIR = os.path.expanduser("~/.config/speak-selection")
PID_FILE = os.path.join(CONFIG_DIR, "speak.pid")


def player_command():
    for path in (shutil.which("play"), "/opt/homebrew/bin/play", "/usr/local/bin/play"):
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return [path, "-t", "mp3", "-q", "-"]
    return ["play", "-t", "mp3", "-q", "-"]


@contextlib.contextmanager
def _changing_owner(block=True):
    import fcntl
    os.makedirs(CONFIG_DIR, mode=0o700, exist_ok=True)
    with open(os.path.join(CONFIG_DIR, "speak.lock"), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if block else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def _legacy_reader(pgid):
    """Recognize an older, unleased helper only by its own group leader and script."""
    result = subprocess.run(
        ["/bin/ps", "-ww", "-p", str(pgid), "-o", "pgid=,command="],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=2)
    if result.returncode != 0:
        if result.stderr.strip():
            raise OSError("Could not verify the previous read-aloud process.")
        return False
    fields = result.stdout.strip().split(None, 1)
    if len(fields) != 2 or fields[0] != str(pgid):
        return False
    directories = (os.path.dirname(os.path.abspath(__file__)), os.path.expanduser("~/bin"))
    helper = "(?:" + "|".join(re.escape(d + "/") for d in directories) + r")(?:edge|speechify)-tts-stream"
    interpreter = r"(?:/[^\s]*)?[Pp]ython[0-9.]*"
    return bool(re.match(rf"^(?:{interpreter} )?{helper} --(?:stdin|text)(?:[ =]|$)",
                         fields[1]))


def _owner():
    """A held registration lock survives exec and vanishes on exit, including SIGKILL."""
    import fcntl
    try:
        record = open(PID_FILE)
    except FileNotFoundError:
        return None
    with record:
        fields = record.read().strip().split()
        if not fields or not fields[0].isdigit():
            return None
        pgid = int(fields[0])
        if pgid <= 1:
            return None
        if fields[1:] == ["leased"]:
            try:
                fcntl.flock(record, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return pgid
            return None
        if len(fields) == 1 and _legacy_reader(pgid):
            return pgid
    return None


def _clear():
    try:
        os.unlink(PID_FILE)
    except FileNotFoundError:
        pass


def _stop(pgid):
    if pgid is None or pgid == os.getpgrp():
        return False
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return False
    deadline = time.monotonic() + 0.5
    while _owner() == pgid:
        if time.monotonic() >= deadline:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            break
        time.sleep(0.01)
    return True


def stop_existing():
    """Stop the registered read, if any, without searching for unrelated players."""
    with _changing_owner():
        pgid = _owner()
        stopped = _stop(pgid)
        if pgid != os.getpgrp():
            _clear()
        return stopped


def stop_command():
    """The menu checks stdout to distinguish a successful Stop from an idle one."""
    if stop_existing():
        print("stopped", flush=True)
    return 0


def claim():
    """Replace the previous owner before reading stdin. A fallback exec keeps its lease."""
    import fcntl
    global _lease_descriptor
    if os.getpgrp() != os.getpid():
        os.setpgrp()
    with _changing_owner():
        pgid = _owner()
        if pgid == os.getpid() and (_lease_descriptor is not None or "SCRIBE_TTS_LEASE_FD" in os.environ):
            if _lease_descriptor is None:
                # exec kept the descriptor but replaced Python's module state.
                fd = int(os.environ["SCRIBE_TTS_LEASE_FD"])
                if not os.path.samestat(os.fstat(fd), os.stat(PID_FILE)):
                    raise OSError("Read-aloud registration changed during fallback.")
                _lease_descriptor = fd
            return
        _stop(pgid)
        _clear()
        # Keep this descriptor open across the helper's fallback exec. Python's
        # player and standby subprocesses close unrelated descriptors by default.
        descriptor = os.open(PID_FILE, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            os.write(descriptor, f"{os.getpid()} leased\n".encode("ascii"))
            os.set_inheritable(descriptor, True)
        except BaseException:
            os.close(descriptor)
            _clear()
            raise
        _lease_descriptor = descriptor
        os.environ["SCRIBE_TTS_LEASE_FD"] = str(descriptor)


_lease_descriptor = None


def player_lease():
    """The group's player keeps the lease valid if its helper exits first."""
    return () if _lease_descriptor is None else (_lease_descriptor,)


def release():
    global _lease_descriptor
    with _changing_owner(block=False) as acquired:
        # A concurrent Stop or replacement owns cleanup and may be waiting
        # for our lease to close. It must never have to wait for its own lock.
        if acquired and _owner() == os.getpid():
            _clear()
        if _lease_descriptor is not None:
            os.close(_lease_descriptor)
            _lease_descriptor = None
            os.environ.pop("SCRIBE_TTS_LEASE_FD", None)
