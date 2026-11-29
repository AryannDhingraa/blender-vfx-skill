"""Runner: approvals, validation, caching, failures. Stand-in tools are small Python programs; a
control file in the shot (fake_ctl.json) tells them to crash, stall or corrupt output."""
import json
import os
import shutil
import sys
import threading
import time

import pytest

from conftest import SCRIPTS
from vfxlib import events as ev
from vfxlib import runner as R
from vfxlib import state as st

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the native runner is for macOS and Linux")
HERE = os.path.dirname(os.path.abspath(__file__))

FAKE_BLENDER = r'''#!PY
import json, os, sys, time
sys.path.insert(0, %(tests)r)
from test_frames import _exr
a = sys.argv[1:]
rest = a[a.index("--") + 1:] if "--" in a else []
a = a[:a.index("--")] if "--" in a else a
if "-o" not in a:  # script mode: the fingerprint script is imitated, other scripts run as plain Python
    script = a[a.index("-P") + 1]
    blend = a[1] if len(a) > 1 and a[1].endswith(".blend") else None
    if script.endswith("scene_fingerprint.py"):
        import hashlib
        data = open(blend, "rb").read()
        json.dump({"hash": hashlib.sha256(data).hexdigest(), "render": {"bytes": len(data)}}, open(rest[0], "w"))
    else:
        sys.argv = [script] + rest
        exec(open(script).read())
    sys.exit(0)
out = a[a.index("-o") + 1]
if "-a" in a:
    frames = list(range(int(a[a.index("-s") + 1]), int(a[a.index("-e") + 1]) + 1))
else:
    frames = []
    for part in a[a.index("-f") + 1].split(","):
        lo, _, hi = part.partition("..")
        frames += list(range(int(lo), int(hi or lo) + 1))
ctl = json.load(open("fake_ctl.json")) if os.path.exists("fake_ctl.json") else {}
with open("blender_calls.txt", "a") as f:
    f.write(",".join(map(str, frames)) + "\n")
for fr in frames:
    time.sleep(ctl.get("sleep", 0))
    if fr == ctl.get("crash_at") and not os.path.exists("crashed_once"):
        open("crashed_once", "w").close()
        sys.exit(3)
    p = out.replace("####", "%%04d" %% fr)
    p = p if p.endswith(".exr") else p + ".exr"  # Blender adds the extension only when it is missing
    _exr(p)
    print("Fra:%%d Saved: '%%s'" %% (fr, p), flush=True)
'''

FAKE_FFMPEG = r'''#!PY
import os, sys
sys.path.insert(0, %(tests)r)
from conftest import make_png
a = sys.argv[1:]
out = a[-1]
if "%%04d" in out:
    start = int(a[a.index("-start_number") + 1]); n = int(a[a.index("-frames:v") + 1])
    for f in range(start, start + n):
        make_png(out %% f, value=100 + f)
else:
    open(out, "wb").write(b"fake video " + str(len(a)).encode())
'''

FAKE_FFPROBE = "#!PY\nprint('5')\n"

WORKER = r'''import json, os, sys
sys.path.insert(0, %(tests)r)
from conftest import make_png
ctl = json.load(open("../../fake_ctl.json")) if os.path.exists("../../fake_ctl.json") else {}
for line in sys.stdin:
    f = int(line)
    if f == ctl.get("worker_crash_at") and not os.path.exists("../../worker_crashed"):
        open("../../worker_crashed", "w").close()
        os._exit(5)
    make_png("out/o%%04d.png" %% f, value=50 + f)
    print("done", f, flush=True)
'''


