"""python -m unittest discover -s scripts/blender -p "test_*.py"   (from the repo root)

1. spec_to_environment: the scene folder our optimizer reads (pure Python).
2. build_scene (needs the `bpy` module, skipped otherwise): the Blender camera sees a point at the same pixel as the
   pinhole formula used everywhere else (overlay.project), i.e. axes, rotation, lens and principal point all map right.
"""
import importlib.util
import json
import math
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))
import overlay  # noqa: E402
import spec_to_environment as ste  # noqa: E402

FIXTURE = REPO / "tests" / "fixtures" / "blender-mini.spec.json"
HAS_BPY = importlib.util.find_spec("bpy") is not None


def yaw_pitch(yaw_deg, pitch_deg):
    """Environment quaternion (xyzw): yaw about +Y, then pitch about the camera's +X (positive = look up)."""
    y, p = math.radians(yaw_deg) / 2, math.radians(pitch_deg) / 2
    qy = (0.0, math.sin(y), 0.0, math.cos(y))
    qx = (math.sin(p), 0.0, 0.0, math.cos(p))
    ax, ay, az, aw = qy
    bx, by, bz, bw = qx
    return [aw * bx + ax * bw + ay * bz - az * by, aw * by - ax * bz + ay * bw + az * bx,
            aw * bz + ax * by - ay * bx + az * bw, aw * bw - ax * bx - ay * by - az * bz]


class EnvironmentExportTest(unittest.TestCase):
    def test_scene_folder(self):
        spec = json.loads(FIXTURE.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            glb = Path(tmp) / "x.glb"
            glb.write_bytes(b"glTF")
            base = ste.write_scene(spec, glb, Path(tmp), video="/data/mini.mp4")
            env = json.loads((base / "environment" / "blender-mini.json").read_text())
            self.assertEqual(env["clock"]["durationSeconds"], 4.0)
            self.assertEqual(env["coordinates"]["metricScale"]["metersPerUnit"], 1)
            subject = next(e for e in env["entities"] if e["id"] == "subject_1")
            self.assertEqual(len(subject["transform"]["position"]["keyframes"]), 11)
            self.assertEqual(subject["transform"]["scale"], [0.5, 1.7, 0.3])
            self.assertTrue((base / "environment" / "models" / "blender-mini-static.glb").is_file())
            tracking = json.loads((base / "source" / "scene.tracking.json").read_text())
            self.assertEqual(len(tracking["cameraTrajectory"]["samples"]), 11)
            registry = json.loads((base / "scene.json").read_text())
            self.assertEqual((registry["metersPerTrackerUnitApplied"], registry["sources"]["video"]), (1, "/data/mini.mp4"))

    def test_static_subject_has_fixed_position(self):
        """A subject that stands still (the camera does the moving) is exported as one position, not keyframes."""
        spec = json.loads(FIXTURE.read_text())
        for sample in spec["subjects"][0]["samples"]:
            sample["position"] = [0.0, 0.85, -12.0]
        env = ste.build_environment(spec, "models/x.glb")
        subject = next(e for e in env["entities"] if e["id"] == "subject_1")
        self.assertEqual(subject["transform"]["position"], [0.0, 0.85, -12.0])

    def test_boxes_become_entities(self):
        """Room boxes (walls, furniture) are exported as solid entities with their role, centre and size."""
        spec = json.loads(FIXTURE.read_text())
        spec["boxes"] = [{"id": "wall_test", "label": "Test wall", "role": "wall", "center": [1.0, 1.4, -3.0],
                          "size": [4.0, 2.8, 0.15], "color": [1.0, 0.5, 0.0, 1], "approximate": True}]
        env = ste.build_environment(spec, "models/x.glb")
        wall = next(e for e in env["entities"] if e["id"] == "wall_test")
        self.assertEqual(wall["layout"]["role"], "wall")
        self.assertEqual(wall["transform"]["position"], [1.0, 1.4, -3.0])
        self.assertEqual(wall["transform"]["scale"], [4.0, 2.8, 0.15])
        self.assertEqual(wall["visual"]["color"], "#ff8000")
        self.assertIn("approximate", wall["layout"]["purpose"])

    def test_projection_formula(self):
        sample = {"position": [0, 1.5, 0], "rotation": [0, 0, 0, 1],
                  "intrinsics": {"fx": 1000.0, "fy": 1000.0, "cx": 640, "cy": 360}}
        self.assertEqual(overlay.project(sample, [0, 1.5, -10]), (640, 360))
        u, v = overlay.project(sample, [1, 2.5, -10])          # right and up of centre
        self.assertAlmostEqual(u, 740)
        self.assertAlmostEqual(v, 260)
        self.assertIsNone(overlay.project(sample, [0, 1.5, 5]))  # behind the camera


@unittest.skipUnless(HAS_BPY, "needs the bpy module (pip install bpy)")
class BlenderCameraTest(unittest.TestCase):
    def test_blender_camera_matches_pinhole(self):
        spec = json.loads(FIXTURE.read_text())
        rotation = yaw_pitch(4.0, -2.5)
        for sample in spec["camera"]["samples"]:
            sample["rotation"] = rotation
            sample["position"] = [0.3, 1.4, 0.2]
            sample["intrinsics"]["cx"] = 650.0                  # off-centre principal point
        spec["boxes"] = [{"id": "wall_test", "label": "Test wall", "role": "wall", "center": [1.0, 1.4, -3.0],
                          "size": [4.0, 2.8, 0.15], "color": [0.9, 0.9, 0.9, 1]}]
        points = [[0.0, 1.0, -10.0], [1.2, 0.2, -8.0], [-2.0, 2.5, -15.0]]
        with tempfile.TemporaryDirectory() as tmp:
            spec_path = Path(tmp) / "spec.json"
            spec_path.write_text(json.dumps(spec))
            out = Path(tmp) / "out"
            subprocess.run([sys.executable, str(HERE / "build_scene.py"), "--spec", str(spec_path), "--out", str(out)],
                           check=True, capture_output=True)
            probe = f"""
import bpy, json
from bpy_extras.object_utils import world_to_camera_view
from mathutils import Vector
bpy.ops.wm.open_mainfile(filepath={str(out / 'blender-mini.blend')!r})
scene = bpy.context.scene
scene.frame_set(25)
res = []
for p in {points!r}:
    ndc = world_to_camera_view(scene, scene.camera, Vector((p[0], -p[2], p[1])))
    res.append([ndc.x * scene.render.resolution_x, (1 - ndc.y) * scene.render.resolution_y])
wall = bpy.data.objects["wall_test"]
centre = sum((v.co for v in wall.data.vertices), Vector()) / len(wall.data.vertices)
print("RESULT" + json.dumps({{"points": res, "wall": list(centre)}}))
"""
            result = subprocess.run([sys.executable, "-c", probe], check=True, capture_output=True, text=True)
            probe_out = json.loads(result.stdout.split("RESULT")[1].splitlines()[0])
            blender = probe_out["points"]
        # the box lands where env (x, y, z) maps to Blender (x, -z, y)
        for got, want in zip(probe_out["wall"], [1.0, 3.0, 1.4]):
            self.assertAlmostEqual(got, want, places=4)
        sample = spec["camera"]["samples"][2]                    # t = 0.8 s = frame 20; all samples are equal
        for point, (bu, bv) in zip(points, blender):
            u, v = overlay.project(sample, point)
            self.assertAlmostEqual(bu, u, delta=0.05)
            self.assertAlmostEqual(bv, v, delta=0.05)


if __name__ == "__main__":
    unittest.main()
