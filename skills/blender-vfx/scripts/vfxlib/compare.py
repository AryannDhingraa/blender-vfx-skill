"""Deterministic comparisons for reproducibility: video against video, EXR/PNG frames against frames,
scene fingerprint against fingerprint. Used by the runner's `compare` job type and by `vfx.py compare`.

Numbers reported, never a verdict invented from them:
  video   frame count, frame rate, colour tags, per-frame PSNR and SSIM (ffmpeg), duplicate frames,
          brightness series and the largest difference in frame-to-frame brightness change (temporal)
  frames  per-frame PSNR of tone-mapped RGB (x / (1 + x), so HDR values compare fairly), alpha PSNR,
          largest absolute difference, missing frames on either side
  scene   sections that differ between two scene fingerprints, with the first few differences
"""
import json
import math
import os
import re
import subprocess
import tempfile

from .common import atomic_write


def _probe(ffprobe, path):
    r = subprocess.run([ffprobe, "-v", "error", "-select_streams", "v:0", "-count_frames", "-show_entries",
                        "stream=codec_name,width,height,r_frame_rate,nb_read_frames,pix_fmt,color_range,color_space,color_transfer,color_primaries",
                        "-of", "json", path], capture_output=True, text=True, timeout=900)
    s = (json.loads(r.stdout or "{}").get("streams") or [{}])[0]
    return s


def _series(ffmpeg, path):
    """Per-frame mean luma and md5 (for duplicates)."""
    with tempfile.TemporaryDirectory() as t:
        y = os.path.join(t, "y.txt")
        subprocess.run([ffmpeg, "-v", "error", "-i", path, "-vf", f"signalstats,metadata=print:key=lavfi.signalstats.YAVG:file={y}",
                        "-f", "null", "-"], timeout=1800, check=False)
        with open(y) as f:
            yavg = [float(v) for v in re.findall(r"YAVG=([\d.]+)", f.read())]
    md5 = subprocess.run([ffmpeg, "-v", "error", "-i", path, "-map", "0:v", "-f", "framemd5", "-"], capture_output=True, text=True,
                         timeout=1800).stdout
    hashes = [l.split(",")[-1].strip() for l in md5.splitlines() if l and not l.startswith("#")]
    return yavg, hashes


def video(ffmpeg, ffprobe, a, b):
    pa, pb = _probe(ffprobe, a), _probe(ffprobe, b)
    with tempfile.TemporaryDirectory() as t:
        ps, ss = os.path.join(t, "psnr.log"), os.path.join(t, "ssim.log")
        flt = f"[0:v]format=yuv444p10le,split[a1][a2];[1:v]format=yuv444p10le,split[b1][b2];[a1][b1]psnr=stats_file={ps};[a2][b2]ssim=stats_file={ss}"
        subprocess.run([ffmpeg, "-v", "error", "-i", a, "-i", b, "-lavfi", flt, "-f", "null", "-"], timeout=3600, check=False)
        with open(ps) as f:
            psnr = [float(m) if m != "inf" else math.inf for m in re.findall(r"psnr_avg:(\S+)", f.read())]
        with open(ss) as f:
            ssim = [float(m) for m in re.findall(r"All:([\d.]+)", f.read())]
    ya, ha = _series(ffmpeg, a)
    yb, hb = _series(ffmpeg, b)
    n = min(len(ya), len(yb))
    da = [ya[i + 1] - ya[i] for i in range(n - 1)]
    db = [yb[i + 1] - yb[i] for i in range(n - 1)]
    worst_t = max((abs(x - y), i + 2) for i, (x, y) in enumerate(zip(da, db))) if n > 1 else (0.0, None)
    finite = [p for p in psnr if p != math.inf]
    tags = ("color_range", "color_space", "color_transfer", "color_primaries")
    return {"kind": "video", "a": os.path.basename(a), "b": os.path.basename(b),
            "frames": [int(pa.get("nb_read_frames") or 0), int(pb.get("nb_read_frames") or 0)],
            "fps": [pa.get("r_frame_rate"), pb.get("r_frame_rate")], "size": [[pa.get("width"), pa.get("height")], [pb.get("width"), pb.get("height")]],
            "pix_fmt": [pa.get("pix_fmt"), pb.get("pix_fmt")], "colour_tags": {k: [pa.get(k), pb.get(k)] for k in tags},
            "psnr": {"min": round(min(finite), 2) if finite else None, "mean": round(sum(finite) / len(finite), 2) if finite else None,
                     "identical_frames": len(psnr) - len(finite), "worst_frame": (finite.index(min(finite)) + 1) if finite else None},
            "ssim": {"min": round(min(ssim), 5) if ssim else None, "mean": round(sum(ssim) / len(ssim), 5) if ssim else None,
                     "worst_frame": ssim.index(min(ssim)) + 1 if ssim else None},
            "unique_frames": [len(set(ha)), len(set(hb))],
            "temporal": {"largest_brightness_step_difference": round(worst_t[0], 3), "at_frame": worst_t[1]},
            "luma_mean": [round(sum(ya) / len(ya), 3) if ya else None, round(sum(yb) / len(yb), 3) if yb else None]}


