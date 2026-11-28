"""Engine-owned scene fingerprint for reproducibility checks. Run in headless Blender:

  blender -b scene.blend -P scene_fingerprint.py -- out.json [frame,frame,...]

Writes a JSON description that does not depend on file paths or object order: render and colour
settings, world and material node graphs (node types, input values, links), objects with their
world transforms sampled at several frames, modifiers, particles, image file names, animation keys.
Two scenes built the same way give the same fingerprint; `vfx.py compare` lists what differs.
"""
import hashlib
import json
import os
import sys

import bpy

args = sys.argv[sys.argv.index("--") + 1:]
out = args[0]
sc = bpy.context.scene
frames = [int(x) for x in args[1].split(",")] if len(args) > 1 else sorted({sc.frame_start, (sc.frame_start + sc.frame_end) // 2, sc.frame_end})


def val(v, nd=5):
    try:
        if hasattr(v, "__len__") and not isinstance(v, str):
            return [val(x, nd) for x in v]
    except TypeError:
        pass
    if isinstance(v, float):
        return round(v, nd)
    if isinstance(v, (int, bool, str)) or v is None:
        return v
    return getattr(v, "name", str(type(v).__name__))


def props(obj, names):
    return {n: val(getattr(obj, n)) for n in names if hasattr(obj, n)}


def tree(nt):
    if nt is None:
        return None
    nodes = {}
    for n in nt.nodes:
        ins = {}
        for s in n.inputs:
            if hasattr(s, "default_value") and not s.is_linked:
                ins[s.identifier] = val(s.default_value)
        extra = {k: val(getattr(n, k)) for k in ("blend_type", "operation", "interpolation", "data_type", "distribution",
                                                  "subsurface_method", "color_ramp") if hasattr(n, k) and k != "color_ramp"}
        if getattr(n, "color_ramp", None):
            extra["ramp"] = [[round(e.position, 4), val(e.color)] for e in n.color_ramp.elements]
        if getattr(n, "image", None):
            extra["image"] = os.path.basename(n.image.filepath) or n.image.name
        nodes[n.name] = {"type": n.bl_idname, "in": ins, **extra}
    links = sorted(f"{l.from_node.name}.{l.from_socket.identifier}>{l.to_node.name}.{l.to_socket.identifier}" for l in nt.links)
    return {"nodes": nodes, "links": links}


fp = {"render": props(sc.render, ["engine", "resolution_x", "resolution_y", "resolution_percentage", "fps", "fps_base",
                                   "use_border", "border_min_x", "border_max_x", "border_min_y", "border_max_y", "film_transparent",
                                   "use_motion_blur", "motion_blur_shutter", "use_persistent_data"]),
      "frames": [sc.frame_start, sc.frame_end],
      "cycles": props(sc.cycles, ["samples", "use_adaptive_sampling", "adaptive_threshold", "use_denoising", "denoiser",
                                   "max_bounces", "diffuse_bounces", "glossy_bounces", "transmission_bounces", "caustics_reflective",
                                   "caustics_refractive", "seed", "use_animated_seed", "device"]) if sc.render.engine == "CYCLES" else {},
      "colour": {"view": sc.view_settings.view_transform, "look": sc.view_settings.look, "exposure": val(sc.view_settings.exposure),
                 "gamma": val(sc.view_settings.gamma), "display": sc.display_settings.display_device,
                 "sequencer": sc.sequencer_colorspace_settings.name},
      "world": tree(sc.world.node_tree) if sc.world else None,
      "materials": {m.name: tree(m.node_tree) for m in bpy.data.materials if m.users},
      "images": sorted({os.path.basename(i.filepath) for i in bpy.data.images if i.filepath}),
      "particles": {p.name: props(p, ["count", "frame_start", "frame_end", "lifetime", "lifetime_random", "render_type", "type",
                                      "emit_from", "physics_type", "normal_factor", "particle_size", "size_random"]) for p in bpy.data.particles},
      "actions": {}, "objects": {}}
def _fcurves(a):
    """F-curves of an action: legacy actions expose them directly, Blender 4.4+ layered actions
    keep them in layers > strips > channel bags."""
    try:
        if len(a.fcurves):
            return list(a.fcurves)
    except AttributeError:
        pass
    out = []
    for layer in getattr(a, "layers", []):
        for strip in layer.strips:
            for bag in getattr(strip, "channelbags", []):
                out += list(bag.fcurves)
    return out


for a in bpy.data.actions:
    keys = []
    for fc in _fcurves(a):
        keys.append([fc.data_path, fc.array_index, [[round(k.co[0], 3), round(k.co[1], 5)] for k in fc.keyframe_points]])
    fp["actions"][a.name] = hashlib.sha256(json.dumps(sorted(keys)).encode()).hexdigest()[:16] if keys else "layered or empty"
for f in frames:
    sc.frame_set(f)
    for o in bpy.data.objects:
        rec = fp["objects"].setdefault(o.name, {"type": o.type, "parent": o.parent.name if o.parent else None,
                                               "hide_render": o.hide_render, "data": o.data.name if o.data else None,
                                               "materials": [s.material.name if s.material else None for s in o.material_slots],
                                               "modifiers": [[m.type, m.name] for m in o.modifiers], "matrix": {}})
        rec["matrix"][str(f)] = [[round(x, 4) for x in row] for row in o.matrix_world]
        if o.type == "LIGHT":
            rec["light"] = props(o.data, ["type", "energy", "color", "shadow_soft_size", "spot_size"])
        if o.type == "CAMERA":
            rec["camera"] = props(o.data, ["lens", "sensor_width", "sensor_fit", "shift_x", "shift_y", "clip_start", "clip_end"])
body = json.dumps(fp, sort_keys=True)
fp["hash"] = hashlib.sha256(body.encode()).hexdigest()
fp["sampled_frames"] = frames
os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
with open(out + ".tmp", "w") as fh:
    json.dump(fp, fh, sort_keys=True, indent=0)
os.replace(out + ".tmp", out)
print("VFX_FINGERPRINT " + fp["hash"])