def _exe(path, body):
    with open(path, "w") as f:
        f.write(body.replace("#!PY", "#!" + sys.executable) % {"tests": HERE})
    os.chmod(path, 0o755)
    return path


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = tmp_path / "cfg"
    monkeypatch.setattr(R, "CONFIG_DIR", str(cfg))
    bins = tmp_path / "bin"
    bins.mkdir()
    tools = {"blender": _exe(str(bins / "blender"), FAKE_BLENDER), "ffmpeg": _exe(str(bins / "ffmpeg"), FAKE_FFMPEG),
             "ffprobe": _exe(str(bins / "ffprobe"), FAKE_FFPROBE), "python": sys.executable}
    cfg.mkdir()
    (cfg / "runner.json").write_text(json.dumps(tools))
    root = tmp_path / "root"
    shot = root / "shot"
    st.init(str(shot), "shot")
    wd = shot / "work"
    (wd / "final").mkdir(parents=True)
    (shot / "src").mkdir()
    (shot / "src" / "plate.mov").write_bytes(b"plate")
    (shot / "src" / "scene.blend").write_bytes(b"BLENDER-fake")
    (wd / "final" / "worker.py").write_text(WORKER % {"tests": HERE})
    spec = {"pipeline": "demo", "title": "Demo shot", "purpose": "test the runner", "workdir": "work", "overlap": True,
            "jobs": [
                {"id": "extract", "type": "ffmpeg_extract", "title": "Extract plate frames", "input": "src/plate.mov",
                 "output": "work/final/f/f####.png", "preset": "png16_bt709_tv_to_full", "frames": [1, 6]},
                {"id": "render", "type": "blender_render", "title": "Render CG", "blend": "src/scene.blend",
                 "output": "work/final/iris/####.exr", "frames": [2, 5], "persistent": True, "remap": {"/Volumes/old/": "src"}},
                {"id": "comp", "type": "python_frames", "title": "Composite", "script": "work/final/worker.py", "cwd": "work/final",
                 "workers": 2, "frames": [1, 6], "outputs": ["work/final/out/o####.png"],
                 "deps": [{"job": "extract", "map": "same"}, {"job": "render", "map": "same", "range": [2, 5]}], "stall_s": 30},
                {"id": "encode", "type": "ffmpeg_encode", "title": "Encode", "input": "work/final/out/o####.png",
                 "output": "work/deliver/out.mov", "preset": "prores_422hq_10bit", "framerate": 24, "frames": [1, 6],
                 "deps": [{"job": "comp", "map": "all"}]}]}
    (shot / "pipe.json").write_text(json.dumps(spec))
    key = R.load_key(create=True)
    return {"root": str(root), "shot": str(shot), "spec": spec, "key": key, "tools": R.load_tools()}


def ctl(e, **k):
    with open(os.path.join(e["shot"], "fake_ctl.json"), "w") as f:
        json.dump(k, f)


def run_once(e, rid=None):
    req = R.submit(e["shot"], "pipe.json", e["tools"])
    R.approve(e["shot"], req["rid"], req["spec_hash"], e["key"], e["tools"])
    assert R.serve(e["root"], once=True) == 0
    with open(R.sdir(e["shot"], "runs", req["rid"], "progress.json")) as f:
        return req, json.load(f)


def jobs(pr):
    return {j["id"]: j for j in pr["jobs"]}


def test_full_run_then_warm_cache(env):
    req, pr = run_once(env)
    assert pr["state"] == "done", pr
    assert "samples" in pr["hardware"] and pr["jobs"][0]["started_t"] and pr["jobs"][0]["ended_t"]
    j = jobs(pr)
    assert (j["extract"]["verified"], j["render"]["verified"], j["comp"]["verified"], j["encode"]["state"]) == (6, 4, 6, "done")
    assert os.path.exists(os.path.join(env["shot"], "work/deliver/out.mov"))
    assert R.request_status(env["shot"], req["rid"]) == "done"
    ops = [o for o in ev.derive(ev.read(env["shot"])[0]) if o["op"].startswith("pipeline")]
    assert len(ops) == 4 and all(o["state"] == "PASS" for o in ops)
    # same request again: everything comes from the cache, nothing runs
    req2 = R.submit(env["shot"], "pipe.json", env["tools"])
    assert all(p["todo"] == 0 for p in req2["plan"].values()), req2["plan"]
    R.approve(env["shot"], req2["rid"], req2["spec_hash"], env["key"], env["tools"])
    calls = open(os.path.join(env["shot"], "blender_calls.txt")).read().count("\n")
    R.serve(env["root"], once=True)
    pr2 = json.load(open(R.sdir(env["shot"], "runs", req2["rid"], "progress.json")))
    assert pr2["state"] == "done" and jobs(pr2)["comp"]["cached"] == 6 and jobs(pr2)["render"]["cached"] == 4
    assert open(os.path.join(env["shot"], "blender_calls.txt")).read().count("\n") == calls


