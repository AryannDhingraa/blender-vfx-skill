"""Native runner: executes approved pipelines made of declared job types. No shell, no free-form code.

A pipeline (JSON, inside a shot) lists jobs. Each job has one of these types:
  ffmpeg_extract   video -> numbered frames, with a named preset
  ffmpeg_encode    numbered frames (+ audio) -> video, with a named preset
  blender_render   render frames of a .blend; the engine's own render_setup.py applies settings and path remaps
  blender_script   run one .py inside the shot (hash-pinned) or an engine script, in headless Blender
  python_frames    stdin worker protocol: a hash-pinned .py inside the shot, fed one frame number per line
  compare          engine check: frames or videos against a reference (PSNR, SSIM, temporal, tags)

Safety rules enforced here, not by convention:
- Executables come only from ~/.config/blender-vfx/runner.json on this machine (tool names in the spec).
- Every path is shot-relative, without '..', hidden parts or symlinks; outputs stay inside the work dir.
- Scripts must be inside the shot; their bytes (and every .py/.json next to them) are hashed into the
  approval. A changed byte invalidates it.
- An approval is an HMAC (key in ~/.config/blender-vfx/runner.key, never on the project drive) over the
  exact spec hash, which covers the spec, every input file, tool paths and the engine version. It is
  single use: consuming it creates a marker with O_EXCL, so the same approval cannot run twice.
- Each job has a deadline and a stall limit; workers are watched, crashed units retried at most twice.
- Cancel requests are signed the same way.
Frames are cached by a key built from their inputs and the keys of the frames they depend on, so a
changed comp script re-runs comp and encode only; a changed plate re-runs everything downstream.
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid

from . import __version__
from . import events as ev
from .common import FileLock, atomic_write, fingerprint, blender_frames

CONFIG_DIR = os.path.join(os.path.expanduser("~"), ".config", "blender-vfx")
SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TYPES = ("ffmpeg_extract", "ffmpeg_encode", "blender_render", "blender_script", "python_frames", "compare")
SLUG = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
ARG = re.compile(r"^[A-Za-z0-9 _./:,=+@%-]{0,200}$")
ENV_ALLOWED = {"OMP_NUM_THREADS": "int", "VECLIB_MAXIMUM_THREADS": "int", "OPENBLAS_NUM_THREADS": "int",
               "PYTORCH_ENABLE_MPS_FALLBACK": "int", "IRIS_DIR": "dir", "PROJ_DIR": "dir"}
EXTRACT_PRESETS = {
    "png16_bt709_tv_to_full": ["-vf", "scale=in_color_matrix=bt709:in_range=tv:out_range=pc,format=rgb48le"],
}
ENCODE_PRESETS = {
    "prores_422hq_10bit": ["-c:v", "prores_ks", "-profile:v", "3", "-pix_fmt", "yuv422p10le",
                           "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-c:a", "pcm_s24le"],
    "h264_crf14_film": ["-vf", "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p", "-c:v", "libx264", "-crf", "14",
                        "-preset", "slow", "-tune", "film", "-color_primaries", "bt709", "-color_trc", "bt709",
                        "-colorspace", "bt709", "-c:a", "aac", "-b:a", "320k", "-movflags", "+faststart"],
}
ENGINE_SCRIPTS = {"render_setup": "render_setup.py", "scene_fingerprint": "scene_fingerprint.py"}


class SpecError(Exception):
    pass


# ---------------------------------------------------------------- paths and config
def safe_rel(shot, rel, must_exist=True, kind="file"):
    """Absolute path for a shot-relative path, or SpecError. Spaces allowed; '..', hidden parts,
    absolute paths and symlinks anywhere on the path are not."""
    if not isinstance(rel, str) or not rel or len(rel) > 400 or "\x00" in rel or "\\" in rel:
        raise SpecError(f"bad path: {rel!r}")
    if rel.startswith("/") or (len(rel) > 1 and rel[1] == ":"):
        raise SpecError(f"absolute paths are not allowed: {rel}")
    parts = rel.split("/")
    if any(p in ("", ".", "..") or p.startswith(".") for p in parts):
        raise SpecError(f"path may not contain '..', empty or hidden parts: {rel}")
    root = os.path.realpath(shot)
    cur = root
    for p in parts:
        cur = os.path.join(cur, p)
        if os.path.islink(cur):
            raise SpecError(f"symlinks are not allowed: {rel}")
    if os.path.commonpath([os.path.realpath(cur), root]) != root:
        raise SpecError(f"path leaves the shot: {rel}")
    if must_exist:
        ok = os.path.isfile(cur) if kind == "file" else os.path.isdir(cur)
        if not ok:
            raise SpecError(f"{kind} not found: {rel}")
    return cur


def _pattern_dir(shot, pattern):
    if "####" not in pattern:
        raise SpecError(f"frame pattern needs ####: {pattern}")
    d = os.path.dirname(pattern)
    if d:
        safe_rel(shot, d, must_exist=False, kind="dir")
    return pattern


def frame_path(shot, pattern, f):
    return os.path.join(os.path.realpath(shot), pattern.replace("####", "%04d" % f))


def tool_pattern(shot, pattern, tool):
    """Full path with the frame placeholder in the tool's own syntax. Only the #### token
    is substituted, and characters the tool would read as placeholders are escaped."""
    full = os.path.join(os.path.realpath(shot), pattern)
    head, tail = full.rsplit("####", 1)
    if tool == "ffmpeg":
        return head.replace("%", "%%") + "%04d" + tail.replace("%", "%%")
    if "#" in head + tail:
        raise SpecError(f"Blender output paths cannot contain # outside the frame number: {pattern}")
    return head + "####" + tail


def key_path():
    return os.path.join(CONFIG_DIR, "runner.key")


def load_key(create=False):
    p = key_path()
    if not os.path.exists(p):
        if not create:
            return None
        os.makedirs(CONFIG_DIR, mode=0o700, exist_ok=True)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
    with open(p) as f:
        return bytes.fromhex(f.read().strip())


def sign(key, *parts):
    return hmac.new(key, "|".join(str(p) for p in parts).encode(), hashlib.sha256).hexdigest()


def tools_path():
    return os.path.join(CONFIG_DIR, "runner.json")


def stop_path():
    return os.path.join(CONFIG_DIR, "runner.stop")


def request_stop(mode):
    """Ask the local runner to stop: 'idle' after the current run, 'now' stops the current run too
    (verified frames are kept and reused). The file lives in the user's private config folder."""
    if mode not in ("idle", "now"):
        raise SpecError("stop mode is idle or now")
    os.makedirs(CONFIG_DIR, mode=0o700, exist_ok=True)
    atomic_write(stop_path(), json.dumps({"mode": mode, "t": time.time()}))


def stop_requested():
    try:
        with open(stop_path()) as f:
            m = json.load(f).get("mode")
        return m if m in ("idle", "now") else None
    except (OSError, ValueError, AttributeError):
        return None


class KeepAwake:
    """macOS only: keeps the Mac from idle-sleeping while a run is active (caffeinate -i), never otherwise."""

    def __init__(self):
        self.p = None

    def __enter__(self):
        if sys.platform == "darwin" and os.path.exists("/usr/bin/caffeinate"):
            try:
                self.p = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())],
                                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError:
                self.p = None
        return self

    def __exit__(self, *a):
        if self.p and self.p.poll() is None:
            self.p.terminate()
            try:
                self.p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.p.kill()
        return False


def detect_tools():
    from .jobs import find_blender
    venv = os.path.join(os.path.expanduser("~"), ".venvs", "vfx", "bin", "python")
    t = {"blender": find_blender(None), "python": venv if os.path.exists(venv) else sys.executable,
         "ffmpeg": shutil.which("ffmpeg") or ("/opt/homebrew/bin/ffmpeg" if os.path.exists("/opt/homebrew/bin/ffmpeg") else None),
         "ffprobe": shutil.which("ffprobe") or ("/opt/homebrew/bin/ffprobe" if os.path.exists("/opt/homebrew/bin/ffprobe") else None)}
    # a venv interpreter must keep its own path: resolving the symlink would lose the venv's packages
    return {k: (os.path.abspath(v) if k == "python" else os.path.realpath(v)) if v else None for k, v in t.items()}


def load_tools(create=False):
    p = tools_path()
    if not os.path.exists(p):
        if not create:
            return None
        os.makedirs(CONFIG_DIR, mode=0o700, exist_ok=True)
        atomic_write(p, json.dumps(detect_tools(), indent=1))
        os.chmod(p, 0o600)
    with open(p) as f:
        tools = json.load(f)
    for name, path in tools.items():
        if path and (not os.path.isabs(path) or not os.path.isfile(path) or not os.access(path, os.X_OK)):
            raise SpecError(f"trusted tool {name} is not an executable file: {path}")
    return tools


