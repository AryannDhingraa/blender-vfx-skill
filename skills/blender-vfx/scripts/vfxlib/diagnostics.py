"""Full diagnostics (preflight plus the Studio self-test) as a separate operation, with a cached result.

The cached result records a fingerprint of what it checked: engine version and commit, the Python that
runs the engine, the trusted tools (path, size, modification time) and the macOS version. A normal
launch only compares fingerprints, which takes milliseconds; when anything changed, the Studio says
which part changed and that a full check is due. Nothing here runs automatically.

  vfx.py diagnose --root PROJECTS     about 90 seconds
"""
import json
import os
import platform
import sys
import time

from . import __version__
from .common import FileLock, LockTimeout, atomic_write


def config_dir():
    from .runner import CONFIG_DIR
    return CONFIG_DIR


def cache_path():
    return os.path.join(config_dir(), "diagnostics.json")


def lock_path():
    return os.path.join(config_dir(), "diagnose.lock")


def _stat(p):
    try:
        st = os.stat(p)
        return [p, st.st_size, int(st.st_mtime)]
    except (OSError, TypeError):
        return [p, None, None]


def fingerprint(root):
    from .runner import tools_path
    from .preflight import engine_commit
    commit = engine_commit()
    tools = {}
    try:
        with open(tools_path()) as f:
            tools = {k: _stat(v) for k, v in json.load(f).items() if v}
    except (OSError, ValueError):
        pass
    return {"engine": __version__, "engine_commit": commit, "python": [sys.version.split()[0], sys.executable],
            "tools": tools, "os": platform.mac_ver()[0] or platform.platform(), "machine": platform.machine()}


LABELS = {"engine": "the engine was updated", "engine_commit": "the engine was updated", "python": "Python changed",
          "tools": "Blender, ffmpeg or the worker Python changed", "os": "macOS was updated", "machine": "a different machine"}


def running():
    try:
        with FileLock(lock_path(), timeout=0):
            return False
    except LockTimeout:
        return True
    except OSError:
        return False


def status(root):
    """valid, needed (with reasons), never, running or failed. Cheap: file reads and stat calls."""
    if running():
        return {"state": "running", "why": ["a full check is running now"]}
    try:
        with open(cache_path()) as f:
            c = json.load(f)
    except (OSError, ValueError):
        return {"state": "never", "why": ["no full check has been run on this Mac with the app yet"]}
    now = fingerprint(root)
    changed = sorted({LABELS[k] for k in now if k in LABELS and now[k] != c.get("fingerprint", {}).get(k)})
    base = {"t": c.get("t"), "ok": c.get("ok"), "summary": c.get("summary"), "seconds": c.get("seconds")}
    if changed:
        return dict(base, state="needed", why=changed)
    return dict(base, state="valid" if c.get("ok") else "failed", why=[] if c.get("ok") else c.get("summary", {}).get("failed", []))


def run_full(root, idle_seconds=60):
    """Preflight and the Studio self-test, as check_mac.sh does. Writes the usual reports on the
    project drive and the cached result in the private config folder."""
    from . import preflight, studio
    t0 = time.time()
    try:
        lock = FileLock(lock_path(), timeout=0)
        lock.__enter__()
    except LockTimeout:
        return {"ok": False, "error": "a full check is already running"}
    try:
        fp = fingerprint(root)
        pre = preflight.run(root=root, require_native=sys.platform == "darwin")
        preflight.write_report(pre, root=root)
        rep_path = os.path.join(root, "_studio", "reports", f"selftest_{'mac' if sys.platform == 'darwin' else 'other'}.json")
        st = studio.selftest(idle_seconds, report=rep_path)
        failed = [k for k, v in (st.get("results") or {}).items() if v.get("status") != "PASS"]
        pre_bad = [i["item"] for i in (pre.get("items") or []) if i.get("status") == "FAIL"]
        ok = bool(st.get("ok")) and bool(pre.get("ok"))
        out = {"t": round(time.time(), 1), "ok": ok, "seconds": round(time.time() - t0, 1), "fingerprint": fp,
               "summary": {"preflight": "READY" if pre.get("ok") else "NOT READY", "preflight_failed": pre_bad,
                           "selftest_checks": len(st.get("results") or {}), "failed": failed + pre_bad}}
        atomic_write(cache_path(), json.dumps(out, indent=1))
        return out
    finally:
        lock.__exit__(None, None, None)