def test_changed_script_reruns_only_downstream(env):
    run_once(env)
    with open(os.path.join(env["shot"], "work/final/worker.py"), "a") as f:
        f.write("\n# tweak\n")
    req = R.submit(env["shot"], "pipe.json", env["tools"])
    assert req["plan"]["extract"]["todo"] == 0 and req["plan"]["render"]["todo"] == 0
    assert req["plan"]["comp"]["todo"] == 6 and req["plan"]["encode"]["todo"] == 1
    R.approve(env["shot"], req["rid"], req["spec_hash"], env["key"], env["tools"])
    R.serve(env["root"], once=True, poll=0.05)
    pr = json.load(open(os.path.join(env["shot"], "state", "runs", req["rid"], "progress.json")))
    j = jobs(pr)
    assert pr["state"] == "done" and j["comp"]["kept_previous"] == 6 and j["encode"]["kept_previous"] == 1
    kept = os.path.join(env["shot"], "work", "_previous", req["rid"])
    assert sum(len(fs) for _, _, fs in os.walk(kept)) == 7  # the earlier comp frames and video, untouched


def test_corrupted_frame_rerenders_alone(env):
    run_once(env)
    p = os.path.join(env["shot"], "work/final/iris/0004.exr")
    data = open(p, "rb").read()
    open(p, "wb").write(data[:-8])
    req, pr = run_once(env)
    assert req["plan"]["render"]["todo"] == 1, req["plan"]
    assert open(os.path.join(env["shot"], "blender_calls.txt")).read().splitlines()[-1] == "4"
    assert pr["state"] == "done" and jobs(pr)["render"]["verified"] == 1


def test_crashed_worker_and_blender_are_retried(env):
    ctl(env, worker_crash_at=3, crash_at=4)
    req, pr = run_once(env)
    j = jobs(pr)
    assert pr["state"] == "done", pr
    assert j["comp"]["restarts"] == 1 and j["render"]["restarts"] == 1 and j["comp"]["verified"] == 6
    calls = open(os.path.join(env["shot"], "blender_calls.txt")).read().splitlines()
    assert calls[-1] == "4,5" or calls[-1] == "4..5" or calls[-1].startswith("4")


def test_modified_request_is_refused(env):
    req = R.submit(env["shot"], "pipe.json", env["tools"])
    spec = json.load(open(os.path.join(env["shot"], "pipe.json")))
    spec["jobs"][2]["workers"] = 1
    with open(os.path.join(env["shot"], "pipe.json"), "w") as f:
        json.dump(spec, f)
    with pytest.raises(R.SpecError):
        R.approve(env["shot"], req["rid"], req["spec_hash"], env["key"], env["tools"])  # changed before approval
    req2 = R.submit(env["shot"], "pipe.json", env["tools"])
    R.approve(env["shot"], req2["rid"], req2["spec_hash"], env["key"], env["tools"])
    with open(os.path.join(env["shot"], "work/final/worker.py"), "a") as f:
        f.write("\n# changed after approval\n")
    R.serve(env["root"], once=True)
    assert R.request_status(env["shot"], req2["rid"]) == "declined"
    assert not os.path.exists(R.sdir(env["shot"], "runs", req2["rid"]))
    note = [e for e in ev.read(env["shot"])[0] if e.get("title") == "Approval no longer valid"]
    assert note and "changed after approval" in note[-1]["summary"]


def test_duplicates_forgery_and_single_use(env):
    req = R.submit(env["shot"], "pipe.json", env["tools"])
    with pytest.raises(R.SpecError):
        R.submit(env["shot"], "pipe.json", env["tools"])  # same request already pending
    with pytest.raises(R.SpecError):
        R.approve(env["shot"], req["rid"], "0" * 64, env["key"], env["tools"])  # not what was shown
    a = R.approve(env["shot"], req["rid"], req["spec_hash"], env["key"], env["tools"])
    with pytest.raises(R.SpecError):
        R.approve(env["shot"], req["rid"], req["spec_hash"], env["key"], env["tools"])
    assert R.check_approval(env["shot"], req["rid"], b"other key".ljust(32), req["spec_hash"]) == "approval signature is not valid"
    forged = dict(a, mac="00" * 32)
    open(R.sdir(env["shot"], "approvals", req["rid"] + ".json"), "w").write(json.dumps(forged))
    assert R.check_approval(env["shot"], req["rid"], env["key"], req["spec_hash"]) == "approval signature is not valid"
    open(R.sdir(env["shot"], "approvals", req["rid"] + ".json"), "w").write(json.dumps(a))
    assert R.consume(env["shot"], req["rid"]) is True
    assert R.consume(env["shot"], req["rid"]) is False


