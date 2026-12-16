"""Build a Blender scene from a scene spec (scripts/blender/scenes/<scene>/spec.json) - headless, no GUI needed.

    python build_scene.py --spec spec.json --out <folder> [--render-frames 77,200,325,349,373]
    (any Python with the `bpy` module: `pip install bpy`, or `blender -b -P build_scene.py -- --spec ...`)

Writes into <folder>:
  <scene>.blend                    the scene: ground, backdrop ridge(s), room boxes, subject proxies (keyframed),
                                   source camera (keyframed)
  <scene>-static.glb               ground + backdrop + boxes only, Y-up (the environment's static model)
  renders/proxy_<frame>.png        what the source camera sees of the proxies (transparent background), for overlay.py

Coordinates: the spec is in the environment frame (+Y up, camera looks along -Z, metres). Blender is Z-up, so every
point maps (x, y, z) -> (x, -z, y), i.e. a +90 degree rotation about X; a camera's world rotation maps the same way
(q_blender = q_x90 * q_env) because both conventions put the camera's view along its local -Z with local +Y up.
The glTF exporter maps Z-up back to Y-up, so the GLB lands in the environment frame again.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

import bpy
from mathutils import Quaternion, Vector

Q_X90 = Quaternion((math.cos(math.pi / 4), math.sin(math.pi / 4), 0.0, 0.0))   # (w, x, y, z)
SENSOR_MM = 36.0
# generic mannequin, metres, offsets from the subject's box centre (box height = subject height)
MANNEQUIN = [  # name, size (x, y, z env), centre offset (env, from the feet), colour
    ("leg_l", (0.13, 0.85, 0.13), (-0.09, 0.425, 0.0), (0.55, 0.50, 0.42, 1)),
    ("leg_r", (0.13, 0.85, 0.13), (0.09, 0.425, 0.0), (0.55, 0.50, 0.42, 1)),
    ("torso", (0.36, 0.55, 0.22), (0.0, 1.125, 0.0), (0.85, 0.80, 0.65, 1)),
    ("belt", (0.38, 0.06, 0.24), (0.0, 1.02, 0.0), (0.35, 0.20, 0.10, 1)),
    ("arm_l", (0.08, 0.60, 0.08), (-0.23, 1.08, 0.0), (0.80, 0.70, 0.55, 1)),
    ("arm_r", (0.08, 0.60, 0.08), (0.23, 1.08, 0.0), (0.80, 0.70, 0.55, 1)),
    ("neck", (0.10, 0.08, 0.10), (0.0, 1.44, 0.0), (0.80, 0.70, 0.55, 1)),
]
HEAD = ("head", 0.11, (0.0, 1.57, 0.0), (0.80, 0.70, 0.55, 1))
MANNEQUIN_HEIGHT = 1.70           # the parts above are for this height; other subjects are scaled to their box


def env_to_blender(p) -> Vector:
    return Vector((p[0], -p[2], p[1]))


def env_quat_to_blender(q_xyzw) -> Quaternion:
    x, y, z, w = q_xyzw
    return Q_X90 @ Quaternion((w, x, y, z))


def parse_args() -> argparse.Namespace:
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else sys.argv[1:]
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--spec", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--render-frames", default="", help="comma-separated source frame numbers to render for overlays")
    return ap.parse_args(argv)


def material(name: str, rgba) -> bpy.types.Material:
    mat = bpy.data.materials.new(name)
    mat.diffuse_color = rgba
    mat.use_nodes = True
    mat.node_tree.nodes["Principled BSDF"].inputs["Base Color"].default_value = rgba
    return mat


def mesh_object(name: str, verts, faces, collection, rgba) -> bpy.types.Object:
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata([tuple(v) for v in verts], [], faces)
    mesh.update()
    obj = bpy.data.objects.new(name, mesh)
    obj.data.materials.append(material(name, rgba))
    obj.color = rgba
    collection.objects.link(obj)
    return obj


def box_verts(size, centre):
    sx, sy, sz = (s / 2 for s in size)
    cx, cy, cz = centre
    corners = [(cx + dx * sx, cy + dy * sy, cz + dz * sz) for dx in (-1, 1) for dy in (-1, 1) for dz in (-1, 1)]
    faces = [(0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)]
    return [env_to_blender(c) for c in corners], faces


def build_static(spec, collection) -> list[bpy.types.Object]:
    half = spec["ground"]["size"] / 2
    y = spec["ground"]["y"]
    ground = mesh_object("ground", [env_to_blender(p) for p in
                                    [(-half, y, -half), (half, y, -half), (half, y, half), (-half, y, half)]],
                         [(0, 1, 2, 3)], collection, (0.76, 0.60, 0.40, 1))
    objects = [ground]
    for ridge in spec.get("backdrop", []):
        top = ridge["points"]
        verts = [env_to_blender(p) for p in top] + [env_to_blender((p[0], y, p[2])) for p in top]
        n = len(top)
        faces = [(i, i + 1, n + i + 1, n + i) for i in range(n - 1)]
        objects.append(mesh_object(ridge["id"], verts, faces, collection, (0.35, 0.28, 0.24, 1)))
    for box in spec.get("boxes", []):            # walls, ceiling, furniture: axis-aligned boxes in the environment frame
        verts, faces = box_verts(box["size"], box["center"])
        obj = mesh_object(box["id"], verts, faces, collection, tuple(box.get("color", (0.8, 0.8, 0.8, 1))))
        obj["role"] = box.get("role", "")
        obj["label"] = box.get("label", "")
        obj["approximate"] = bool(box.get("approximate", False))
        objects.append(obj)
    return objects


def build_subject(subject, collection, frame_of) -> bpy.types.Object:
    root = bpy.data.objects.new(subject["id"], None)
    root.empty_display_type = "PLAIN_AXES"
    collection.objects.link(root)
    height = subject["size"][1]
    k = height / MANNEQUIN_HEIGHT
    bounds_verts, faces = box_verts(subject["size"], (0, 0, 0))
    bounds = mesh_object(f"{subject['id']}_bounds", bounds_verts, faces, collection, (1.0, 0.6, 0.1, 1))
    bounds.display_type = "WIRE"
    bounds.hide_render = True
    bounds.parent = root
    for name, size, offset, rgba in MANNEQUIN:
        verts, faces = box_verts([v * k for v in size], (offset[0] * k, offset[1] * k - height / 2, offset[2] * k))
        mesh_object(f"{subject['id']}_{name}", verts, faces, collection, rgba).parent = root
    name, radius, offset, rgba = HEAD
    bpy.ops.mesh.primitive_uv_sphere_add(radius=radius * k,
                                         location=env_to_blender((offset[0] * k, offset[1] * k - height / 2, offset[2] * k)))
    head = bpy.context.active_object
    head.name = f"{subject['id']}_{name}"
    head.color = rgba
    head.data.materials.append(material(head.name, rgba))
    for c in head.users_collection:
        c.objects.unlink(head)
    collection.objects.link(head)
    head.parent = root
    root["label"] = subject.get("label", "")
    root["kind"] = subject.get("kind", "")
    for sample in subject["samples"]:
        root.location = env_to_blender(sample["position"])
        root.rotation_euler = (0.0, 0.0, math.radians(sample.get("yawDegrees", 0.0)))
        frame = frame_of(sample["t"])
        root.keyframe_insert("location", frame=frame)
        root.keyframe_insert("rotation_euler", frame=frame)
    return root


def build_camera(camera_spec, collection, frame_of, scene) -> bpy.types.Object:
    data = bpy.data.cameras.new(camera_spec["id"])
    data.sensor_fit = "HORIZONTAL"
    data.sensor_width = SENSOR_MM
    data.clip_start, data.clip_end = 0.1, 10000.0
    cam = bpy.data.objects.new(camera_spec["id"], data)
    cam.rotation_mode = "QUATERNION"
    collection.objects.link(cam)
    first = camera_spec["samples"][0]["intrinsics"]
    width, height = first["imageSize"]
    scene.render.resolution_x, scene.render.resolution_y = width, height
    for sample in camera_spec["samples"]:
        intr = sample["intrinsics"]
        frame = frame_of(sample["t"])
        cam.location = env_to_blender(sample["position"])
        cam.rotation_quaternion = env_quat_to_blender(sample["rotation"])
        data.lens = intr["fx"] / width * SENSOR_MM
        data.shift_x = -(intr["cx"] - width / 2) / width
        data.shift_y = (intr["cy"] - height / 2) / width
        cam.keyframe_insert("location", frame=frame)
        cam.keyframe_insert("rotation_quaternion", frame=frame)
        data.keyframe_insert("lens", frame=frame)
    scene.camera = cam
    return cam


def main() -> int:
    args = parse_args()
    spec = json.loads(args.spec.read_text())
    args.out.mkdir(parents=True, exist_ok=True)
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    fps = spec["source"]["fps"]
    first_frame, last_frame = spec["source"]["frames"]
    scene.render.fps = int(round(fps))
    scene.frame_start, scene.frame_end = first_frame, last_frame

    def frame_of(t: float) -> int:          # Blender frame number = source frame number
        return int(round(first_frame + t * fps))

    static = bpy.data.collections.new("environment_static")
    dynamic = bpy.data.collections.new("subjects")
    cameras = bpy.data.collections.new("cameras")
    for c in (static, dynamic, cameras):
        scene.collection.children.link(c)
    static_objects = build_static(spec, static)
    for subject in spec["subjects"]:
        build_subject(subject, dynamic, frame_of)
    build_camera(spec["camera"], cameras, frame_of, scene)
    scene["specKind"] = spec["kind"]
    scene["assumptions"] = json.dumps(spec.get("assumptions", {}))

    blend = args.out / f"{spec['sceneId']}.blend"
    bpy.ops.wm.save_as_mainfile(filepath=str(blend))

    bpy.ops.object.select_all(action="DESELECT")
    for obj in static_objects:
        obj.select_set(True)
    glb = args.out / f"{spec['sceneId']}-static.glb"
    bpy.ops.export_scene.gltf(filepath=str(glb), use_selection=True, export_yup=True, export_apply=True)

    if args.render_frames:
        scene.render.engine = "BLENDER_WORKBENCH"
        scene.display.shading.light = "FLAT"
        scene.display.shading.color_type = "OBJECT"
        scene.render.film_transparent = True
        scene.render.image_settings.file_format = "PNG"
        scene.render.image_settings.color_mode = "RGBA"
        (args.out / "renders").mkdir(exist_ok=True)
        for frame in (int(f) for f in args.render_frames.split(",")):
            scene.frame_set(frame)
            scene.render.filepath = str(args.out / "renders" / f"proxy_{frame}.png")
            bpy.ops.render.render(write_still=True)
    print(f"wrote {blend} and {glb}")
    return 0


if __name__ == "__main__":
    main()