def tool_identity(tools, names):
    """Path, size and mtime of each needed tool. Accepts the identity the Mac runner publishes
    ({"_identity": {...}}), so a request made from the Cowork VM hashes the Mac's tools."""
    if tools and "_identity" in tools:
        missing = [n for n in names if n not in tools["_identity"]]
        if missing:
            raise SpecError(f"the runner has not published tools {missing}")
        return {n: tools["_identity"][n] for n in sorted(names)}
    out = {}
    for n in sorted(names):
        p = (tools or {}).get(n)
        if not p:
            raise SpecError(f"tool '{n}' is not configured in {tools_path()}")
        st = os.stat(p)
        out[n] = {"path": p, "size": st.st_size, "mtime": int(st.st_mtime)}
    return out


# ---------------------------------------------------------------- spec validation
def _frames(v, name):
    if not (isinstance(v, list) and len(v) == 2 and all(isinstance(x, int) for x in v) and 0 <= v[0] <= v[1] <= 100000):
        raise SpecError(f"{name}: frames must be [first, last]")
    return list(range(v[0], v[1] + 1))


def _str_list(v, name, n=40):
    if not isinstance(v, list) or len(v) > n or not all(isinstance(x, str) and ARG.match(x) for x in v):
        raise SpecError(f"{name}: arguments must be a short list of plain strings")
    return v


def validate(shot, spec):
    """Check a pipeline spec. Returns a normalised copy. Raises SpecError with a plain reason."""
    if not isinstance(spec, dict):
        raise SpecError("pipeline must be a JSON object")
    allowed_top = {"pipeline", "title", "purpose", "workdir", "overlap", "jobs", "estimate_note", "affects"}
    extra = set(spec) - allowed_top
    if extra:
        raise SpecError(f"unknown pipeline fields: {sorted(extra)}")
    if not SLUG.match(str(spec.get("pipeline", ""))):
        raise SpecError("pipeline id must be lowercase letters, digits, - or _")
    wd = spec.get("workdir")
    safe_rel(shot, wd, must_exist=True, kind="dir")
    if wd.split("/")[0] == "00_source":
        raise SpecError("the work dir may not be inside 00_source")
    jobs, ids = [], set()
    for j in spec.get("jobs") or []:
        if not isinstance(j, dict) or not SLUG.match(str(j.get("id", ""))):
            raise SpecError("every job needs an id")
        if j["id"] in ids:
            raise SpecError(f"duplicate job id {j['id']}")
        t = j.get("type")
        if t not in TYPES:
            raise SpecError(f"job {j['id']}: unknown type {t!r}; allowed: {', '.join(TYPES)}")
        for d in j.get("deps") or []:
            if not isinstance(d, dict) or d.get("job") not in ids or d.get("map", "same") not in ("same", "all"):
                raise SpecError(f"job {j['id']}: deps must name earlier jobs with map 'same' or 'all'")
            if "range" in d:
                _frames(d["range"], f"{j['id']} dep range")
        for k in ("deadline_s", "stall_s"):
            if k in j and not (isinstance(j[k], (int, float)) and 10 <= j[k] <= 48 * 3600):
                raise SpecError(f"job {j['id']}: {k} must be between 10 s and 48 h")
        _validate_job(shot, wd, j, produced_by_deps(spec, j))
        ids.add(j["id"])
        jobs.append(j)
    if not jobs:
        raise SpecError("pipeline has no jobs")
    return spec


def _out_rel(shot, wd, rel):
    if not (rel == wd or rel.startswith(wd + "/")):
        raise SpecError(f"outputs must stay inside the work dir {wd}: {rel}")
    if "####" in rel:
        _pattern_dir(shot, rel)
    else:
        safe_rel(shot, os.path.dirname(rel) or wd, must_exist=False, kind="dir")
        safe_rel(shot, rel, must_exist=False)
    return rel


def _script(shot, rel):
    if isinstance(rel, str) and rel.startswith("engine:"):
        name = rel.split(":", 1)[1]
        if name not in ENGINE_SCRIPTS:
            raise SpecError(f"unknown engine script {name}")
        return os.path.join(SCRIPTS, ENGINE_SCRIPTS[name])
    p = safe_rel(shot, rel)
    if not p.endswith(".py") or os.path.getsize(p) > 1024 * 1024:
        raise SpecError(f"scripts must be .py files under 1 MB: {rel}")
    return p


def job_output_rels(j):
    """Shot-relative files or frame patterns a job writes."""
    t = j["type"]
    if t in ("ffmpeg_extract", "blender_render", "ffmpeg_encode", "compare"):
        return [j["output"]] if j.get("output") else []
    return list(j.get("outputs") or [])


def produced_by_deps(spec, j):
    """Paths this job reads that an earlier step it depends on writes. They do not exist yet when the
    request is made; their identity comes from the dependency's cache keys instead of a file hash."""
    by = {x["id"]: x for x in spec.get("jobs") or [] if isinstance(x, dict) and "id" in x}
    out = set()
    for d in j.get("deps") or []:
        if isinstance(d, dict) and d.get("job") in by:
            out |= set(job_output_rels(by[d["job"]]))
    return out


def _validate_job(shot, wd, j, produced=frozenset()):
    t, jid = j["type"], j["id"]
    known = {"id", "type", "title", "purpose", "deps", "deadline_s", "stall_s"}
    fields = {
        "ffmpeg_extract": {"input", "output", "preset", "frames"},
        "ffmpeg_encode": {"input", "audio", "output", "preset", "framerate", "frames"},
        "blender_render": {"blend", "output", "frames", "persistent", "remap"},
        "blender_script": {"script", "blend", "args", "outputs", "env"},
        "python_frames": {"script", "cwd", "workers", "frames", "outputs", "env", "inputs"},
        "compare": {"kind", "a", "b", "frames", "output"},
    }[t]
    extra = set(j) - known - fields
    if extra:
        raise SpecError(f"job {jid}: unknown fields {sorted(extra)}")
    if t == "ffmpeg_extract":
        safe_rel(shot, j["input"])
        _out_rel(shot, wd, j["output"])
        if j.get("preset") not in EXTRACT_PRESETS:
            raise SpecError(f"job {jid}: preset must be one of {list(EXTRACT_PRESETS)}")
        _frames(j["frames"], jid)
    elif t == "ffmpeg_encode":
        _pattern_dir(shot, j["input"])
        if j.get("audio"):
            safe_rel(shot, j["audio"])
        _out_rel(shot, wd, j["output"])
        if j.get("preset") not in ENCODE_PRESETS:
            raise SpecError(f"job {jid}: preset must be one of {list(ENCODE_PRESETS)}")
        if not isinstance(j.get("framerate"), int) or not 1 <= j["framerate"] <= 120:
            raise SpecError(f"job {jid}: framerate must be an integer")
        _frames(j["frames"], jid)
    elif t == "blender_render":
        safe_rel(shot, j["blend"], must_exist=j["blend"] not in produced)
        if not j["blend"].endswith(".blend"):
            raise SpecError(f"job {jid}: blend must be a .blend file")
        _out_rel(shot, wd, j["output"])
        if not j["output"].endswith(".exr"):
            raise SpecError(f"job {jid}: render output must be .exr frames")
        _frames(j["frames"], jid)
        remap = j.get("remap") or {}
        if not isinstance(remap, dict) or len(remap) > 10:
            raise SpecError(f"job {jid}: remap must map old path prefixes to shot folders")
        for old, new in remap.items():
            if not isinstance(old, str) or not old.startswith("/") or len(old) > 300 or "\x00" in old:
                raise SpecError(f"job {jid}: remap keys are absolute path prefixes")
            safe_rel(shot, new, kind="dir")
    elif t == "blender_script":
        _script(shot, j["script"])
        if j.get("blend"):
            safe_rel(shot, j["blend"], must_exist=j["blend"] not in produced)
            if not j["blend"].endswith(".blend"):
                raise SpecError(f"job {jid}: blend must be a .blend file")
        _str_list(j.get("args") or [], jid)
        for o in j.get("outputs") or []:
            _out_rel(shot, wd, o)
        _env(shot, j.get("env") or {}, jid)
    elif t == "python_frames":
        _script(shot, j["script"])
        safe_rel(shot, j["cwd"], kind="dir")
        if not isinstance(j.get("workers", 1), int) or not 1 <= j.get("workers", 1) <= 8:
            raise SpecError(f"job {jid}: workers must be 1 to 8")
        _frames(j["frames"], jid)
        outs = j.get("outputs")
        if not isinstance(outs, list) or not outs:
            raise SpecError(f"job {jid}: outputs must list frame patterns")
        for o in outs:
            _out_rel(shot, wd, o)
        for i in j.get("inputs") or []:
            safe_rel(shot, i)
        _env(shot, j.get("env") or {}, jid)
    elif t == "compare":
        if j.get("kind") not in ("frames", "video", "scene"):
            raise SpecError(f"job {jid}: compare kind is frames, video or scene")
        for k in ("a", "b"):
            v = j.get(k)
            if j["kind"] == "frames":
                _pattern_dir(shot, v)
            else:
                safe_rel(shot, v, must_exist=v not in produced)
        if j["kind"] == "frames":
            _frames(j["frames"], jid)
        _out_rel(shot, wd, j["output"])