def test_cancel_and_stall(env):
    ctl(env, sleep=1.0)
    req = R.submit(env["shot"], "pipe.json", env["tools"])
    R.approve(env["shot"], req["rid"], req["spec_hash"], env["key"], env["tools"])
    t = threading.Thread(target=R.serve, args=(env["root"],), kwargs={"once": True})
    t.start()
    deadline = time.time() + 20
    while time.time() < deadline and not os.path.exists(R.sdir(env["shot"], "runs", req["rid"], "progress.json")):
        time.sleep(0.2)
    time.sleep(1.5)
    R.request_cancel(env["shot"], req["rid"], env["key"])
    t.join(30)
    pr = json.load(open(R.sdir(env["shot"], "runs", req["rid"], "progress.json")))
    assert pr["state"] == "cancelled" and jobs(pr)["render"]["state"] == "cancelled"
    # a forged cancel (wrong key) is ignored
    R.request_cancel(env["shot"], req["rid"], b"x" * 32)
    assert R.cancel_requested(env["shot"], req["rid"], env["key"]) is False


def test_stall_limit(env):
    ctl(env, sleep=30)
    spec = env["spec"]
    spec["jobs"][1]["stall_s"] = 10
    open(os.path.join(env["shot"], "pipe.json"), "w").write(json.dumps(spec))
    t0 = time.time()
    req, pr = run_once(env)
    assert pr["state"] == "failed" and "stalled" in jobs(pr)["render"]["error"] and time.time() - t0 < 25
    assert jobs(pr)["encode"]["state"] == "failed"


def test_sequential_mode(env):
    spec = env["spec"]
    spec["overlap"] = False
    open(os.path.join(env["shot"], "pipe.json"), "w").write(json.dumps(spec))
    req, pr = run_once(env)
    assert pr["state"] == "done" and not pr["overlap"]
    events = [e for e in ev.read(env["shot"])[0] if e["kind"] in ("op.start", "op.end") and e["op"].startswith("pipeline")]
    job_of = {e["op_id"]: e["args"][1] for e in events if e["kind"] == "op.start"}
    order = [(e["kind"], job_of[e["op_id"]]) for e in events]
    assert order == [(k, j) for j in ("extract", "render", "comp", "encode") for k in ("op.start", "op.end")], order


@pytest.mark.parametrize("bad, why", [
    ({"input": "../x.mov"}, "'..'"), ({"input": "/etc/passwd"}, "absolute"), ({"type": "shell"}, "unknown type"),
    ({"output": "src/f####.png"}, "inside the work dir"), ({"preset": "-vf evil"}, "preset"),
    ({"extra_args": ["-i", "x"]}, "unknown fields"),
])
def test_validation_rejects(env, bad, why):
    spec = json.loads(json.dumps(env["spec"]))
    spec["jobs"][0].update(bad)
    with pytest.raises(R.SpecError) as e:
        R.validate(env["shot"], spec)
    assert why in str(e.value)


def test_validation_env_symlink_and_engine_scripts(env, tmp_path):
    spec = json.loads(json.dumps(env["spec"]))
    spec["jobs"][2]["env"] = {"LD_PRELOAD": "x"}
    with pytest.raises(R.SpecError, match="not allowed"):
        R.validate(env["shot"], spec)
    os.symlink(str(tmp_path), os.path.join(env["shot"], "link"))
    spec = json.loads(json.dumps(env["spec"]))
    spec["jobs"][0]["input"] = "link/x.mov"
    with pytest.raises(R.SpecError, match="symlink"):
        R.validate(env["shot"], spec)
    spec = json.loads(json.dumps(env["spec"]))
    spec["jobs"].append({"id": "fp", "type": "blender_script", "script": "engine:../../evil", "args": []})
    with pytest.raises(R.SpecError, match="unknown engine script"):
        R.validate(env["shot"], spec)
    spec["jobs"][-1]["script"] = "engine:scene_fingerprint"
    spec["jobs"][-1]["args"] = ["a; rm -rf /"]
    with pytest.raises(R.SpecError, match="plain strings"):
        R.validate(env["shot"], spec)


def test_runner_restart_marks_orphaned_run_interrupted(env):
    req = R.submit(env["shot"], "pipe.json", env["tools"])
    R.approve(env["shot"], req["rid"], req["spec_hash"], env["key"], env["tools"])
    R.consume(env["shot"], req["rid"])
    d = R.sdir(env["shot"], "runs", req["rid"])
    os.makedirs(d)
    import socket
    open(os.path.join(d, "progress.json"), "w").write(json.dumps({"state": "running", "pid": 999999, "host": socket.gethostname(), "jobs": []}))
    R.serve(env["root"], once=True)
    assert json.load(open(os.path.join(d, "progress.json")))["state"] == "interrupted"


