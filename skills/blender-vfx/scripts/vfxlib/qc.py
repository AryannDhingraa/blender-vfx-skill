"""Deterministic shot inspection: the measurable half of the VFX supervisor (M4).

  vfx.py qc OUTPUT.mov [--plate PLATE.mov] [--out DIR] [--baseline OLD/inspect.json]

Everything here is measured, never judged by eye. It writes:
  inspect.json      technical facts, per-frame measurements, flags (category, severity, frames, evidence)
  contact_sheet.jpg 16 frames across the shot, with frame numbers
  timeline.png      output and plate brightness, the lift between them, and the effect's area
  evidence/         for each flag: the full frame, a crop around the effect, and a difference image vs the plate
  regression.json   with --baseline: which flags and key measurements improved, stayed or got worse

Flags only say where a number is unusual and how unusual. Whether it is a visible problem, and why,
is for the visual review (AI or human) that reads these files, and every finding there must say
whether it is a measured fact, a visual observation, a suspected cause or a verified cause.
"""
import json
import os
import subprocess

AW, AH = 640, 360          # analysis size
DIFF_T = 14                # 0..255: output differs from plate (the effect's footprint)
SEV = ("info", "minor", "major", "critical")


def _probe(ffprobe, path):
    r = subprocess.run([ffprobe, "-v", "error", "-select_streams", "v:0", "-count_frames", "-show_entries",
                        "stream=width,height,r_frame_rate,pix_fmt,nb_read_frames,color_range,color_space,color_transfer,color_primaries,codec_name",
                        "-of", "json", path], capture_output=True, text=True, timeout=600)
    s = json.loads(r.stdout or "{}").get("streams", [{}])[0]
    a = subprocess.run([ffprobe, "-v", "error", "-select_streams", "a", "-show_entries", "stream=codec_name,sample_rate,channels",
                        "-of", "json", path], capture_output=True, text=True, timeout=120)
    s["audio"] = json.loads(a.stdout or "{}").get("streams", [])
    keys = ("color_range", "color_space", "color_transfer", "color_primaries")
    if any(k not in s for k in keys):  # some containers only carry colour info in the frames themselves
        fr = subprocess.run([ffprobe, "-v", "error", "-select_streams", "v:0", "-read_intervals", "%+#1", "-show_entries",
                             "frame=" + ",".join(keys), "-of", "json", path], capture_output=True, text=True, timeout=120)
        f0 = (json.loads(fr.stdout or "{}").get("frames") or [{}])[0]
        for k in keys:
            if k not in s and k in f0:
                s[k] = f0[k]
                s.setdefault("colour_from_frames", True)
    return s


def _frames(ffmpeg, path, w=AW, h=AH):
    """Yields RGB uint8 frames at analysis size."""
    import numpy as np
    p = subprocess.Popen([ffmpeg, "-v", "error", "-i", path, "-vf", f"scale={w}:{h}:flags=area", "-f", "rawvideo",
                          "-pix_fmt", "rgb24", "-"], stdout=subprocess.PIPE)
    n = w * h * 3
    try:
        while True:
            b = p.stdout.read(n)
            if len(b) < n:
                break
            yield np.frombuffer(b, np.uint8).reshape(h, w, 3)
    finally:
        p.stdout.close()
        p.wait()


def _full_frame(ffmpeg, path, n, out):
    subprocess.run([ffmpeg, "-v", "error", "-y", "-i", path, "-vf", f"select=eq(n\\,{n})", "-vsync", "0", "-frames:v", "1", out],
                   timeout=300)
    return out if os.path.exists(out) else None


def _stats(img):
    import cv2
    import numpy as np
    f = img.astype(np.float32)
    y = f @ np.array([0.2126, 0.7152, 0.0722], np.float32)
    hp = y - cv2.GaussianBlur(y, (0, 0), 1.5)
    return y, {"luma": float(y.mean()), "clip_hi_pct": float((img.max(axis=2) >= 254).mean() * 100),
               "crush_pct": float((y <= 2).mean() * 100), "sharpness": float(cv2.Laplacian(y, cv2.CV_32F).var()),
               "noise": float(np.median(np.abs(hp)) * 1.4826)}