def _read(path):
    if path.lower().endswith(".npy"):
        import numpy as np
        d = np.load(path).astype(np.float32)
        return d[..., None] if d.ndim == 2 else d
    if path.lower().endswith(".exr"):
        try:  # the OpenEXR package reads Blender's EXRs; OpenCV's reader can refuse them
            import OpenEXR
            import numpy as np
            ch = OpenEXR.File(path).channels()
            for k in ("RGBA", "RGB"):
                if k in ch:
                    return np.nan_to_num(ch[k].pixels.astype(np.float32))
            names = [n for n in ("R", "G", "B", "A") if n in ch]
            if names:
                return np.nan_to_num(np.dstack([ch[n].pixels for n in names]).astype(np.float32))
        except ImportError:
            pass
    os.environ.setdefault("OPENCV_IO_ENABLE_OPENEXR", "1")
    import cv2
    im = cv2.imread(path, cv2.IMREAD_UNCHANGED)
    if im is None:
        return None
    import numpy as np
    im = im.astype(np.float32)
    if path.lower().endswith(".png") and im.max() > 255:
        im /= 65535.0
    elif path.lower().endswith((".png", ".jpg")):
        im /= 255.0
    return im


def frames(pat_a, pat_b, first, last):
    import numpy as np
    per, missing_a, missing_b, unreadable, worst_abs = [], [], [], [], 0.0
    for f in range(first, last + 1):
        pa, pb = ("%04d" % f).join(pat_a.rsplit("####", 1)), ("%04d" % f).join(pat_b.rsplit("####", 1))
        a = _read(pa) if os.path.exists(pa) else None
        b = _read(pb) if os.path.exists(pb) else None
        if a is None:
            (missing_a if not os.path.exists(pa) else unreadable).append(f"a:{f}" if os.path.exists(pa) else f)
        if b is None:
            (missing_b if not os.path.exists(pb) else unreadable).append(f"b:{f}" if os.path.exists(pb) else f)
        if a is None or b is None or a.shape != b.shape:
            continue
        rgb_a, rgb_b = a[..., :3], b[..., :3]
        ta, tb = rgb_a / (1 + np.abs(rgb_a)), rgb_b / (1 + np.abs(rgb_b))
        mse = float(np.mean((ta - tb) ** 2))
        psnr = 99.0 if mse == 0 else 10 * math.log10(1.0 / mse)
        al = None
        if a.shape[-1] == 4:
            amse = float(np.mean((a[..., 3] - b[..., 3]) ** 2))
            al = 99.0 if amse == 0 else 10 * math.log10(1.0 / amse)
        diff = float(np.max(np.abs(a - b)))
        worst_abs = max(worst_abs, diff)
        per.append((f, psnr, al, diff == 0.0))
    ps = [p for _, p, _, _ in per]
    return {"kind": "frames", "compared": len(per), "missing_a": missing_a, "missing_b": missing_b, "unreadable": unreadable,
            "psnr_tonemapped": {"min": round(min(ps), 2) if ps else None, "mean": round(sum(ps) / len(ps), 2) if ps else None,
                                "worst_frame": min(per, key=lambda x: x[1])[0] if per else None},
            "alpha_psnr_min": round(min(a for _, _, a, _ in per if a is not None), 2) if any(a is not None for _, _, a, _ in per) else None,
            "bit_identical_frames": sum(1 for *_, same in per if same),
            "differing_frames": [f for f, _, _, same in per if not same][:400],
            "largest_abs_difference": round(worst_abs, 6)}