def _env(shot, env, jid):
    if not isinstance(env, dict):
        raise SpecError(f"job {jid}: env must be an object")
    for k, v in env.items():
        kind = ENV_ALLOWED.get(k)
        if kind is None:
            raise SpecError(f"job {jid}: environment variable {k} is not allowed")
        if kind == "int" and not (isinstance(v, int) and 0 <= v <= 64):
            raise SpecError(f"job {jid}: {k} must be a small integer")
        if kind == "dir":
            safe_rel(shot, v, kind="dir")


# ---------------------------------------------------------------- hashing, requests, approvals
def _sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def dir_fp(path, limit=5000):
    """Folder fingerprint from names, sizes and content hashes (no timestamps, so the Mac and the
    Cowork VM agree)."""
    from .common import _hash_file
    h, n = hashlib.sha256(), 0
    for r, dirs, files in os.walk(path):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(files):
            if name.startswith("."):
                continue
            p = os.path.join(r, name)
            if os.path.islink(p):
                continue
            n += 1
            if n > limit:
                raise SpecError(f"folder has too many files to fingerprint: {path}")
            sz = os.path.getsize(p)
            h.update(f"{os.path.relpath(p, path)}|{sz}|{_hash_file(p, sz)}\n".encode())
    return {"kind": "dir", "files": n, "hash": h.hexdigest()[:16]}


def code_files(shot, job):
    """Script plus every .py/.json beside it (importable helpers and data) -> {abs: sha256}."""
    s = job.get("script")
    if not s:
        return {}
    p = _script(shot, s)
    files = {p}
    if not s.startswith("engine:"):
        d = os.path.dirname(p)
        for n in os.listdir(d):
            q = os.path.join(d, n)
            if n.endswith((".py", ".json")) and not n.startswith(".") and os.path.isfile(q) and not os.path.islink(q):
                files.add(q)
    else:
        files.add(os.path.join(SCRIPTS, "vfxlib", "__init__.py"))
    return {f: _sha(f) for f in sorted(files)}


def job_inputs(shot, job, produced=frozenset()):
    """Shot-relative input files of one job, leaving out what its dependencies produce."""
    keys = {"ffmpeg_extract": ["input"], "ffmpeg_encode": ["audio"], "blender_render": ["blend"],
            "blender_script": ["blend"], "python_frames": [], "compare": []}[job["type"]]
    out = [job[k] for k in keys if job.get(k)]
    out += list(job.get("inputs") or [])
    if job["type"] == "compare" and job["kind"] in ("video", "scene"):
        out += [job["a"], job["b"]]
    return [r for r in out if r not in produced]


def job_dirs(job, produced=frozenset()):
    """Folders whose content a job depends on: remap targets, folder env values, reference frame folders."""
    dirs = list((job.get("remap") or {}).values()) + [v for v in (job.get("env") or {}).values() if isinstance(v, str)]
    if job["type"] == "compare" and job["kind"] == "frames":
        dirs += [os.path.dirname(job[k]) for k in ("a", "b") if job[k] not in produced and os.path.dirname(job[k])]
    return dirs


def tools_needed(spec):
    need = set()
    for j in spec["jobs"]:
        need |= {"ffmpeg_extract": {"ffmpeg"}, "ffmpeg_encode": {"ffmpeg", "ffprobe"}, "blender_render": {"blender"},
                 "blender_script": {"blender"}, "python_frames": {"python"}, "compare": {"ffmpeg"}}[j["type"]]
    return need


def manifest(shot, spec, tools):
    """Everything the approval depends on: spec, input fingerprints, code hashes, tools, engine.
    Code and folders are also kept per job, so a changed script only affects its own job's cache."""
    inputs, code, per_job = {}, {}, {}
    root = os.path.realpath(shot)
    for j in spec["jobs"]:
        mine = {"code": {}, "dirs": {}}
        produced = produced_by_deps(spec, j)
        for rel in job_inputs(shot, j, produced):
            inputs[rel] = fingerprint(safe_rel(shot, rel))
        for p, h in code_files(shot, j).items():
            k = os.path.relpath(p, root) if p.startswith(root + os.sep) else "engine:" + os.path.relpath(p, SCRIPTS)
            code[k] = mine["code"][k] = h
        if j["type"] == "blender_render":
            k = "engine:" + ENGINE_SCRIPTS["render_setup"]
            code[k] = mine["code"][k] = _sha(os.path.join(SCRIPTS, ENGINE_SCRIPTS["render_setup"]))
        if j["type"] == "compare":  # a changed comparison must not reuse an old report
            k = "engine:vfxlib/compare.py"
            code[k] = mine["code"][k] = _sha(os.path.join(SCRIPTS, "vfxlib", "compare.py"))
        for v in job_dirs(j, produced):
            inputs[v + "/"] = mine["dirs"][v + "/"] = dir_fp(safe_rel(shot, v, kind="dir"))
        per_job[j["id"]] = mine
    from .preflight import engine_commit
    return {"spec": spec, "inputs": inputs, "code": code, "per_job": per_job, "tools": tool_identity(tools, tools_needed(spec)),
            "engine": {"version": __version__, "commit": engine_commit()}}


