"""One-click start for VFX Studio (used by VFX Studio.app on macOS).

  vfx.py app --root PROJECTS            start or reuse the Studio and the runner, then open the Studio
  vfx.py app --root PROJECTS --background   the same without opening a browser (login item)
  vfx.py app --root PROJECTS --stop [all|runner|runner-now]
  vfx.py app --root PROJECTS --status

What a launch does, in order, timing each step:
1. Light readiness check (milliseconds): project drive mounted, engine present, image packages
   installed, free space, and whether the cached full check still matches this engine and these tools.
   The 90-second full check is never run here; the Studio offers it as its own action.
2. Reuses a running Studio if its lock is held and it proves it holds this Mac's launch secret
   (/healthz challenge), so another program on the same port is never mistaken for it. A Studio
   that holds the lock but does not answer is stopped (PID and start time checked) and replaced.
3. Starts the runner if its lock is free. The runner only runs requests approved in the Studio,
   and keeps the Mac awake only while a run is active.
4. Opens a single-use login link (signed with the launch secret, valid 2 minutes).
Both processes run as the user, bound to 127.0.0.1, detached from the app, so closing the browser
does not stop approved work. Stop them from the Studio or with --stop.
"""
import hashlib
import hmac
import http.client
import json
import os
import secrets
import signal
import subprocess
import sys
import time

from . import __version__
from .common import FileLock, LockTimeout, atomic_write

PORTS = list(range(8765, 8785))
SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VFX = os.path.join(SCRIPTS, "vfx.py")


def cfg():
    from .runner import CONFIG_DIR
    return CONFIG_DIR


def cpath(name):
    return os.path.join(cfg(), name)


def log_dir():
    d = os.path.expanduser("~/Library/Logs/VFX Studio") if sys.platform == "darwin" else cpath("logs")
    os.makedirs(d, exist_ok=True)
    return d


