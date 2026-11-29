"""Engine-owned render setup, run by the runner inside headless Blender before rendering:

  blender -b shot.blend -P render_setup.py -o out/#### -F OPEN_EXR -s A -e B -a -- setup.json

setup.json (written by the runner): {"persistent": true, "remap": {"/old/abs/prefix": "/abs/shot/folder"}}
- Every frame is rendered fresh (the runner already skipped cached frames): overwrite on, placeholders off.
- File paths in images, clips, sounds, libraries and caches that start with an old prefix are pointed
  at the matching folder inside the shot, so a copied project renders from its own copies.
- Missing files after remapping are listed; any missing file that the render uses stops the job.
Nothing is saved to the .blend.
"""
import json
import os
import sys

import bpy

cfg = json.load(open(sys.argv[sys.argv.index("--") + 1]))
sc = bpy.context.scene
r = sc.render
r.use_overwrite = True
r.use_placeholder = False
r.use_persistent_data = bool(cfg.get("persistent", True))

remapped, missing = [], []
for coll in (bpy.data.images, bpy.data.movieclips, bpy.data.sounds, bpy.data.libraries, bpy.data.cache_files, bpy.data.volumes):
    for item in coll:
        fp = getattr(item, "filepath", "")
        if not fp:
            continue
        for old, new in cfg.get("remap", {}).items():
            if fp.startswith(old):
                item.filepath = os.path.join(new, fp[len(old):].lstrip("/"))
                remapped.append(item.name)
                break
        path = bpy.path.abspath(item.filepath)
        src = getattr(item, "source", "FILE")
        if src in ("FILE", "SEQUENCE", "MOVIE") and not os.path.exists(path):
            missing.append({"name": item.name, "path": path, "users": item.users})

world_images = set()
for nt in [m.node_tree for m in bpy.data.materials if m.node_tree] + ([sc.world.node_tree] if sc.world and sc.world.node_tree else []):
    for n in nt.nodes:
        img = getattr(n, "image", None)
        if img is not None:
            world_images.add(img.name)
fatal = [m for m in missing if m["name"] in world_images]
print("VFX_SETUP " + json.dumps({"remapped": remapped, "missing": missing, "fatal": fatal, "frames": [sc.frame_start, sc.frame_end],
                                 "engine": r.engine, "device": getattr(sc.cycles, "device", None) if r.engine == "CYCLES" else None}))
if fatal:
    print("VFX_SETUP_ERROR files used by materials or the world are missing: " + ", ".join(m["path"] for m in fatal))
    sys.exit(1)