def spec_hash(m):
    return hashlib.sha256(json.dumps(m, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def sdir(shot, *p):
    return os.path.join(shot, "state", *p)


def submit(shot, spec_rel, tools=None):
    """Create an approval request for a pipeline. Returns the request dict."""
    spec_path = safe_rel(shot, spec_rel)
    with open(spec_path) as f:
        spec = validate(shot, json.load(f))
    if tools is None:
        tools = load_tools() or published_tools(shot)
        if tools is None:
            raise SpecError("no trusted tools here and no runner has published its tools yet: start the runner on the Mac first")
    m = manifest(shot, spec, tools)
    h = spec_hash(m)
    for r in list_requests(shot):
        if r["spec_hash"] == h and r["status"] in ("pending", "approved", "running"):
            raise SpecError(f"the same request is already {r['status']} ({r['rid']})")
    rid = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    plan = cache_plan(shot, spec, m)
    req = {"rid": rid, "pipeline": spec["pipeline"], "spec_file": spec_rel, "spec_hash": h, "created": round(time.time(), 1),
           "machine": ev.machine_kind(), "title": spec.get("title"), "purpose": spec.get("purpose"),
           "affects": spec.get("affects"), "estimate": estimate(shot, spec, plan),
           "plan": plan, "jobs": [{"id": j["id"], "type": j["type"], "title": j.get("title"), "purpose": j.get("purpose"),
                                   "frames": j.get("frames"), "outputs": _outputs(j)} for j in spec["jobs"]],
           "inputs": sorted(m["inputs"]), "code": m["code"], "tools": m["tools"], "engine": m["engine"]}
    os.makedirs(sdir(shot, "requests"), exist_ok=True)
    atomic_write(sdir(shot, "requests", rid + ".json"), json.dumps(req, indent=1))
    ev.append(shot, "note", source="runner", title=f"Approval requested: {spec.get('title') or spec['pipeline']}",
              summary=f"request {rid}", purpose=spec.get("purpose"))
    return req


def _outputs(j):
    return [j[k] for k in ("output",) if j.get(k)] + list(j.get("outputs") or [])


def list_requests(shot):
    d = sdir(shot, "requests")
    out = []
    if not os.path.isdir(d):
        return out
    for n in sorted(os.listdir(d)):
        if not n.endswith(".json") or n.startswith("."):
            continue
        try:
            with open(os.path.join(d, n)) as f:
                r = json.load(f)
        except (OSError, ValueError):
            continue
        r["status"] = request_status(shot, r["rid"])
        out.append(r)
    return out


def request_status(shot, rid):
    if os.path.exists(sdir(shot, "approvals", rid + ".used")):
        p = sdir(shot, "runs", rid, "progress.json")
        try:
            with open(p) as f:
                return json.load(f).get("state", "running")
        except (OSError, ValueError):
            return "running"
    if os.path.exists(sdir(shot, "requests", rid + ".declined")):
        return "declined"
    if os.path.exists(sdir(shot, "approvals", rid + ".json")):
        return "approved"
    return "pending"


def current_hash(shot, req, tools):
    with open(safe_rel(shot, req["spec_file"])) as f:
        spec = validate(shot, json.load(f))
    m = manifest(shot, spec, tools)
    return spec_hash(m), spec, m


def approve(shot, rid, shown_hash, key, tools):
    """Record an approval bound to the exact spec hash the person saw. Raises SpecError."""
    if not re.match(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{6}$", str(rid)):
        raise SpecError("bad request id")
    try:
        with open(sdir(shot, "requests", rid + ".json")) as f:
            req = json.load(f)
    except OSError:
        raise SpecError("request not found")
    st = request_status(shot, rid)
    if st != "pending":
        raise SpecError(f"request is {st}, not pending")
    if not hmac.compare_digest(str(shown_hash), req["spec_hash"]):
        raise SpecError("the request shown is not the one on disk; reload and review again")
    now_hash, _, _ = current_hash(shot, req, tools)
    if now_hash != req["spec_hash"]:
        raise SpecError("the job or its inputs changed after it was requested; it needs a new request")
    nonce = secrets.token_hex(8)
    rec = {"rid": rid, "spec_hash": req["spec_hash"], "nonce": nonce, "t": round(time.time(), 1),
           "machine": ev.machine_kind(), "mac": sign(key, "approve", rid, req["spec_hash"], nonce)}
    os.makedirs(sdir(shot, "approvals"), exist_ok=True)
    fd = os.open(sdir(shot, "approvals", rid + ".json"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, "w") as f:
        json.dump(rec, f)
    ev.append(shot, "note", source="runner", title=f"Approved: {req.get('title') or req['pipeline']}", summary=f"request {rid}")
    return rec


def decline(shot, rid):
    if not re.match(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{6}$", str(rid)):
        raise SpecError("bad request id")
    if request_status(shot, rid) != "pending":
        raise SpecError("only pending requests can be declined")
    atomic_write(sdir(shot, "requests", rid + ".declined"), str(time.time()))


def check_approval(shot, rid, key, now_hash):
    try:
        with open(sdir(shot, "approvals", rid + ".json")) as f:
            a = json.load(f)
    except (OSError, ValueError):
        return "no approval"
    good = sign(key, "approve", rid, a.get("spec_hash"), a.get("nonce"))
    if not hmac.compare_digest(good, str(a.get("mac", ""))):
        return "approval signature is not valid"
    if a.get("spec_hash") != now_hash:
        return "the job or its inputs changed after approval"
    return None


def consume(shot, rid):
    """Single use: True if this call is the one that consumed the approval."""
    try:
        fd = os.open(sdir(shot, "approvals", rid + ".used"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps({"t": time.time(), "pid": os.getpid(), "host": socket.gethostname()}))
    return True


def request_cancel(shot, rid, key):
    os.makedirs(sdir(shot, "runs", rid), exist_ok=True)
    t = round(time.time(), 1)
    atomic_write(sdir(shot, "runs", rid, "cancel.json"), json.dumps({"t": t, "mac": sign(key, "cancel", rid, t)}))


def cancel_requested(shot, rid, key):
    try:
        with open(sdir(shot, "runs", rid, "cancel.json")) as f:
            c = json.load(f)
    except (OSError, ValueError):
        return False
    return hmac.compare_digest(sign(key, "cancel", rid, c.get("t")), str(c.get("mac", "")))


# ---------------------------------------------------------------- cache plan
def _job_static(shot, j, m):
    mine = m["per_job"][j["id"]]
    ins = {rel: m["inputs"].get(rel) for rel in job_inputs(shot, j, produced_by_deps(m["spec"], j))}
    params = {k: v for k, v in j.items() if k not in ("title", "purpose", "deadline_s", "stall_s", "workers")}
    tools = {k: v for k, v in m["tools"].items() if k in tools_needed({"jobs": [j]})}
    return hashlib.sha256(json.dumps([params, mine, ins, tools, m["engine"]["version"]], sort_keys=True,
                                     default=str).encode()).hexdigest()


def units(j):
    if j["type"] in ("blender_script", "ffmpeg_encode", "compare"):
        return [0]
    return list(range(j["frames"][0], j["frames"][1] + 1))


def dep_units(j, f, jobs_by_id):
    """[(job_id, unit)] this unit waits for."""
    out = []
    for d in j.get("deps") or []:
        dj = jobs_by_id[d["job"]]
        # whole-step dependencies: asked for, or either side is a single step rather than frames
        if d.get("map", "same") == "all" or j["type"] == "ffmpeg_encode" or units(j) == [0] or units(dj) == [0]:
            out += [(d["job"], u) for u in units(dj)]
            continue
        lo, hi = d.get("range") or [min(units(dj)), max(units(dj))]
        if lo <= f <= hi and f in set(units(dj)):
            out.append((d["job"], f))
    return out


def unit_outputs(shot, j, f):
    t = j["type"]
    if t in ("ffmpeg_extract", "blender_render"):
        return [frame_path(shot, j["output"], f)]
    if t == "python_frames":
        return [frame_path(shot, o, f) for o in j["outputs"]]
    if t == "ffmpeg_encode":
        return [os.path.join(os.path.realpath(shot), j["output"])]
    if t == "blender_script":
        return [os.path.join(os.path.realpath(shot), o) for o in j.get("outputs") or []]
    if t == "compare":
        return [os.path.join(os.path.realpath(shot), j["output"])]
    return []


def cache_file(shot, spec):
    return os.path.join(safe_rel(shot, spec["workdir"], kind="dir"), ".vfxcache", "cache.json")


def load_cache(shot, spec):
    try:
        with open(cache_file(shot, spec)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def unit_keys(shot, spec, m):
    by = {j["id"]: j for j in spec["jobs"]}
    keys = {}
    for j in spec["jobs"]:
        st = _job_static(shot, j, m)
        for u in units(j):
            deps = [keys.get(f"{dj}:{du}") for dj, du in dep_units(j, u, by)]
            keys[f"{j['id']}:{u}"] = hashlib.sha256(json.dumps([st, u, deps]).encode()).hexdigest()[:24]
    return keys


def _outs_ok(outs, rec):
    if not outs:
        return rec is not None
    fps = []
    for o in outs:
        if not os.path.isfile(o):
            return False
        st = os.stat(o)
        fps.append([st.st_size, int(st.st_mtime * 1000)])
    return rec.get("out") == fps


def cache_plan(shot, spec, m):
    keys = unit_keys(shot, spec, m)
    cache = load_cache(shot, spec)
    plan = {}
    for j in spec["jobs"]:
        us = units(j)
        cached = [u for u in us if cache.get(f"{j['id']}:{u}", {}).get("key") == keys[f"{j['id']}:{u}"]
                  and _outs_ok(unit_outputs(shot, j, u), cache.get(f"{j['id']}:{u}"))]
        plan[j["id"]] = {"units": len(us), "cached": len(cached), "todo": len(us) - len(cached)}
    return plan


def estimate(shot, spec, plan):
    """Seconds from the last measured run of this pipeline, or None. Never invented."""
    try:
        with open(os.path.join(safe_rel(shot, spec["workdir"], kind="dir"), ".vfxcache", "timings.json")) as f:
            t = json.load(f)
    except (OSError, ValueError):
        return {"seconds": None, "source": spec.get("estimate_note") or "no measured run of this pipeline yet"}
    total = 0.0
    for j in spec["jobs"]:
        per = (t.get(j["id"]) or {}).get("unit_s")
        if per is None:
            return {"seconds": None, "source": "some steps have no measured time yet"}
        total += per * plan[j["id"]]["todo"] / max(1, j.get("workers", 1))
    return {"seconds": round(total), "source": "measured on the last run (steps added up, no overlap)"}


# ---------------------------------------------------------------- execution
def _verify_output(path, tools):
    from .frames import check_file
    if path.endswith(".npy"):
        try:
            with open(path, "rb") as f:
                head = f.read(10)
            return None if head[:6] == b"\x93NUMPY" else "not a .npy file"
        except OSError:
            return "missing"
    if path.endswith((".mov", ".mp4")):
        try:
            r = subprocess.run([tools["ffprobe"], "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries",
                                "stream=nb_read_frames", "-of", "csv=p=0", path], capture_output=True, text=True, timeout=600)
            n = int(r.stdout.strip().split(",")[0])
            return None if n > 0 else "no frames"
        except (OSError, ValueError, subprocess.SubprocessError):
            return "unreadable video"
    return check_file(path)


class Proc:
    def __init__(self, cmd, cwd, log, env, stdin=False, stdout_pipe=False):
        self.log = open(log, "ab")
        self.p = subprocess.Popen(cmd, cwd=cwd, env=env, start_new_session=True, stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
                                  stdout=subprocess.PIPE if stdout_pipe else self.log, stderr=self.log, bufsize=0)
        self.started = time.time()
        self.lines = []
        self.busy = None
        if stdout_pipe:
            threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for raw in iter(self.p.stdout.readline, b""):
            self.lines.append(raw.decode(errors="replace").strip())
            self.log.write(raw)

    def alive(self):
        return self.p.poll() is None

    def kill(self):
        if self.p.poll() is not None:
            return
        try:
            os.killpg(self.p.pid, signal.SIGTERM)
        except OSError:
            pass
        for _ in range(50):
            if self.p.poll() is not None:
                return
            time.sleep(0.1)
        try:
            os.killpg(self.p.pid, signal.SIGKILL)
        except OSError:
            pass


class Run:
    """One approved pipeline run. Writes state/runs/<rid>/progress.json about once a second."""

    def __init__(self, shot, req, spec, m, tools, key, poll=0.25):
        self.shot, self.req, self.spec, self.m, self.tools, self.key = shot, req, spec, m, tools, key
        self.rid = req["rid"]
        self.dir = sdir(shot, "runs", self.rid)
        os.makedirs(self.dir, exist_ok=True)
        self.poll = poll
        self.beat = None
        self.by = {j["id"]: j for j in spec["jobs"]}
        self.keys = unit_keys(shot, spec, m)
        self.cache = load_cache(shot, spec)
        self.cache_lock = threading.Lock()
        self.status = {}  # "job:unit" -> pending|running|done|cached|failed
        self.attempts = {}
        self.jobs = {}
        self.t0 = time.time()
        self.state = "running"
        self.error = None
        self.ops = {}
        for j in spec["jobs"]:
            jd = {"id": j["id"], "type": j["type"], "title": j.get("title") or j["id"], "state": "waiting", "started": None,
                  "ended": None, "procs": [], "times": [], "error": None, "last_progress": None, "verified": 0, "cached": 0,
                  "failed": 0, "total": len(units(j)), "workers": j.get("workers", 1), "restarts": 0}
            self.jobs[j["id"]] = jd
            for u in units(j):
                k = f"{j['id']}:{u}"
                c = self.cache.get(k)
                if c and c.get("key") == self.keys[k] and _outs_ok(unit_outputs(shot, j, u), c):
                    self.status[k] = "cached"
                    jd["cached"] += 1
                else:
                    self.status[k] = "pending"

    # ---- helpers
    def env(self, j):
        tooldirs = sorted({os.path.dirname(p) for p in self.tools.values() if p})
        e = {"PATH": os.pathsep.join(tooldirs + ["/usr/bin", "/bin", "/usr/sbin", "/sbin"]), "HOME": os.path.expanduser("~"),
             "LANG": "en_US.UTF-8", "TMPDIR": os.environ.get("TMPDIR", "/tmp"), "HF_HUB_OFFLINE": "1",
             "TRANSFORMERS_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1"}
        for k, v in (j.get("env") or {}).items():
            e[k] = str(v) if ENV_ALLOWED[k] == "int" else safe_rel(self.shot, v, kind="dir")
        return e

    def log(self, jid):
        return os.path.join(self.dir, f"{jid}.log")

    def ready(self, j, u):
        if self.spec.get("overlap", True):
            return all(self.status.get(f"{dj}:{du}") in ("done", "cached") for dj, du in dep_units(j, u, self.by))
        # one step at a time, in the order listed: every earlier step must be finished
        earlier = self.spec["jobs"][:[x["id"] for x in self.spec["jobs"]].index(j["id"])]
        return all(self.jobs[x["id"]]["state"] == "done" for x in earlier)

    def mark(self, j, u, ok, err=None):
        k = f"{j['id']}:{u}"
        jd = self.jobs[j["id"]]
        if ok:
            outs = unit_outputs(self.shot, j, u)
            bad = [o for o in outs if _verify_output(o, self.tools)]
            if bad:
                ok, err = False, f"output failed verification: {os.path.basename(bad[0])}"
        if ok:
            self.status[k] = "done"
            jd["verified"] += 1
            now = time.time()
            if jd["last_progress"]:
                jd["times"].append(now - jd["last_progress"])
                jd["times"] = jd["times"][-20:]
            jd["last_progress"] = now
            with self.cache_lock:
                fps = []
                for o in unit_outputs(self.shot, j, u):
                    st = os.stat(o)
                    fps.append([st.st_size, int(st.st_mtime * 1000)])
                self.cache[k] = {"key": self.keys[k], "out": fps}
        else:
            self.attempts[k] = self.attempts.get(k, 0) + 1
            if self.attempts[k] >= 3:
                self.status[k] = "failed"
                jd["failed"] += 1
                jd["error"] = err or "failed"
            else:
                self.status[k] = "pending"

    def save_cache(self):
        p = cache_file(self.shot, self.spec)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with self.cache_lock:
            atomic_write(p, json.dumps(self.cache))

    def progress(self):
        now = time.time()
        out = {"rid": self.rid, "pipeline": self.spec["pipeline"], "title": self.spec.get("title"), "state": self.state,
               "error": self.error, "started": round(self.t0, 1), "elapsed_s": round(now - self.t0, 1), "machine": ev.machine_kind(),
               "host": socket.gethostname(), "pid": os.getpid(), "overlap": self.spec.get("overlap", True), "t": round(now, 1),
               "jobs": [], "hardware": self.hw.summary() if getattr(self, "hw", None) else {"samples": 0}}
        for j in self.spec["jobs"]:
            jd = self.jobs[j["id"]]
            todo = jd["total"] - jd["cached"]
            recent = jd["times"][-8:]
            avg = sum(recent) / len(recent) if len(recent) >= 3 else None
            remaining = todo - jd["verified"] - jd["failed"]
            eta = None
            if avg is not None and jd["state"] == "running" and remaining > 0:
                eta = round(avg * remaining)  # avg is wall time between verified units, so parallel workers are included
            out["jobs"].append({k: jd[k] for k in ("id", "type", "title", "state", "verified", "cached", "failed", "total",
                                                   "workers", "error", "restarts")} | {
                "elapsed_s": round(((jd["ended"] or now) - jd["started"]), 1) if jd["started"] else None,
                "avg_unit_s": round(avg, 2) if avg is not None else None, "eta_s": eta,
                "started_t": round(jd["started"], 1) if jd["started"] else None, "ended_t": round(jd["ended"], 1) if jd["ended"] else None,
                "kept_previous": jd.get("kept_previous", 0),
                "pct": (100.0 if jd["state"] == "done" else None) if units(j) == [0] else
                       round(100.0 * (jd["verified"] + jd["cached"]) / jd["total"], 1),
                "running": sum(1 for p in jd["procs"] if p.alive())})
        atomic_write(os.path.join(self.dir, "progress.json"), json.dumps(out))
        return out

    # ---- job starters
    def start_job(self, j):
        jd = self.jobs[j["id"]]
        jd["state"], jd["started"], jd["last_progress"] = "running", time.time(), time.time()
        op = ev.Op(self.shot, f"pipeline {j['type']}", args=[self.rid, j["id"]], timeout=j.get("deadline_s"),
                   title=j.get("title"), purpose=j.get("purpose"))
        op.__enter__()
        self.ops[j["id"]] = op
        todo = [u for u in units(j) if self.status[f"{j['id']}:{u}"] == "pending"]
        for u in todo:
            self.status[f"{j['id']}:{u}"] = "queued"
        t = j["type"]
        if not todo:
            return
        self._keep_previous(j, todo)
        root = os.path.realpath(self.shot)
        if t == "ffmpeg_extract":
            out = tool_pattern(self.shot, j["output"], "ffmpeg")
            os.makedirs(os.path.dirname(out), exist_ok=True)
            cmd = [self.tools["ffmpeg"], "-v", "error", "-y", "-i", safe_rel(self.shot, j["input"])] + EXTRACT_PRESETS[j["preset"]] + \
                  ["-start_number", str(j["frames"][0]), "-frames:v", str(j["frames"][1] - j["frames"][0] + 1), out]
            jd["procs"].append(Proc(cmd, root, self.log(j["id"]), self.env(j)))
            jd["pending_units"] = todo
        elif t == "ffmpeg_encode":
            inp = tool_pattern(self.shot, j["input"], "ffmpeg")
            outp = os.path.join(root, j["output"])
            os.makedirs(os.path.dirname(outp), exist_ok=True)
            cmd = [self.tools["ffmpeg"], "-v", "error", "-y", "-framerate", str(j["framerate"]), "-start_number", str(j["frames"][0]),
                   "-i", inp]
            if j.get("audio"):
                cmd += ["-i", safe_rel(self.shot, j["audio"]), "-map", "0:v", "-map", "1:a:0"]
            cmd += ENCODE_PRESETS[j["preset"]] + (["-shortest"] if j.get("audio") else []) + [outp + ".partial" + os.path.splitext(outp)[1]]
            jd["procs"].append(Proc(cmd, root, self.log(j["id"]), self.env(j)))
            jd["pending_units"] = todo
            jd["final_rename"] = (outp + ".partial" + os.path.splitext(outp)[1], outp)
        elif t == "blender_render":
            outp = tool_pattern(self.shot, j["output"], "blender")
            os.makedirs(os.path.dirname(outp), exist_ok=True)
            cfg = os.path.join(self.dir, f"{j['id']}_setup.json")
            atomic_write(cfg, json.dumps({"persistent": bool(j.get("persistent", True)),
                                          "remap": {k: safe_rel(self.shot, v, kind="dir") for k, v in (j.get("remap") or {}).items()}}))
            contiguous = todo == list(range(todo[0], todo[-1] + 1))
            frames = ["-s", str(todo[0]), "-e", str(todo[-1]), "-a"] if contiguous else ["-f", blender_frames(todo)]
            cmd = [self.tools["blender"], "-b", safe_rel(self.shot, j["blend"]), "--python-exit-code", "1",
                   "-P", os.path.join(SCRIPTS, ENGINE_SCRIPTS["render_setup"]), "-o", outp, "-F", "OPEN_EXR"] + frames + ["--", cfg]
            jd["procs"].append(Proc(cmd, root, self.log(j["id"]), self.env(j)))
            jd["pending_units"] = todo
            jd["log_pos"] = 0
        elif t == "blender_script":
            cmd = [self.tools["blender"], "-b"] + ([safe_rel(self.shot, j["blend"])] if j.get("blend") else []) + \
                  ["--python-exit-code", "1", "-P", _script(self.shot, j["script"]), "--"] + list(j.get("args") or [])
            for o in j.get("outputs") or []:
                os.makedirs(os.path.dirname(os.path.join(root, o)), exist_ok=True)
            jd["procs"].append(Proc(cmd, root, self.log(j["id"]), self.env(j)))
            jd["pending_units"] = todo
        elif t == "python_frames":
            for o in j["outputs"]:
                os.makedirs(os.path.dirname(frame_path(self.shot, o, 0)), exist_ok=True)
            jd["pending_units"] = todo
            for _ in range(min(j.get("workers", 1), len(todo))):
                self._start_worker(j)
        elif t == "compare":
            from . import compare as cmp
            jd["thread_result"] = {}

            def work():
                try:
                    jd["thread_result"]["r"] = cmp.run_job(self.shot, j, self.tools)
                except Exception as e:  # reported as the job's failure
                    jd["thread_result"]["e"] = f"{type(e).__name__}: {e}"
            th = threading.Thread(target=work, daemon=True)
            th.start()
            jd["thread"] = th
            jd["pending_units"] = todo

    def _start_worker(self, j):
        jd = self.jobs[j["id"]]
        cmd = [self.tools["python"], "-u", _script(self.shot, j["script"])]
        p = Proc(cmd, safe_rel(self.shot, j["cwd"], kind="dir"), self.log(j["id"]), self.env(j), stdin=True, stdout_pipe=True)
        p.seen = 0
        jd["procs"].append(p)
        return p

    # ---- per-tick supervision
    def tick_job(self, j):
        jd = self.jobs[j["id"]]
        t = j["type"]
        now = time.time()
        if t == "python_frames":
            return self._tick_workers(j)
        p = jd["procs"][-1] if jd["procs"] else None
        if t == "blender_render" and p:
            self._scan_blender_log(j)
        if t == "ffmpeg_extract" and p:
            # a frame is complete once the next one exists or ffmpeg has finished
            for u in list(jd["pending_units"]):
                nxt = frame_path(self.shot, j["output"], u + 1)
                if self.status[f"{j['id']}:{u}"] == "queued" and (os.path.exists(nxt) or not p.alive()):
                    if os.path.exists(frame_path(self.shot, j["output"], u)):
                        self.mark(j, u, True)
                        jd["pending_units"].remove(u)
        if t == "compare" and not jd["thread"].is_alive():
            r = jd["thread_result"]
            for u in list(jd["pending_units"]):
                self.mark(j, u, "e" not in r, r.get("e"))
                jd["pending_units"].remove(u)
            if "e" in r:
                jd["error"] = r["e"]
                for u in units(j):
                    self.status[f"{j['id']}:{u}"] = "failed"
            return
        if p and not p.alive():
            code = p.p.returncode
            if t == "ffmpeg_encode" and code == 0 and jd.get("final_rename") and os.path.exists(jd["final_rename"][0]):
                os.replace(*jd["final_rename"])
            leftover = [u for u in jd["pending_units"] if self.status[f"{j['id']}:{u}"] == "queued"]
            for u in leftover:  # a clean exit still has to produce verified output for every unit
                self.mark(j, u, code == 0, None if code == 0 else f"process exited with code {code}")
            retry = [u for u in leftover if self.status[f"{j['id']}:{u}"] == "pending"]
            jd["pending_units"] = retry
            if not retry:
                if code != 0 and not jd["error"] and any(self.status[f"{j['id']}:{u}"] == "failed" for u in leftover):
                    jd["error"] = f"{t} exited with code {code}; see {os.path.basename(self.log(j['id']))}"
                return
            if jd["restarts"] < 2 and t in ("blender_render", "ffmpeg_extract"):
                jd["restarts"] += 1
                jd["procs"] = []
                self.start_job_restart(j)
                return
            for u in retry:
                self.status[f"{j['id']}:{u}"] = "failed"
                jd["failed"] += 1
            jd["error"] = jd["error"] or (f"{t} exited with code {code}" if code else f"{len(retry)} output(s) failed verification") + \
                f"; see {os.path.basename(self.log(j['id']))}"
            jd["pending_units"] = []

    def _keep_previous(self, j, todo):
        """Outputs this run is about to replace are moved, never overwritten:
        <workdir>/_previous/<this request>/<same relative path>. Only on the step's first start, so a retry
        within this run does not move this run's own partial work."""
        jd = self.jobs[j["id"]]
        if jd.get("kept"):
            return
        jd["kept"] = True
        wd = os.path.join(os.path.realpath(self.shot), self.spec["workdir"])
        dest = os.path.join(wd, "_previous", self.rid)
        moved = 0
        for u in todo:
            for p in unit_outputs(self.shot, j, u):
                if os.path.isfile(p) and not os.path.islink(p):
                    d = os.path.join(dest, os.path.relpath(p, wd))
                    os.makedirs(os.path.dirname(d), exist_ok=True)
                    os.replace(p, d)
                    moved += 1
        if moved:
            jd["kept_previous"] = moved
            with open(self.log(j["id"]), "a") as f:
                f.write(f"kept {moved} earlier output file(s) in {os.path.relpath(dest, os.path.realpath(self.shot))}\n")

    def start_job_restart(self, j):
        jd = self.jobs[j["id"]]
        st, lp = jd["started"], jd["last_progress"]
        op = self.ops.pop(j["id"], None)
        self.start_job(j)
        if op:  # keep one op per job: close the duplicate start
            self.ops[j["id"]].__exit__(None, None, None)
            self.ops[j["id"]] = op
        jd["started"], jd["last_progress"] = st, lp

    def _scan_blender_log(self, j):
        jd = self.jobs[j["id"]]
        try:
            with open(self.log(j["id"]), "rb") as f:
                f.seek(jd.get("log_pos", 0))
                data = f.read()
        except OSError:
            return
        nl = data.rfind(b"\n")
        if nl < 0:
            return
        jd["log_pos"] = jd.get("log_pos", 0) + nl + 1
        for line in data[:nl].decode(errors="replace").splitlines():
            m = re.search(r"Saved: '(.+)'", line)
            if not m:
                continue
            path = os.path.realpath(m.group(1))
            for u in list(jd["pending_units"]):
                if os.path.realpath(frame_path(self.shot, j["output"], u)) == path:
                    self.mark(j, u, True)
                    jd["pending_units"].remove(u)

    def _tick_workers(self, j):
        jd = self.jobs[j["id"]]
        for u in list(jd["pending_units"]):  # a frame whose input can never arrive fails instead of waiting forever
            if self.status[f"{j['id']}:{u}"] not in ("queued", "pending"):
                continue
            for dj, du in dep_units(j, u, self.by):
                ds = self.status.get(f"{dj}:{du}")
                if ds == "failed" or (ds not in ("done", "cached") and self.jobs[dj]["state"] in ("done", "failed", "cancelled")):
                    self.status[f"{j['id']}:{u}"] = "failed"
                    jd["failed"] += 1
                    jd["error"] = jd["error"] or f"frame {u}: its input from '{dj}' failed"
                    jd["pending_units"].remove(u)
                    break
        q = [u for u in jd["pending_units"] if self.status[f"{j['id']}:{u}"] in ("queued", "pending") and self.ready(j, u)]
        for p in list(jd["procs"]):
            while p.seen < len(p.lines):
                line = p.lines[p.seen]
                p.seen += 1
                m = re.match(r"^(done|fail) (\d+)(?: (.*))?$", line)
                if m and p.busy == int(m.group(2)):
                    u = p.busy
                    p.busy = None
                    self.mark(j, u, m.group(1) == "done", m.group(3))
                    if self.status[f"{j['id']}:{u}"] in ("done", "failed"):
                        jd["pending_units"].remove(u)
            if not p.alive():
                if p.busy is not None:  # crashed while working on a frame
                    u = p.busy
                    p.busy = None
                    self.mark(j, u, False, f"worker exited with code {p.p.returncode} on frame {u}")
                    if self.status[f"{j['id']}:{u}"] == "failed":
                        jd["pending_units"].remove(u)
                jd["procs"].remove(p)
                if jd["pending_units"]:
                    if jd["restarts"] >= 3:
                        jd["error"] = "workers keep crashing; stopped after 3 restarts"
                        for u in list(jd["pending_units"]):
                            self.status[f"{j['id']}:{u}"] = "failed"
                            jd["failed"] += 1
                        jd["pending_units"] = []
                        return
                    jd["restarts"] += 1
                    self._start_worker(j)
                continue
            if p.busy is None:
                q = [u for u in jd["pending_units"] if self.status[f"{j['id']}:{u}"] in ("queued", "pending") and self.ready(j, u)]
                if q:
                    u = q[0]
                    self.status[f"{j['id']}:{u}"] = "running"
                    p.busy = u
                    try:
                        p.p.stdin.write(f"{u}\n".encode())
                        p.p.stdin.flush()
                    except OSError:
                        pass
        if not jd["pending_units"]:
            for p in jd["procs"]:
                try:
                    p.p.stdin.close()
                except OSError:
                    pass

    # ---- main loop
    def run(self):
        ev.append(self.shot, "note", source="runner", title=f"Started: {self.spec.get('title') or self.spec['pipeline']}",
                  summary=f"run {self.rid}")
        last_save = 0.0
        self.hw = HardwareLog(os.path.join(self.dir, "hardware.jsonl")).start()
        try:
            while True:
                now = time.time()
                if cancel_requested(self.shot, self.rid, self.key):
                    self.stop("cancelled", "cancelled from the Studio")
                    break
                if stop_requested() == "now":
                    self.stop("cancelled", "stopped from the Studio with the runner")
                    break
                for j in self.spec["jobs"]:
                    jd = self.jobs[j["id"]]
                    if jd["state"] == "waiting":
                        todo = [u for u in units(j) if self.status[f"{j['id']}:{u}"] == "pending"]
                        if not todo:
                            if all(self.status[f"{j['id']}:{u}"] == "cached" for u in units(j)):
                                jd["state"], jd["started"], jd["ended"] = "done", now, now
                            continue
                        if any(self.jobs[d["job"]]["state"] in ("failed", "cancelled", "interrupted") for d in j.get("deps") or []):
                            jd["state"], jd["error"] = "failed", "an earlier step failed"
                            continue
                        # frame workers start as soon as one frame is ready; whole-process steps once every input is verified
                        go = any(self.ready(j, u) for u in todo) if j["type"] == "python_frames" else all(self.ready(j, u) for u in todo)
                        if go:
                            try:
                                self.start_job(j)
                            except Exception as e:  # a step that cannot start fails clearly instead of stopping the runner
                                self._fail_job(j, f"could not start: {type(e).__name__}: {e}"[:300])
                    elif jd["state"] == "running":
                        self.tick_job(j)
                        deadline = j.get("deadline_s")
                        stall = j.get("stall_s", 900)
                        waiting = j["type"] == "python_frames" and not any(self.ready(j, u) for u in jd["pending_units"]) \
                            and not any(p.busy is not None for p in jd["procs"])
                        if waiting:
                            jd["last_progress"] = now  # waiting for earlier steps is not a stall
                        if deadline and now - jd["started"] > deadline:
                            self._fail_job(j, f"took longer than its {deadline} s deadline")
                        elif not waiting and now - (jd["last_progress"] or now) > stall:
                            self._fail_job(j, f"no verified progress for {stall} s (stalled)")
                        elif not jd["pending_units"] and not any(p.alive() for p in jd["procs"]) and \
                                (j["type"] != "compare" or not jd["thread"].is_alive()):
                            failed = [u for u in units(j) if self.status[f"{j['id']}:{u}"] not in ("done", "cached")]
                            jd["state"] = "failed" if failed else "done"
                            jd["ended"] = now
                            if failed and not jd["error"]:
                                jd["error"] = f"{len(failed)} unit(s) failed"
                            self._close_op(j)
                states = [self.jobs[j["id"]]["state"] for j in self.spec["jobs"]]
                if now - last_save > 1.0:
                    self.save_cache()
                    self.progress()
                    if self.beat:
                        self.beat()  # the runner stays visibly alive during long runs
                    last_save = now
                if all(s in ("done", "failed") for s in states):
                    self.state = "done" if all(s == "done" for s in states) else "failed"
                    if self.state == "failed":
                        self.error = next(self.jobs[j["id"]]["error"] for j in self.spec["jobs"] if self.jobs[j["id"]]["state"] == "failed")
                    break
                time.sleep(self.poll)
        except BaseException as e:
            self.stop("interrupted", f"runner stopped: {type(e).__name__}")
            raise
        finally:
            self.hw.close()
            self.save_cache()
            self._timings()
            self.progress()
            ev.append(self.shot, "note", source="runner", status={"done": "PASS"}.get(self.state, "FAIL"),
                      title=f"{'Finished' if self.state == 'done' else 'Stopped'}: {self.spec.get('title') or self.spec['pipeline']}",
                      summary=f"run {self.rid}: {self.state} in {round(time.time() - self.t0)} s" + (f" ({self.error})" if self.error else ""))
        return self.state

    def _close_op(self, j, status=None):
        op = self.ops.pop(j["id"], None)
        if op:
            jd = self.jobs[j["id"]]
            op.status = status or ("PASS" if jd["state"] == "done" else "FAIL")
            op.summary = {"verified": jd["verified"], "cached": jd["cached"], "failed": jd["failed"], "total": jd["total"]}
            op.errors = [jd["error"]] if jd["error"] else None
            op.__exit__(None, None, None)

    def _fail_job(self, j, why):
        jd = self.jobs[j["id"]]
        for p in jd["procs"]:
            p.kill()
        jd["state"], jd["error"], jd["ended"] = "failed", why, time.time()
        for u in units(j):
            if self.status[f"{j['id']}:{u}"] in ("queued", "running", "pending"):
                self.status[f"{j['id']}:{u}"] = "failed"
                jd["failed"] += 1
        self._close_op(j)

    def stop(self, state, why):
        for j in self.spec["jobs"]:
            jd = self.jobs[j["id"]]
            for p in jd["procs"]:
                p.kill()
            if jd["state"] == "running":
                jd["state"], jd["error"], jd["ended"] = state, why, time.time()
                self._close_op(j, "FAIL")
        self.state, self.error = state, why

    def _timings(self):
        p = os.path.join(safe_rel(self.shot, self.spec["workdir"], kind="dir"), ".vfxcache", "timings.json")
        try:
            with open(p) as f:
                t = json.load(f)
        except (OSError, ValueError):
            t = {}
        for j in self.spec["jobs"]:
            jd = self.jobs[j["id"]]
            if jd["state"] == "done" and jd["verified"] and jd["started"]:
                t[j["id"]] = {"unit_s": round((jd["ended"] - jd["started"]) * max(1, jd["workers"]) / jd["verified"], 3)}
        os.makedirs(os.path.dirname(p), exist_ok=True)
        atomic_write(p, json.dumps(t))


class HardwareLog:
    """Samples CPU, GPU, memory, pressure and swap every few seconds while a run is active and keeps
    the readings in runs/<rid>/hardware.jsonl. Readings the machine does not provide stay unavailable."""

    def __init__(self, path, every=3.0):
        self.path, self.every = path, every
        self.stop_ev = threading.Event()
        self.rows = []
        self.th = threading.Thread(target=self._loop, daemon=True)

    def start(self):
        self.th.start()
        return self

    def _loop(self):
        try:
            from .telemetry import Sampler
            s = Sampler(disk_path=os.path.dirname(self.path))
        except Exception:
            return
        while not self.stop_ev.wait(self.every):
            try:
                r = s.sample()
            except Exception:
                continue
            g = lambda k, f: r[k].get(f) if r.get(k, {}).get("available") else None
            row = {"t": r["t"], "cpu": g("cpu", "busy_pct"), "gpu": g("gpu", "busy_pct"), "mem_gb": g("memory", "used_gb"),
                   "mem_pct": g("memory", "used_pct"), "pressure": g("pressure", "level"), "swap_gb": g("swap", "used_gb"),
                   "thermal": g("thermal", "level")}
            self.rows.append(row)
            try:
                with open(self.path, "a") as f:
                    f.write(json.dumps(row) + "\n")
            except OSError:
                pass

    def close(self):
        self.stop_ev.set()
        self.th.join(timeout=10)

    def summary(self):
        rows = list(self.rows)
        if not rows:
            return {"samples": 0}

        def stat(k):
            v = [r[k] for r in rows if r.get(k) is not None]
            return {"avg": round(sum(v) / len(v), 1), "peak": max(v)} if v else None
        order = {"normal": 0, "warning": 1, "critical": 2}
        levels = [r["pressure"] for r in rows if r.get("pressure")]
        swaps = [r["swap_gb"] for r in rows if r.get("swap_gb") is not None]
        return {"samples": len(rows), "every_s": self.every, "cpu_pct": stat("cpu"), "gpu_pct": stat("gpu"),
                "memory_used_gb": stat("mem_gb"), "memory_used_pct": stat("mem_pct"),
                "pressure_worst": max(levels, key=lambda x: order.get(x, 3)) if levels else None,
                "pressure_non_normal_samples": sum(1 for x in levels if x != "normal"),
                "swap_growth_gb": round(swaps[-1] - swaps[0], 2) if len(swaps) > 1 else None,
                "thermal_levels": sorted({r["thermal"] for r in rows if r.get("thermal")})}


# ---------------------------------------------------------------- the runner service
def discover_shots(root):
    from .studio import Hub
    h = Hub.__new__(Hub)
    h.root = os.path.realpath(root)
    h.shots, h.lock = {}, threading.Lock()
    Hub.discover(h)
    return {sid: s["path"] for sid, s in h.shots.items()}


def find_root(shot):
    d = os.path.realpath(shot)
    while d != os.path.dirname(d):
        if os.path.isfile(os.path.join(d, "_studio", "runner.json")):
            return d
        d = os.path.dirname(d)
    return None


def published_tools(shot):
    root = find_root(shot)
    if not root:
        return None
    try:
        with open(os.path.join(root, "_studio", "runner.json")) as f:
            ident = json.load(f).get("tools_identity")
    except (OSError, ValueError):
        return None
    return {"_identity": ident} if ident else None


def heartbeat(root, extra):
    p = os.path.join(root, "_studio", "runner.json")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    atomic_write(p, json.dumps(dict(extra, t=round(time.time(), 1), pid=os.getpid(), host=socket.gethostname(),
                                    machine=ev.machine_kind(), engine=__version__)))


class Beat:
    """Keeps runner.json fresh every few seconds from its own thread, so long checks (hashing large
    reference folders before a run) never make the runner look offline."""

    def __init__(self, root, base, every=5.0):
        self.root, self.base, self.every = root, base, every
        self.fields = {"state": "idle"}
        self.lock = threading.Lock()
        self.stop_ev = threading.Event()
        self.th = threading.Thread(target=self._loop, daemon=True)
        self.th.start()

    def set(self, **fields):
        self.fields = fields
        self.write()

    def write(self):
        with self.lock:
            heartbeat(self.root, dict(self.base, **self.fields, stop_requested=stop_requested()))

    def _loop(self):
        while not self.stop_ev.wait(self.every):
            try:
                self.write()
            except OSError:
                pass

    def close(self, **fields):
        self.stop_ev.set()
        self.th.join(timeout=5)
        self.fields = fields
        self.write()


def serve(root, once=False, poll=1.0):
    """Watch every shot under root for approved requests and run them one at a time."""
    root = os.path.realpath(root)
    key = load_key(create=True)
    tools = load_tools(create=True)
    os.makedirs(CONFIG_DIR, mode=0o700, exist_ok=True)
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # a polite stop still marks the run and the heartbeat
    lock = FileLock(os.path.join(CONFIG_DIR, "runner.lock"), timeout=1)
    try:
        lock.__enter__()
    except Exception:
        print(json.dumps({"ok": False, "error": "another runner is already running on this machine"}))
        return 2
    try:
        os.unlink(stop_path())  # a stop request belongs to the runner that was running then
    except OSError:
        pass
    print(f"VFX runner {__version__} watching {root}\nTrusted tools ({tools_path()}):")
    for k, v in tools.items():
        print(f"  {k}: {v}")
    print("Runs only approved requests. Stop with Ctrl+C.", flush=True)
    from .common import pid_alive
    for sid, shot in discover_shots(root).items():  # runs left "running" by a runner that died
        for req in list_requests(shot):
            p = sdir(shot, "runs", req["rid"], "progress.json")
            try:
                with open(p) as f:
                    pr = json.load(f)
            except (OSError, ValueError):
                continue
            if pr.get("state") == "running" and pr.get("host") == socket.gethostname() and not pid_alive(pr.get("pid")):
                pr.update(state="interrupted", error="the runner stopped during this run; outputs verified so far are kept")
                atomic_write(p, json.dumps(pr))
                ev.append(shot, "note", source="runner", status="FAIL", title="Run interrupted",
                          summary=f"run {req['rid']} stopped when the runner stopped")
    ident = tool_identity(tools, [k for k, v in tools.items() if v])
    beat_ = Beat(root, {"tools": tools, "tools_identity": ident})
    try:
        while True:
            beat_.set(state="idle")
            for sid, shot in discover_shots(root).items():
                for req in list_requests(shot):
                    if req["status"] != "approved":
                        continue
                    beat_.set(state="checking", shot=sid, rid=req["rid"])  # re-verifying inputs before the run
                    try:
                        now_hash, spec, m = current_hash(shot, req, tools)
                        problem = check_approval(shot, req["rid"], key, now_hash)
                    except SpecError as e:
                        problem = str(e)
                    if problem:
                        atomic_write(sdir(shot, "requests", req["rid"] + ".declined"), problem)
                        ev.append(shot, "note", source="runner", status="FAIL", title="Approval no longer valid",
                                  summary=f"request {req['rid']}: {problem}. Submit it again for a new approval.")
                        continue
                    if not consume(shot, req["rid"]):
                        continue  # someone else already started it: never run twice
                    beat_.set(state="running", shot=sid, rid=req["rid"])
                    with KeepAwake():
                        run = Run(shot, req, spec, m, tools, key)
                        run.beat = beat_.write
                        run.run()
                    beat_.set(state="idle")
                    if stop_requested():
                        break
                if stop_requested():
                    break
            if stop_requested():
                print("Stopped from the Studio.", flush=True)
                return 0
            if once:
                return 0
            time.sleep(poll)
    except (KeyboardInterrupt, SystemExit):
        return 0
    finally:
        try:
            os.unlink(stop_path())
        except OSError:
            pass
        beat_.close(state="stopped")
        lock.__exit__(None, None, None)