def _flat(d, prefix=""):
    out = {}
    if isinstance(d, dict):
        for k, v in d.items():
            out.update(_flat(v, f"{prefix}/{k}" if prefix else str(k)))
    elif isinstance(d, list) and d and all(isinstance(x, (list, dict)) for x in d):
        for i, v in enumerate(d):
            out.update(_flat(v, f"{prefix}[{i}]"))
    else:
        out[prefix] = d
    return out


def scene(path_a, path_b, tol=1e-3):
    with open(path_a) as f:
        a = json.load(f)
    with open(path_b) as f:
        b = json.load(f)
    fa, fb = _flat({k: v for k, v in a.items() if k not in ("hash", "sampled_frames")}), _flat({k: v for k, v in b.items() if k not in ("hash", "sampled_frames")})
    diffs = []
    for k in sorted(set(fa) | set(fb)):
        va, vb = fa.get(k, "<missing>"), fb.get(k, "<missing>")
        if va == vb:
            continue
        if isinstance(va, list) and isinstance(vb, list) and len(va) == len(vb) and all(isinstance(x, (int, float)) for x in va + vb):
            if max(abs(x - y) for x, y in zip(va, vb)) <= tol:
                continue
        if isinstance(va, (int, float)) and isinstance(vb, (int, float)) and abs(va - vb) <= tol:
            continue
        diffs.append({"key": k, "a": va, "b": vb})
    sections = sorted({d["key"].split("/")[0] for d in diffs})
    import hashlib
    same_bytes = hashlib.sha256(open(path_a, "rb").read()).digest() == hashlib.sha256(open(path_b, "rb").read()).digest()
    return {"kind": "scene", "identical_hash": a.get("hash") is not None and a.get("hash") == b.get("hash"),
            "byte_identical": same_bytes, "tolerance": tol, "differences": len(diffs), "sections_differing": sections,
            "first_differences": diffs[:25], "objects": [len(a.get("objects", {})), len(b.get("objects", {}))],
            "materials": [len(a.get("materials", {})), len(b.get("materials", {}))]}


def run_job(shot, j, tools):
    from .runner import safe_rel
    root = os.path.realpath(shot)
    if j["kind"] == "video":
        rep = video(tools["ffmpeg"], tools["ffprobe"], safe_rel(shot, j["a"]), safe_rel(shot, j["b"]))
    elif j["kind"] == "frames":
        rep = frames(os.path.join(root, j["a"]), os.path.join(root, j["b"]), j["frames"][0], j["frames"][1])
        if rep["compared"] == 0:  # a comparison that compared nothing is a failure, not a pass
            raise RuntimeError(f"no frame pairs could be compared (missing a {rep['missing_a'][:5]}, b {rep['missing_b'][:5]}, unreadable {rep['unreadable'][:5]})")
    else:
        rep = scene(safe_rel(shot, j["a"]), safe_rel(shot, j["b"]))
    out = os.path.join(root, j["output"])
    os.makedirs(os.path.dirname(out), exist_ok=True)
    atomic_write(out, json.dumps(rep, indent=1))
    return rep