def _region(o, p, yo, yp):
    """Where and how the output differs from the plate, and how the effect sits in the plate there."""
    import cv2
    import numpy as np
    d = np.abs(o.astype(np.int16) - p.astype(np.int16)).max(axis=2)
    m = (d > DIFF_T).astype(np.uint8)
    m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    area = float(m.mean() * 100)
    out = {"lift": float(yo.mean() - yp.mean()), "diff_mean": float(d.mean()), "area_pct": area}
    if area < 0.05:
        return out, m
    ys, xs = np.nonzero(m)
    out.update(cx=float(xs.mean()), cy=float(ys.mean()), bbox=[int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())])
    ring = cv2.dilate(m, np.ones((15, 15), np.uint8)) - m           # plate just around the effect
    hpo = np.abs(yo - cv2.GaussianBlur(yo, (0, 0), 1.5))
    if ring.sum() > 50 and m.sum() > 50:
        inside, around = hpo[m > 0], hpo[ring > 0]
        out["grain_ratio"] = float(np.median(inside) / max(np.median(around), 1e-3))  # <1: effect cleaner than the plate
        lap = np.abs(cv2.Laplacian(yo, cv2.CV_32F))
        out["sharp_ratio"] = float(lap[m > 0].mean() / max(lap[ring > 0].mean(), 1e-3))
        edge = cv2.morphologyEx(m, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8))
        out["edge_contrast"] = float(np.abs(yo - yp)[edge > 0].mean())
    return out, m


def _robust_z(xs):
    import numpy as np
    a = np.asarray(xs, np.float64)
    med = np.median(a)
    mad = np.median(np.abs(a - med)) * 1.4826 or 1e-6
    return (a - med) / mad


