"""Write the Mac login agent or wait for the installed Scribe bundle to launch."""
import plistlib
import sys
import tempfile
import time
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
BUNDLE = Path.home() / "Applications/Scribe.app"
AGENT = Path.home() / "Library/LaunchAgents/com.avi.scribe.plist"


def write_agent():
    log = str(REPO / "menubar.log")
    settings = {
        "Label": "com.avi.scribe",
        "ProgramArguments": [str(BUNDLE / "Contents/MacOS/Scribe")],
        "WorkingDirectory": str(REPO),
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 10,
        "LimitLoadToSessionType": "Aqua",
        "ProcessType": "Interactive",
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }
    AGENT.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=AGENT.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            plistlib.dump(settings, f, sort_keys=False)
            f.flush()
            tmp.replace(AGENT)
        finally:
            tmp.unlink(missing_ok=True)


def wait_for_app(pid=None):
    from AppKit import NSRunningApplication
    from Foundation import NSDate, NSRunLoop
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        for app in NSRunningApplication.runningApplicationsWithBundleIdentifier_("com.avi.scribe"):
            if pid is not None and app.processIdentifier() != pid:
                continue
            url = app.bundleURL()
            if url and Path(url.path()).resolve() == BUNDLE.resolve() and app.isFinishedLaunching():
                return
        NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.2))
    raise SystemExit("Scribe did not register as a running Mac app.")


if __name__ == "__main__":
    if sys.argv[1:] == ["write-agent"]:
        write_agent()
    elif sys.argv[1:2] == ["wait"]:
        wait_for_app(int(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2].strip() else None)
    else:
        raise SystemExit("Usage: mac_launch.py write-agent | wait [pid]")