# ---------------------------------------------------------------- secret and login links
def load_secret(create=False):
    p = cpath("studio.secret")
    if not os.path.exists(p):
        if not create:
            return None
        os.makedirs(cfg(), mode=0o700, exist_ok=True)
        fd = os.open(p + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(secrets.token_bytes(32))
        os.replace(p + ".tmp", p)
    with open(p, "rb") as f:
        return f.read()


def sign(secret, *parts):
    return hmac.new(secret, "|".join(str(p) for p in parts).encode(), hashlib.sha256).hexdigest()


def login_link(port, secret, ttl=120):
    nonce, exp = secrets.token_hex(12), int(time.time()) + ttl
    return f"http://127.0.0.1:{port}/login?k={nonce}.{exp}.{sign(secret, 'login', nonce, exp)}"


def check_login(secret, k, used, now=None):
    """True for a valid, unexpired, unused launcher link. Marks it used."""
    now = time.time() if now is None else now
    try:
        nonce, exp, mac = k.split(".")
        exp = int(exp)
    except (ValueError, AttributeError):
        return False
    if not (len(nonce) == 24 and now <= exp <= now + 600) or nonce in used:
        return False
    if not hmac.compare_digest(mac, sign(secret, "login", nonce, exp)):
        return False
    used.add(nonce)
    return True


# ---------------------------------------------------------------- probes
def lock_held(name):
    """True when another process holds this lock (the OS releases it when that process dies)."""
    try:
        with FileLock(cpath(name), timeout=0):
            return False
    except LockTimeout:
        return True


def read_json(p):
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def health(port, secret, timeout=0.6):
    """Our Studio answers /healthz with an HMAC of a fresh challenge; anything else is not ours."""
    c = secrets.token_hex(16)
    try:
        h = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        h.request("GET", f"/healthz?c={c}", headers={"Host": f"127.0.0.1:{port}"})
        r = h.getresponse()
        body = r.read(2048)
        h.close()
        if r.status != 200:
            return False
        j = json.loads(body)
        return j.get("app") == "vfx-studio" and secret is not None and hmac.compare_digest(str(j.get("proof", "")), sign(secret, "health", c))
    except (OSError, ValueError, http.client.HTTPException):
        return False


def same_process(info):
    from .common import pid_alive
    from .events import pid_start
    pid = (info or {}).get("pid")
    return bool(pid) and pid_alive(pid) and (not info.get("pid_start") or pid_start(pid) == info.get("pid_start"))


def quick_checks(root):
    """Fast checks only: file existence, package presence (not import), free space, cached diagnostics."""
    import importlib.util
    import shutil
    items = []

    def add(item, ok, detail, fatal=False):
        items.append({"item": item, "ok": ok, "detail": detail, "fatal": fatal and not ok})
    add("drive", os.path.isdir(root), root if os.path.isdir(root) else f"{root} is not mounted", fatal=True)
    add("engine", os.path.isfile(VFX) and os.path.isdir(os.path.join(SCRIPTS, "vfxlib")), f"engine {__version__}", fatal=True)
    missing = [m for m in ("numpy", "cv2") if importlib.util.find_spec(m) is None]
    add("packages", not missing, "numpy and OpenCV present" if not missing else f"missing in this Python: {', '.join(missing)}")
    if os.path.isdir(root):
        free = shutil.disk_usage(root).free / 2**30
        add("space", free > 20, f"{free:.0f} GB free on the project drive")
    from . import diagnostics
    d = diagnostics.status(root)
    add("full_check", d["state"] == "valid", f"full check: {d['state']}" + (f" ({'; '.join(d['why'])})" if d.get("why") else ""))
    return items


# ---------------------------------------------------------------- start, stop, status
def _spawn(args, log_name):
    log = open(os.path.join(log_dir(), log_name), "ab")
    env = dict(os.environ)
    env.pop("VFX_LAUNCH_T0", None)
    p = subprocess.Popen([sys.executable, VFX] + args, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         start_new_session=True, close_fds=True, cwd=os.path.expanduser("~"), env=env)
    log.close()
    return p


def find_studio(secret):
    info = read_json(cpath("studio.json"))
    if not lock_held("studio.lock"):
        return None, "not running"
    if info and health(info.get("port"), secret):
        return info, "running"
    return info, "not answering"


def _dialog(msg):
    if sys.platform == "darwin":
        script = f'display dialog {json.dumps(msg)} with title "VFX Studio" buttons {{"OK"}} default button 1 with icon caution'
        subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, timeout=120)
    else:
        print(msg, file=sys.stderr)


def _record(root, rec):
    atomic_write(cpath("launch.json"), json.dumps(rec))
    try:
        p = os.path.join(root, "_studio", "reports", "launch_history.jsonl")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a") as f:
            f.write(json.dumps({k: rec[k] for k in ("t", "mode", "studio", "runner", "seconds", "ok", "error", "engine") if k in rec}) + "\n")
    except OSError:
        pass


