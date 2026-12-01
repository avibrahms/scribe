"""Serialize read-aloud starts and stops, identify the active helper, and wake
the audio output before the voice plays."""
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


# Waking the audio output. Between reads the output sleeps, and the first two
# or three words of every read were lost: the voices speak 0.05 s into their
# audio, and a Bluetooth headset plays nothing for its first second or so of
# sound. macOS alone takes 0.3 to 0.6 s to start one, against 0.03 s for the
# Mac's own speakers (measured in November 2026). So each read starts a silent
# player the moment it begins, while the voice is still being fetched, and the
# voice plays only once the output has been running this long:
WAKE_S = 1.0               # Bluetooth, and any output but the Mac's own
WAKE_BUILT_IN_S = 0.3      # the Mac's own speakers or headphone jack
WAKE_START_MAX_S = 2.5     # longest wait for macOS to start the output
# SoX touches the output only once it has a first block of input (8192
# samples), then keeps it running, silent, while it waits for more: the silent
# player holds the output awake until it is stopped.
WAKER_ARGS = ["-q", "-t", "raw", "-r", "8000", "-e", "signed", "-b", "8", "-c", "1", "-"]
WAKER_SILENCE = bytes(16384)   # two blocks; a pipe takes them without waiting

_waking = None   # this read's silent player


def output_device():
    """(transport, running) of the default audio output: transport as
    CoreAudio names it ("blue" Bluetooth, "bltn" the Mac's own, ...), running
    whether something already plays on it. (None, False) when unknown."""
    try:
        import ctypes
        get = ctypes.CDLL("/System/Library/Frameworks/CoreAudio.framework/"
                          "CoreAudio").AudioObjectGetPropertyData
    except (ImportError, OSError, AttributeError):
        return None, False
    get.restype = ctypes.c_int32
    get.argtypes = [ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
                    ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]

    def read(audio_object, selector):
        # The property's address: selector, global scope, main element.
        address = (ctypes.c_uint32 * 3)(
            int.from_bytes(selector, "big"), int.from_bytes(b"glob", "big"), 0)
        value, size = ctypes.c_uint32(0), ctypes.c_uint32(4)
        if get(audio_object, address, 0, None, ctypes.byref(size), ctypes.byref(value)):
            return None
        return value.value

    device = read(1, b"dOut")   # the system's default output device
    if not device:
        return None, False
    transport = read(device, b"tran")
    running = read(device, b"gone")   # running in any program
    return (transport.to_bytes(4, "big").decode("latin-1") if transport else None,
            bool(running))


class _Waking:
    """One read's silent player, and when its voice may play."""

    def __init__(self, player):
        import threading
        self.player = player
        self.awake_at = time.time() + WAKE_S   # until the output is known
        self.thread = threading.Thread(target=self._wake, daemon=True)
        self.thread.start()

    def _wake(self):
        # Off the read's path: CoreAudio takes 0.05 s to answer. The output
        # is looked at before the silence starts, which makes it look busy.
        transport, running = output_device()
        wait = 0.0 if running else WAKE_BUILT_IN_S if transport == "bltn" else WAKE_S
        try:
            self.player.stdin.write(WAKER_SILENCE)
            self.player.stdin.flush()
        except (OSError, ValueError):
            return   # stopped already
        # The wait counts from when the output runs, however long macOS
        # takes to start it. One that never says so has waited long enough.
        deadline = time.time() + WAKE_START_MAX_S
        while not running and time.time() < deadline and self.player.poll() is None:
            time.sleep(0.01)
            running = output_device()[1]
        self.awake_at = time.time() + (wait if running else 0.0)


def wake_output():
    """Start waking the audio output for the read that begins now. Its silent
    player is in our process group, so a Stop silences it with the rest."""
    global _waking
    if _waking is not None:
        return
    try:
        player = subprocess.Popen(
            player_command()[:1] + WAKER_ARGS, stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return   # no player: the voice's own player reports it
    _waking = _Waking(player)


def awake_in():
    """Seconds the output still needs before the voice plays (0: awake)."""
    waking = _waking
    if waking is None:
        return 0.0
    # Until the output runs: usually before the voice's audio arrives.
    waking.thread.join(WAKE_START_MAX_S + 1.0)
    return max(0.0, waking.awake_at - time.time())


def wait_awake():
    """Hold the read's first sound until the output is awake."""
    delay = awake_in()
    if delay:
        time.sleep(delay)


def stop_waking():
    """End the silent player: the read is over, or passes to another helper."""
    global _waking
    waking, _waking = _waking, None
    if waking is None:
        return
    waking.player.kill()   # it only ever plays silence
    waking.player.wait()
    waking.thread.join(1.0)
    try:
        waking.player.stdin.close()
    except (OSError, ValueError):
        pass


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