def test_compare_scene_and_frames(tmp_path):
    from vfxlib import compare
    a = {"render": {"engine": "CYCLES"}, "objects": {"Iris": {"matrix": {"1": [[1.0, 0.0]]}}}, "hash": "x"}
    b = {"render": {"engine": "CYCLES"}, "objects": {"Iris": {"matrix": {"1": [[1.0002, 0.0]]}}}, "hash": "y"}
    (tmp_path / "a.json").write_text(json.dumps(a))
    (tmp_path / "b.json").write_text(json.dumps(b))
    assert compare.scene(str(tmp_path / "a.json"), str(tmp_path / "b.json"))["differences"] == 0
    b["render"]["engine"] = "EEVEE"
    (tmp_path / "b.json").write_text(json.dumps(b))
    r = compare.scene(str(tmp_path / "a.json"), str(tmp_path / "b.json"))
    assert r["differences"] == 1 and r["sections_differing"] == ["render"]
    from conftest import make_png
    for f in (1, 2):
        make_png(str(tmp_path / f"x{f:04d}.png"), value=100)
        make_png(str(tmp_path / f"y{f:04d}.png"), value=100 if f == 1 else 104)
    r = compare.frames(str(tmp_path / "x####.png"), str(tmp_path / "y####.png"), 1, 3)
    assert r["compared"] == 2 and r["missing_a"] == [3] and r["psnr_tonemapped"]["worst_frame"] == 2


def test_studio_approval_flow_end_to_end(env):
    from vfxlib import studio
    req = R.submit(env["shot"], "pipe.json", env["tools"])
    srv = studio.start(env["root"], 0, quiet=True, telemetry_s=0)
    try:
        port = srv.server_address[1]
        _, h, _ = studio._req(port, f"/login?t={srv.token}")
        cookie = h["Set-Cookie"].split(";")[0]
        stj = json.loads(studio._req(port, "/api/state", cookie)[2])
        shot = next(s for s in stj["shots"] if s["id"] == "shot")
        pend = [r for r in shot["production"]["requests"] if r["status"] == "pending"]
        assert pend and pend[0]["rid"] == req["rid"] and pend[0]["plan"]["comp"]["todo"] == 6
        body = {"shot": "shot", "rid": req["rid"], "spec_hash": req["spec_hash"]}
        assert studio._post(port, "/api/approve", body, cookie, "wrong")[0] == 403
        code, out = studio._post(port, "/api/approve", body, cookie, stj["csrf"])
        assert code == 200, out
        assert studio._post(port, "/api/approve", body, cookie, stj["csrf"])[0] == 409  # single use
        assert R.request_status(env["shot"], req["rid"]) == "approved"
        R.serve(env["root"], once=True)
        time.sleep(1.2)
        stj = json.loads(studio._req(port, "/api/state", cookie)[2])
        run = next(s for s in stj["shots"] if s["id"] == "shot")["production"]["runs"][-1]
        assert run["state"] == "done" and {j["id"]: j["verified"] for j in run["jobs"]}["comp"] == 6
    finally:
        srv.hub.stop.set()
        srv.shutdown()


def test_request_from_vm_uses_published_mac_tools(env, monkeypatch):
    # the Mac runner publishes its tools; a VM (no runner.json) hashes the same identity
    ident = R.tool_identity(env["tools"], ["blender", "ffmpeg", "ffprobe", "python"])
    os.makedirs(os.path.join(env["root"], "_studio"), exist_ok=True)
    open(os.path.join(env["root"], "_studio", "runner.json"), "w").write(json.dumps({"tools_identity": ident, "t": time.time()}))
    monkeypatch.setattr(R, "CONFIG_DIR", os.path.join(env["root"], "no-config-here"))
    req = R.submit(env["shot"], "pipe.json")
    assert req["tools"] == {k: ident[k] for k in req["tools"]}
    monkeypatch.undo()
    R.approve(env["shot"], req["rid"], req["spec_hash"], env["key"], env["tools"])  # Mac recomputes: same hash


def test_tool_patterns_only_replace_the_frame_token(tmp_path):
    shot = tmp_path / "T0000gn" / "50% shot"
    shot.mkdir(parents=True)
    ff = R.tool_pattern(str(shot), "frames/f####.png", "ffmpeg")
    assert ff.endswith("T0000gn/50%% shot/frames/f%04d.png"), ff
    bl = R.tool_pattern(str(shot), "render/####.exr", "blender")
    assert bl.endswith("T0000gn/50% shot/render/####.exr"), bl
    with pytest.raises(R.SpecError):
        R.tool_pattern(str(tmp_path), "a#b/####.exr", "blender")