def launch(root, background=False, t0=None, open_ui=True):
    t0 = float(t0) if t0 else time.time()
    marks = {}

    def mark(k):
        marks[k] = round(time.time() - t0, 3)
    rec = {"t": round(t0, 1), "mode": "background" if background else "open", "engine": __version__, "ok": False}
    os.makedirs(cfg(), mode=0o700, exist_ok=True)
    try:
        lk = FileLock(cpath("launch.lock"), timeout=20)  # a second click waits for the first instead of starting twice
        lk.__enter__()
    except LockTimeout:
        return 3
    try:
        mark("python_started")
        checks = quick_checks(root)
        mark("checks")
        rec["checks"] = checks
        fatal = [c for c in checks if c["fatal"]]
        if fatal:
            rec["error"] = fatal[0]["detail"]
            if not background:
                _dialog("VFX Studio cannot start: " + ("the 4TBDADDY drive is not connected." if fatal[0]["item"] == "drive"
                                                       else "the engine on the project drive is missing or incomplete."))
            rec["seconds"] = marks
            return 2
        secret = load_secret(create=True)
        runner_proc = None
        if not lock_held("runner.lock"):
            runner_proc = _spawn(["runner", "--root", root], "runner.log")
            rec["runner"] = "started"
        else:
            rec["runner"] = "already running"
        info, why = find_studio(secret)
        if why == "not answering":
            deadline = time.time() + 3
            while time.time() < deadline and why == "not answering":
                time.sleep(0.2)
                info, why = find_studio(secret)
            if why == "not answering" and same_process(info):
                for sig, wait in ((signal.SIGTERM, 3.0), (signal.SIGKILL, 3.0)):  # a hung process ignores SIGTERM
                    try:
                        os.kill(info["pid"], sig)
                    except OSError:
                        break
                    end = time.time() + wait
                    while time.time() < end and lock_held("studio.lock"):
                        time.sleep(0.1)
                    if not lock_held("studio.lock"):
                        break
                rec["replaced_unresponsive_studio"] = True
        if why == "running":
            rec["studio"] = "already running"
        else:
            old = (info or {}).get("pid")
            spawned = time.time()
            proc = _spawn(["studio", "--root", root, "--service"], "studio.log")
            rec["studio"] = "started"
            deadline = time.time() + 20
            while True:
                if proc.poll() is not None:
                    rec["error"] = f"the Studio stopped while starting (exit {proc.returncode}); see {os.path.join(log_dir(), 'studio.log')}"
                    break
                info = read_json(cpath("studio.json"))
                # not matched on the PID: a macOS framework Python may start the interpreter as a child process
                if info and info.get("t", 0) >= spawned - 1 and info.get("pid") != old and health(info.get("port"), secret, timeout=0.3):
                    break
                if time.time() > deadline:
                    rec["error"] = "the Studio did not answer within 20 s"
                    break
                time.sleep(0.03)
        mark("studio_ready")
        if rec.get("error"):
            if not background:
                _dialog("VFX Studio could not start the viewer. " + rec["error"])
            rec["seconds"] = marks
            return 1
        if runner_proc is not None:
            for _ in range(60):  # the runner takes its lock in well under a second
                if lock_held("runner.lock") or runner_proc.poll() is not None:
                    break
                time.sleep(0.05)
            if runner_proc.poll() is not None and not lock_held("runner.lock"):
                rec["runner"] = f"failed to start (exit {runner_proc.returncode}); see runner.log"
        mark("runner_checked")
        rec["port"] = info["port"]
        if open_ui and not background:
            url = login_link(info["port"], secret)
            if sys.platform == "darwin":
                subprocess.run(["/usr/bin/open", url], timeout=10)
            else:
                import webbrowser
                webbrowser.open(url)
            mark("browser_asked")
        rec["ok"] = True
        rec["seconds"] = marks
        return 0
    finally:
        if "seconds" not in rec:
            rec["seconds"] = marks
        _record(root, rec)
        lk.__exit__(None, None, None)


def stop(root, what="all"):
    from . import runner as rn
    out = {}
    if what in ("all", "runner", "runner-now"):
        if lock_held("runner.lock"):
            rn.request_stop("now" if what == "runner-now" else "idle")
            out["runner"] = "asked to stop " + ("now" if what == "runner-now" else "after the current run")
        else:
            out["runner"] = "not running"
    if what == "all":
        info = read_json(cpath("studio.json"))
        if lock_held("studio.lock") and same_process(info):
            os.kill(info["pid"], signal.SIGTERM)
            out["studio"] = "stopped"
        else:
            out["studio"] = "not running"
    return out


def status(root):
    from . import diagnostics
    info = read_json(cpath("studio.json"))
    secret = load_secret()
    studio = {"running": lock_held("studio.lock"), "port": (info or {}).get("port")}
    studio["answering"] = bool(studio["running"] and info and health(info.get("port"), secret))
    hb = read_json(os.path.join(root, "_studio", "runner.json")) or {}
    return {"studio": studio, "runner": {"running": lock_held("runner.lock"), "state": hb.get("state"), "t": hb.get("t")},
            "full_check": diagnostics.status(root), "last_launch": read_json(cpath("launch.json"))}
