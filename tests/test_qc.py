"""vfx.py qc: measured inspection flags real, planted problems and nothing on a clean copy."""
import json
import os
import shutil
import subprocess
import sys

import numpy as np
import pytest

from conftest import SCRIPTS

FF = shutil.which("ffmpeg")
pytestmark = pytest.mark.skipif(not FF or not shutil.which("ffprobe"), reason="needs ffmpeg and ffprobe")
sys.path.insert(0, SCRIPTS)


def _write(path, frames, tags):
    h, w = frames[0].shape[:2]
    cmd = [FF, "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", "24", "-i", "-",
           "-c:v", "libx264", "-crf", "8", "-pix_fmt", "yuv420p"] + tags + [path]
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    for f in frames:
        p.stdin.write(f.tobytes())
    p.stdin.close()
    assert p.wait() == 0


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    d = tmp_path_factory.mktemp("qc")
    rng = np.random.default_rng(1)
    base = (rng.normal(100, 18, (360, 640, 3))).clip(0, 255)
    plate, out = [], []
    for i in range(48):
        fr = np.roll(base, i * 2, axis=1).astype(np.uint8)
        plate.append(fr)
        o = fr.copy()
        x = 100 + i * 8 + (120 if i == 30 else 0)          # one-frame teleport at 30 (frame 31)
        yy, xx = np.ogrid[:360, :640]
        o[(yy - 180) ** 2 + (xx - x) ** 2 < 40 ** 2] = (230, 220, 200)   # perfectly clean CG disc
        if i == 20:
            o = np.clip(o.astype(np.int16) + 90, 0, 255).astype(np.uint8)  # flash on frame 21
        out.append(o)
    tags = ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]
    _write(str(d / "plate.mp4"), plate, tags)
    _write(str(d / "out.mp4"), out, [])
    _write(str(d / "same.mp4"), plate, tags)
    return d


def test_flags_planted_problems(clips):
    from vfxlib import qc
    rep = qc.inspect(str(clips / "out.mp4"), str(clips / "plate.mp4"), str(clips / "r1"))
    ids = {f["id"]: f for f in rep["flags"]}
    assert "lighting_global_lift_spike" in ids and 21 in ids["lighting_global_lift_spike"]["frames"]
    assert "tech_color_transfer_missing" in ids and "tech_color_primaries_missing" in ids
    assert "integration_grain_missing" in ids
    assert "animation_path_jerk" in ids and any(f in (31, 32) for f in ids["animation_path_jerk"]["frames"])
    assert all(f["kind"] == "measured" for f in rep["flags"])
    for name in ("contact_sheet.jpg", "timeline.png", "inspect.json"):
        assert os.path.exists(clips / "r1" / name)
    ev = ids["lighting_global_lift_spike"]["evidence_files"]
    assert any(e.endswith("_crop.png") for e in ev) and any("diff" in e for e in ev)


def test_clean_copy_has_no_flags_and_regression_reports_resolution(clips):
    from vfxlib import qc
    old = json.load(open(clips / "r1" / "inspect.json"))
    rep = qc.inspect(str(clips / "same.mp4"), str(clips / "plate.mp4"), str(clips / "r2"), baseline=str(clips / "r1" / "inspect.json"))
    assert [f for f in rep["flags"] if f["severity"] != "info"] == []
    assert rep["regression"]["verdict"] == "improved" and "lighting_global_lift_spike" in rep["regression"]["resolved"]
    assert old["frames"] == rep["frames"] == 48
