"""VFX Studio.app launcher: start, reuse, single-use login links, health proof, busy ports, stop."""
import http.client
import json
import os
import socket
import subprocess
import sys
import time

import pytest

from conftest import SCRIPTS

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the app launcher is for macOS (tested on Linux too)")
VFX = os.path.join(SCRIPTS, "vfx.py")


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    h.mkdir()
    proj = tmp_path / "proj"
    sys.path.insert(0, SCRIPTS)
    from vfxlib import state as st
    st.init(str(proj / "shotA"), "shotA")
    env = dict(os.environ, HOME=str(h))
    yield {"env": env, "root": str(proj), "cfg": h / ".config" / "blender-vfx"}
    subprocess.run([sys.executable, VFX, "app", "--root", str(proj), "--stop"], env=env, capture_output=True, timeout=30)
    for _ in range(50):
        if not _procs(str(h)):
            break
        time.sleep(0.1)


def _procs(home):
    out = subprocess.run(["ps", "-ww", "-eo", "pid,command"], capture_output=True, text=True).stdout
    return [l for l in out.splitlines() if "vfx.py" in l and ("studio --root" in l or "runner --root" in l) and home in open(f"/proc/{l.split()[0]}/environ", "rb").read().decode(errors="ignore")] \
        if sys.platform.startswith("linux") else []


def logs(h):
    out = []
    for d in (h["cfg"] / "logs", h["cfg"].parent.parent / "Library" / "Logs" / "VFX Studio"):
        for n in ("studio.log", "runner.log"):
            p = d / n
            if p.exists():
                out.append(f"--- {n}\n" + p.read_text()[-3000:])
    return "\n".join(out)


def launch(h, *extra):
    env = dict(h["env"], VFX_LAUNCH_T0=str(time.time()))
    r = subprocess.run([sys.executable, VFX, "app", "--root", h["root"], "--background", *extra], env=env, capture_output=True, text=True, timeout=60)
    rec = json.loads((h["cfg"] / "launch.json").read_text())
    if r.returncode != 0:
        print("LAUNCH FAILED", rec.get("error"), r.stdout[-2000:], r.stderr[-2000:], logs(h), sep="\n")
    return r.returncode, rec