def inspect(output, plate=None, out_dir=None, ffmpeg="ffmpeg", ffprobe="ffprobe", baseline=None):
    import cv2
    import numpy as np
    out_dir = out_dir or os.path.splitext(output)[0] + "_inspect"
    os.makedirs(os.path.join(out_dir, "evidence"), exist_ok=True)
    tech = {"output": _probe(ffprobe, output)}
    if plate:
        tech["plate"] = _probe(ffprobe, plate)
    per, flags = [], []

    def flag(fid, category, severity, frames, measurement, evidence):
        frames = [int(x) for x in frames]
        flags.append({"id": fid, "category": category, "severity": severity, "frames": frames, "kind": "measured",
                      "measurement": measurement, "evidence": evidence})

    # technical facts
    o_s = tech["output"]
    if plate:
        p_s = tech["plate"]
        for k in ("width", "height", "r_frame_rate", "nb_read_frames"):
            if str(o_s.get(k)) != str(p_s.get(k)):
                flag(f"tech_{k}", "technical", "major", [], {k: [o_s.get(k), p_s.get(k)]}, f"{k} differs from the plate")
        for k in ("color_transfer", "color_primaries", "color_space", "color_range"):
            if o_s.get(k) in (None, "unknown") and p_s.get(k) not in (None, "unknown"):
                flag(f"tech_{k}_missing", "technical", "minor", [], {k: [o_s.get(k), p_s.get(k)]},
                     f"{k} tag missing on the output (plate: {p_s.get(k)}); players may guess the colour")
            elif o_s.get(k) != p_s.get(k) and o_s.get(k) not in (None, "unknown"):
                flag(f"tech_{k}_differs", "technical", "major", [], {k: [o_s.get(k), p_s.get(k)]}, f"{k} differs from the plate")
    if not o_s.get("audio"):
        flag("tech_no_audio", "technical", "info", [], {}, "no audio stream")

    # per-frame measurements
    plate_iter = _frames(ffmpeg, plate) if plate else None
    prev = None
    masks = {}
    for i, o in enumerate(_frames(ffmpeg, output)):
        yo, st = _stats(o)
        st["frame"] = i + 1
        if plate_iter is not None:
            p = next(plate_iter, None)
            if p is not None:
                yp, ps = _stats(p)
                st["plate_luma"], st["plate_noise"] = ps["luma"], ps["noise"]
                reg, m = _region(o, p, yo, yp)
                st.update(reg)
                if reg["area_pct"] >= 0.05:
                    masks[i + 1] = m
        st["dup_prev"] = bool(prev is not None and np.array_equal(prev, o))
        prev = o
        per.append(st)
    n = len(per)
    if not n:
        raise RuntimeError("no frames decoded from the output")

    # temporal: brightness steps that stand out from the shot's own rhythm
    lum = np.array([p["luma"] for p in per])
    steps = np.abs(np.diff(lum))
    if len(steps) > 4:
        z = _robust_z(steps)
        hits = []
        for k in np.nonzero((z > 8) & (steps > 6))[0]:
            if plate and "plate_luma" in per[k + 1]:
                ps_ = abs(per[k + 1]["plate_luma"] - per[k]["plate_luma"])
                if ps_ > steps[k] * 0.7:
                    continue  # the plate jumps too: a real cut or exposure change in the footage
            hits.append(int(k))
        events = []  # neighbouring jumps (within 3 frames) are one event
        for k in hits:
            if events and k - events[-1][-1] <= 3:
                events[-1].append(k)
            else:
                events.append([k])
        for ev_ in events:
            worst = max(ev_, key=lambda k: steps[k])
            flag(f"temporal_steps_f{ev_[0] + 1}_{ev_[-1] + 2}", "temporal", "major" if steps[worst] > 15 else "minor",
                 list(range(ev_[0] + 1, ev_[-1] + 3)),
                 {"largest_luma_step": round(float(steps[worst]), 1), "at_frame": worst + 2, "steps": len(ev_),
                  "robust_z": round(float(z[worst]), 1)},
                 "sudden brightness changes between consecutive frames that the plate does not have")
    dups = [p["frame"] for p in per if p["dup_prev"]]
    if plate:
        lift = np.array([p.get("lift", 0.0) for p in per])
        eff = [p for p in per if p.get("area_pct", 0) >= 0.05]
        if eff:
            lz = _robust_z(lift)
            peaks = [int(i) for i in np.nonzero((lz > 6) & (lift > 12))[0]]
            if peaks:
                worst = max(peaks, key=lambda i: lift[i])
                flag("lighting_global_lift_spike", "lighting", "major" if lift[worst] > 30 else "minor",
                     [per[i]["frame"] for i in peaks],
                     {"peak_lift_luma": round(float(lift[worst]), 1), "at_frame": per[worst]["frame"],
                      "median_lift": round(float(np.median(lift)), 1)},
                     "the whole frame brightens far above the shot's usual change from the plate (flash or exposure jump)")
            grain = [p["grain_ratio"] for p in eff if "grain_ratio" in p]
            if grain and np.median(grain) < 0.6:
                flag("integration_grain_missing", "integration", "minor", [], {"median_grain_ratio": round(float(np.median(grain)), 2)},
                     "the effect's fine noise is well below the plate's around it (CG looks cleaner than the footage)")
            sharp = [p["sharp_ratio"] for p in eff if "sharp_ratio" in p]
            if sharp and (np.median(sharp) > 2.0 or np.median(sharp) < 0.4):
                flag("integration_sharpness_mismatch", "integration", "minor", [], {"median_sharp_ratio": round(float(np.median(sharp)), 2)},
                     "the effect is much sharper or softer than the plate around it")
            # animation: centroid path smoothness of the effect
            fr = [p["frame"] for p in eff if "cx" in p]
            if len(fr) > 8:
                cx = np.array([p["cx"] for p in eff if "cx" in p]); cy = np.array([p["cy"] for p in eff if "cy" in p])
                contiguous = np.diff(fr) == 1
                acc = np.hypot(np.diff(cx, 2), np.diff(cy, 2))
                ok = contiguous[1:] & contiguous[:-1]
                if ok.any():
                    az = _robust_z(acc[ok])
                    idx = np.nonzero(ok)[0]
                    jumps = [int(idx[j]) for j in np.nonzero((az > 10) & (acc[ok] > 6))[0]]
                    if jumps:
                        flag("animation_path_jerk", "animation", "minor", [fr[j + 1] for j in jumps],
                             {"accel_px_at_640w": [round(float(acc[j]), 1) for j in jumps][:10]},
                             "the effect's position changes direction or speed abruptly between frames")
                area = np.array([p["area_pct"] for p in eff])
                da = np.abs(np.diff(area))
                if len(da) > 4:
                    dz = _robust_z(da)
                    pops = [int(k) for k in np.nonzero((dz > 10) & (da > 0.5))[0]]
                    if pops:
                        flag("compositing_area_pop", "compositing", "minor", [eff[k + 1]["frame"] for k in pops][:20],
                             {"area_change_pct": [round(float(da[k]), 2) for k in pops][:10]},
                             "the area the effect covers jumps between frames (popping, mask or element appearing at once)")
    if dups:
        flag("temporal_duplicate_frames", "temporal", "info", dups[:50], {"count": len(dups)},
             "consecutive identical frames (check whether the plate has them too)")
    clip = [p["frame"] for p in per if p["clip_hi_pct"] > 2.0]
    if clip:
        flag("technical_clipping", "technical", "minor", clip[:50], {"frames": len(clip), "max_pct": round(max(p["clip_hi_pct"] for p in per), 2)},
             "more than 2% of the frame at full brightness")

    # evidence images
    sheet_frames = sorted({int(round(x)) for x in np.linspace(1, n, 16)})
    _contact_sheet(ffmpeg, output, sheet_frames, os.path.join(out_dir, "contact_sheet.jpg"))
    _timeline(per, os.path.join(out_dir, "timeline.png"))
    for fl in flags:
        if fl["frames"]:
            f0 = fl["measurement"].get("at_frame") or fl["frames"][len(fl["frames"]) // 2]
            fl["evidence_files"] = _evidence(ffmpeg, output, plate, f0, masks.get(f0), out_dir, fl["id"])
    rep = {"tool": "vfx.py qc", "frames": n, "technical": tech, "flags": flags,
           "summary": {s: sum(1 for f in flags if f["severity"] == s) for s in SEV},
           "per_frame": [{k: (round(v, 3) if isinstance(v, float) else v) for k, v in p.items()} for p in per]}
    if baseline:
        rep["regression"] = regression(json.load(open(baseline)), rep)
        with open(os.path.join(out_dir, "regression.json"), "w") as f:
            json.dump(rep["regression"], f, indent=1, default=_plain)
    with open(os.path.join(out_dir, "inspect.json"), "w") as f:
        json.dump(rep, f, indent=1, default=_plain)
    return rep


def _plain(o):
    import numpy as np
    if isinstance(o, np.integer):
        return int(o)
    if isinstance(o, np.floating):
        return float(o)
    if isinstance(o, np.ndarray):
        return o.tolist()
    raise TypeError(type(o).__name__)


def _label(img, text):
    import cv2
    cv2.putText(img, text, (8, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 0, 0), 4, cv2.LINE_AA)
    cv2.putText(img, text, (8, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 1, cv2.LINE_AA)
    return img


def _contact_sheet(ffmpeg, path, frames, out):
    import cv2
    import numpy as np
    want = set(frames)
    tiles = []
    for i, fr in enumerate(_frames(ffmpeg, path, 480, 270)):
        if i + 1 in want:
            tiles.append(_label(np.ascontiguousarray(fr[..., ::-1]), f"f{i + 1}"))
    while len(tiles) % 4:
        tiles.append(np.zeros_like(tiles[0]))
    rows = [np.hstack(tiles[k:k + 4]) for k in range(0, len(tiles), 4)]
    cv2.imwrite(out, np.vstack(rows), [cv2.IMWRITE_JPEG_QUALITY, 88])


def _timeline(per, out):
    import cv2
    import numpy as np
    W, H, pad = 1200, 360, 30
    img = np.full((H, W, 3), 24, np.uint8)
    n = len(per)

    def plot(vals, colour, lo, hi):
        pts = [(int(pad + i * (W - 2 * pad) / max(n - 1, 1)), int(H - pad - (v - lo) / max(hi - lo, 1e-6) * (H - 2 * pad)))
               for i, v in enumerate(vals)]
        cv2.polylines(img, [np.array(pts, np.int32)], False, colour, 1, cv2.LINE_AA)
    plot([p["luma"] for p in per], (255, 255, 255), 0, 255)
    if "plate_luma" in per[0]:
        plot([p.get("plate_luma", 0) for p in per], (150, 150, 150), 0, 255)
        plot([p.get("lift", 0) + 128 for p in per], (80, 200, 255), 0, 255)
        plot([min(p.get("area_pct", 0) * 5, 255) for p in per], (120, 255, 120), 0, 255)
    for k in range(0, n, 24):
        x = int(pad + k * (W - 2 * pad) / max(n - 1, 1))
        cv2.line(img, (x, H - pad), (x, H - pad + 5), (200, 200, 200), 1)
        cv2.putText(img, str(k + 1), (x - 8, H - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (200, 200, 200), 1)
    cv2.putText(img, "white: output luma  grey: plate luma  orange: lift (128 = none)  green: effect area x5 (%)",
                (pad, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (220, 220, 220), 1, cv2.LINE_AA)
    cv2.imwrite(out, img)


def _evidence(ffmpeg, output, plate, frame, mask, out_dir, fid):
    import cv2
    import numpy as np
    d = os.path.join(out_dir, "evidence")
    files = []
    full = _full_frame(ffmpeg, output, frame - 1, os.path.join(d, f"{fid}_f{frame}.png"))
    if full:
        files.append(os.path.relpath(full, out_dir))
    if plate and full:
        pf = _full_frame(ffmpeg, plate, frame - 1, os.path.join(d, f"{fid}_f{frame}_plate.png"))
        if pf:
            a, b = cv2.imread(full), cv2.imread(pf)
            diff = np.clip(np.abs(a.astype(np.int16) - b.astype(np.int16)) * 4, 0, 255).astype(np.uint8)
            dp = os.path.join(d, f"{fid}_f{frame}_diff_x4.jpg")
            cv2.imwrite(dp, diff, [cv2.IMWRITE_JPEG_QUALITY, 85])
            files.append(os.path.relpath(dp, out_dir))
            os.remove(pf)
            if mask is not None and mask.any():
                ys, xs = np.nonzero(mask)
                sx, sy = a.shape[1] / mask.shape[1], a.shape[0] / mask.shape[0]
                x0, x1 = int(max(xs.min() * sx - 60, 0)), int(min(xs.max() * sx + 60, a.shape[1]))
                y0, y1 = int(max(ys.min() * sy - 60, 0)), int(min(ys.max() * sy + 60, a.shape[0]))
                cp = os.path.join(d, f"{fid}_f{frame}_crop.png")
                cv2.imwrite(cp, a[y0:y1, x0:x1])
                files.append(os.path.relpath(cp, out_dir))
    return files


def regression(old, new):
    """Before-and-after: flags gone, kept or new, and the measurements that matter for each kept flag."""
    o = {f["id"]: f for f in old.get("flags", [])}
    n = {f["id"]: f for f in new.get("flags", [])}
    rank = {s: i for i, s in enumerate(SEV)}
    out = {"resolved": sorted(set(o) - set(n)), "new": sorted(set(n) - set(o)), "kept": []}
    for k in sorted(set(o) & set(n)):
        out["kept"].append({"id": k, "severity": [o[k]["severity"], n[k]["severity"]],
                            "change": "better" if rank[n[k]["severity"]] < rank[o[k]["severity"]] else
                            "worse" if rank[n[k]["severity"]] > rank[o[k]["severity"]] else "same",
                            "measurement": [o[k]["measurement"], n[k]["measurement"]]})
    out["verdict"] = "regressed" if out["new"] or any(k["change"] == "worse" for k in out["kept"]) else \
        "improved" if out["resolved"] or any(k["change"] == "better" for k in out["kept"]) else "unchanged"
    return out