def test_rebuild_pipeline_reads_outputs_of_earlier_steps(env):
    shot = env["shot"]
    os.makedirs(os.path.join(shot, "src", "build"), exist_ok=True)
    build = os.path.join(shot, "src", "build", "build.py")
    open(build, "w").write("import sys\nopen(sys.argv[1], 'wb').write(open('src/scene.blend', 'rb').read())\n")
    spec = {"pipeline": "rebuild", "title": "Rebuild", "purpose": "test", "workdir": "work", "jobs": [
        {"id": "build", "type": "blender_script", "script": "src/build/build.py", "args": ["work/rb/x.blend"], "outputs": ["work/rb/x.blend"]},
        {"id": "fp_orig", "type": "blender_script", "script": "engine:scene_fingerprint", "blend": "src/scene.blend",
         "args": ["work/rb/orig.json"], "outputs": ["work/rb/orig.json"]},
        {"id": "fp_new", "type": "blender_script", "script": "engine:scene_fingerprint", "blend": "work/rb/x.blend",
         "args": ["work/rb/new.json"], "outputs": ["work/rb/new.json"], "deps": [{"job": "build"}]},
        {"id": "cmp", "type": "compare", "kind": "scene", "a": "work/rb/orig.json", "b": "work/rb/new.json",
         "output": "work/rb/cmp.json", "deps": [{"job": "fp_orig"}, {"job": "fp_new"}]}]}
    spec["jobs"].append({"id": "render_new", "type": "blender_render", "blend": "work/rb/x.blend", "output": "work/rb/r/####.exr",
                         "frames": [2, 3], "deps": [{"job": "build"}]})
    open(os.path.join(shot, "pipe.json"), "w").write(json.dumps(spec))
    req, pr = run_once(env)  # x.blend does not exist when the request is made
    assert pr["state"] == "done", pr
    rep = json.load(open(os.path.join(shot, "work/rb/cmp.json")))
    assert rep["identical_hash"] and rep["differences"] == 0
    req, pr = run_once(env)
    assert all(j["cached"] == j["total"] for j in pr["jobs"]), pr["jobs"]
    open(build, "a").write("# changed\n")
    req, pr = run_once(env)
    j = jobs(pr)
    assert (j["build"]["verified"], j["fp_orig"]["cached"], j["fp_new"]["verified"], j["cmp"]["verified"], j["render_new"]["verified"]) == (1, 1, 1, 1, 2)
    open(os.path.join(shot, "work/rb/x.blend"), "w").close()  # a blend that is not produced by a dependency must exist
    spec["jobs"][2]["deps"] = []
    with pytest.raises(R.SpecError):
        R.validate(shot, dict(spec, jobs=[spec["jobs"][0], dict(spec["jobs"][2], blend="work/rb/missing.blend")]))


def test_compare_code_is_part_of_its_cache_key(env):
    spec = {"pipeline": "cmp", "title": "c", "purpose": "c", "workdir": "work", "jobs": [
        {"id": "c", "type": "compare", "kind": "scene", "a": "src/a.json", "b": "src/b.json", "output": "work/c.json"}]}
    for n in ("a", "b"):
        open(os.path.join(env["shot"], "src", n + ".json"), "w").write("{}")
    m = R.manifest(env["shot"], R.validate(env["shot"], spec), env["tools"])
    assert "engine:vfxlib/compare.py" in m["per_job"]["c"]["code"]
    assert m["inputs"]["src/a.json"] and m["inputs"]["src/b.json"]


def test_heartbeat_stays_fresh_during_long_checks(tmp_path, monkeypatch):
    monkeypatch.setattr(R, "CONFIG_DIR", str(tmp_path / "cfg"))
    b = R.Beat(str(tmp_path), {"tools": {}}, every=0.1)
    b.set(state="checking", rid="x")
    p = tmp_path / "_studio" / "runner.json"
    t1 = json.loads(p.read_text())["t"]
    time.sleep(0.35)  # the main thread is busy; the beat thread keeps writing
    d = json.loads(p.read_text())
    assert d["state"] == "checking" and d["t"] >= t1
    b.close(state="stopped")
    assert json.loads(p.read_text())["state"] == "stopped"