def get(port, path, cookie=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    hd = {"Host": f"127.0.0.1:{port}"}
    if cookie:
        hd["Cookie"] = cookie
    c.request("GET", path, headers=hd)
    r = c.getresponse()
    return r.status, r.getheader("Set-Cookie"), r.read()


def secret(h):
    return (h["cfg"] / "studio.secret").read_bytes()


def test_start_reuse_login_and_stop(home):
    sys.path.insert(0, SCRIPTS)
    from vfxlib import launcher as L
    code, rec = launch(home)
    assert code == 0 and rec["ok"] and rec["studio"] == "started" and rec["runner"] == "started", rec
    assert oct((home["cfg"] / "studio.secret").stat().st_mode & 0o777) == "0o600"
    code, rec2 = launch(home)
    assert rec2["studio"] == "already running" and rec2["runner"] == "already running"
    assert rec2["seconds"]["runner_checked"] < 2.0, rec2["seconds"]  # reusing is quick
    port = rec2["port"]
    link = L.login_link(port, secret(home)).split(str(port), 1)[1]
    st, ck, _ = get(port, link)
    assert st == 303 and "HttpOnly" in ck
    assert get(port, link)[0] == 401  # single use
    assert get(port, "/login?k=" + "a" * 24 + ".9999999999.00")[0] == 401
    assert get(port, L.login_link(port, b"x" * 32).split(str(port), 1)[1])[0] == 401  # wrong secret
    body = json.loads(get(port, "/healthz")[2])
    assert body == {"app": "vfx-studio"}  # no proof without a challenge, nothing about projects
    cookie = ck.split(";")[0]
    stj = json.loads(get(port, "/api/state", cookie)[2])
    assert stj["service"]["app"] and stj["service"]["full_check"]["state"] == "never"
    # quit from the Studio: needs cookie, Origin and CSRF like every action
    from vfxlib import studio
    assert studio._post(port, "/api/studio/quit", {}, cookie, "wrong")[0] == 403
    assert studio._post(port, "/api/runner/stop", {"mode": "sideways"}, cookie, stj["csrf"])[0] == 400
    assert studio._post(port, "/api/runner/stop", {"mode": "idle"}, cookie, stj["csrf"])[0] == 200
    for _ in range(80):  # the idle runner exits on its own
        hb = json.loads(open(os.path.join(home["root"], "_studio", "runner.json")).read())
        if hb["state"] == "stopped":
            break
        time.sleep(0.1)
    assert hb["state"] == "stopped"
    assert studio._post(port, "/api/studio/quit", {}, cookie, stj["csrf"])[0] == 200
    time.sleep(1.5)
    assert get_refused(port)


def get_refused(port):
    s = socket.socket()
    try:
        return s.connect_ex(("127.0.0.1", port)) != 0
    finally:
        s.close()


def test_busy_port_and_concurrent_clicks(home):
    blocker = socket.socket()
    blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        blocker.bind(("127.0.0.1", 8765))
        blocker.listen(1)
    except OSError:
        pytest.skip("port 8765 is in use on this machine")
    try:
        env = dict(home["env"], VFX_LAUNCH_T0=str(time.time()))
        ps = [subprocess.Popen([sys.executable, VFX, "app", "--root", home["root"], "--background"], env=env) for _ in range(3)]
        assert all(p.wait(60) == 0 for p in ps)
        info = json.loads((home["cfg"] / "studio.json").read_text())
        assert info["port"] != 8765
        if sys.platform.startswith("linux"):
            procs = _procs(str(home["env"]["HOME"]))
            assert len(procs) == 2, procs  # one Studio, one runner
    finally:
        blocker.close()


def test_missing_drive_is_reported_not_crashed(home):
    env = dict(home["env"], VFX_LAUNCH_T0=str(time.time()))
    r = subprocess.run([sys.executable, VFX, "app", "--root", home["root"] + "_missing", "--background"], env=env, capture_output=True, timeout=30)
    rec = json.loads((home["cfg"] / "launch.json").read_text())
    assert r.returncode == 2 and not rec["ok"] and "not mounted" in rec["error"]


def test_crashed_studio_is_replaced(home):
    code, rec = launch(home)
    pid = json.loads((home["cfg"] / "studio.json").read_text())["pid"]
    os.kill(pid, 9)
    time.sleep(0.3)
    code, rec = launch(home)
    assert code == 0 and rec["studio"] == "started"
    assert json.loads((home["cfg"] / "studio.json").read_text())["pid"] != pid


def test_runner_stop_file_stops_runner_when_idle(tmp_path, monkeypatch):
    import threading
    sys.path.insert(0, SCRIPTS)
    from vfxlib import runner as R, state as st
    monkeypatch.setattr(R, "CONFIG_DIR", str(tmp_path / "cfg"))
    os.makedirs(tmp_path / "cfg")
    (tmp_path / "cfg" / "runner.json").write_text(json.dumps({"python": sys.executable}))
    st.init(str(tmp_path / "root" / "s"), "s")
    R.request_stop("idle")  # left over from an earlier runner: must not stop the new one
    res = {}
    th = threading.Thread(target=lambda: res.update(code=R.serve(str(tmp_path / "root"), poll=0.1)), daemon=True)
    th.start()
    time.sleep(1.0)
    assert th.is_alive()
    R.request_stop("idle")
    th.join(10)
    assert not th.is_alive() and res["code"] == 0 and not os.path.exists(R.stop_path())
    hb = json.loads((tmp_path / "root" / "_studio" / "runner.json").read_text())
    assert hb["state"] == "stopped"
