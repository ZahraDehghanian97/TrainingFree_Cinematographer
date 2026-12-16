"""python3 -m unittest discover -s scripts/scene -p "test_pi3_scene.py"   (from the repo root)

pi3_scene.py on a synthetic Pi3X reconstruction with known geometry (OpenCV world, arbitrary unit):
a floor 1.0 unit below the cameras, a wall at z = 6, a person (front plane 0.3 wide, head top 1.12 above the floor)
walking towards a camera that dollies back and turns slightly. Rendered exactly into depth maps and masks.
"""
import json
import math
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import pi3_scene as ps  # noqa: E402

W, H, F = 160, 96, 120.0
FLOOR_Y, WALL_Z, HEAD = 1.0, 6.0, -0.12        # OpenCV world: +Y down


def yaw(deg):
    h = math.radians(deg)
    return np.array([[math.cos(h), 0, math.sin(h)], [0, 1, 0], [-math.sin(h), 0, math.cos(h)]])


def render(pose, person_z, person_x=0.0):
    u, v = np.meshgrid(np.arange(W) + 0.5, np.arange(H) + 0.5)
    rays = np.stack([(u - W / 2) / F, (v - H / 2) / F, np.ones_like(u)], -1) @ pose[:3, :3].T
    c = pose[:3, 3]
    depth = np.full((H, W), np.inf)
    person = np.zeros((H, W), bool)
    with np.errstate(divide="ignore", invalid="ignore"):
        t_floor = np.where(rays[..., 1] > 0, (FLOOR_Y - c[1]) / rays[..., 1], np.inf)
        t_wall = np.where(rays[..., 2] > 0, (WALL_Z - c[2]) / rays[..., 2], np.inf)
        t_person = np.where(rays[..., 2] > 0, (person_z - c[2]) / rays[..., 2], np.inf)
    hit = c + t_person[..., None] * rays
    on_person = (np.abs(hit[..., 0] - person_x) <= 0.15) & (hit[..., 1] >= HEAD) & (hit[..., 1] <= FLOOR_Y)
    t_person = np.where(on_person, t_person, np.inf)
    t = np.minimum(np.minimum(t_floor, t_wall), t_person)
    person = on_person & (t_person <= t)
    # rays are scaled so their camera-space z is 1: t is the z-depth
    depth = np.where(np.isfinite(t), t, 0).astype(np.float32)
    return depth, person


def make_recon(folder: Path, n=30):
    import cv2
    (folder / "depths").mkdir(parents=True)
    (folder / "dynamic_mask").mkdir()
    poses = np.repeat(np.eye(4)[None], n, axis=0)
    for i in range(n):
        poses[i, :3, :3] = yaw(0.3 * i)
        poses[i, :3, 3] = [0.0, 0.0, -0.05 * i]
    poses[0] = np.eye(4)
    intrinsics = np.tile([F, F, W / 2, H / 2], (n, 1))
    for i in range(n):
        depth, person = render(poses[i], 3.0 - 0.02 * i)
        np.save(folder / "depths" / f"{i:05d}.npy", depth)
        cv2.imwrite(str(folder / "dynamic_mask" / f"{i:05d}.png"), person.astype(np.uint8) * 255)
    np.savez(folder / "cameras.npz", cam_c2w=poses.astype(np.float32), intrinsics=intrinsics.astype(np.float32))
    return poses


class Pi3SceneTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.poses = make_recon(cls.tmp / "recon")
        cls.scene = ps.build(cls.tmp / "recon", "synthetic", fps=24.0)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def test_floor_up_and_metres(self):
        s = self.scene
        self.assertGreater(s["floor"]["count"], 500)
        self.assertGreater(s["R"][1] @ np.array([0, -1.0, 0]), 0.999)          # up = OpenCV -Y
        self.assertAlmostEqual(s["meters_per_unit"], 1.75 / (FLOOR_Y - HEAD), delta=0.03 * 1.75 / 1.12)
        self.assertAlmostEqual(s["camera_env"][0][1], FLOOR_Y, delta=0.02)      # camera height above the floor
        np.testing.assert_allclose(s["camera_env"][0][[0, 2]], [0, 0], atol=1e-9)  # origin under the first camera

    def test_wall_and_person(self):
        s = self.scene
        self.assertGreaterEqual(len(s["walls"]), 1)
        self.assertEqual(len(s["subjects"]), 1)
        sub = s["subjects"][0]
        body = ps.BODY_DEPTH_M / s["meters_per_unit"]
        # front plane at z = 3 (camera 0 at z = 0, looking down -Z in our frame): centre half a body depth behind
        self.assertAlmostEqual(-sub["centre"][0][2], 3.0 + body / 2, delta=0.04)
        self.assertAlmostEqual(sub["size"][0], 0.30, delta=0.04)
        self.assertEqual(len(sub["t"]), 30)
        approach = -sub["centre"][-1][2] - (-sub["centre"][0][2])
        self.assertAlmostEqual(approach, -0.02 * 29, delta=0.05)                # walks 0.58 towards the camera

    def test_camera_axes(self):
        s = self.scene
        # camera 0 looks along our -Z with +Y up: its rotation in the environment is the identity
        np.testing.assert_allclose(s["camera_rot"][0], np.eye(3), atol=2e-3)
        q = ps.quaternion(s["camera_rot"][10])
        self.assertAlmostEqual(abs(q[1]), abs(math.sin(math.radians(3.0) / 2)), delta=1e-3)

    def test_documents(self):
        out = self.tmp / "out"
        code = ps.main(["--recon", str(self.tmp / "recon"), "--scene-id", "synthetic", "--output-dir", str(out),
                        "--fps", "24", "--first-source-frame", "100", "--subject-label", "The walker"])
        self.assertEqual(code, 0)
        env = json.loads((out / "scene.environment.json").read_text())
        tracking = json.loads((out / "scene.tracking.json").read_text())
        scale = json.loads((out / "scale.json").read_text())
        roles = [e.get("layout", {}).get("role") for e in env["entities"]]
        self.assertIn("floor", roles)
        self.assertIn("subject", roles)
        self.assertEqual(env["coordinates"]["metricScale"]["status"], "relative")
        subject = [e for e in env["entities"] if e["id"] == "subject_1"][0]
        self.assertEqual(subject["label"], "The walker")
        self.assertEqual(len(subject["transform"]["position"]["keyframes"]), 30)
        samples = tracking["cameraTrajectory"]["samples"]
        self.assertEqual(samples[0]["sourceFrameIndex"], 100)
        self.assertEqual(samples[0]["intrinsics"]["imageSize"], [W, H])
        self.assertEqual(tracking["provenance"]["reconCamerasSha256"], ps.sha256(self.tmp / "recon" / "cameras.npz"))
        self.assertAlmostEqual(scale["metersPerUnit"], self.scene["meters_per_unit"])
        self.assertTrue((out / "static_points.ply").is_file())

    def test_converter_recognises_the_reconstruction(self):
        """The Vista4D converter reads the cameras.npz hash from the tracking and switches to the exact scale."""
        sys.path.insert(0, str(HERE.parent / "vista4d"))
        import trajectory_to_vista4d as tv
        scene_dir = self.tmp / "scene"
        (scene_dir / "source").mkdir(parents=True)
        ps.main(["--recon", str(self.tmp / "recon"), "--scene-id", "s", "--output-dir", str(scene_dir / "source"),
                 "--fps", "24"])
        (scene_dir / "scene.json").write_text(json.dumps({"sceneId": "s", "metersPerTrackerUnitApplied": 1.5625}))
        source = tv.SourceCamera(scene_dir)
        self.assertEqual(source.recon_cameras_sha256, tv.sha256(self.tmp / "recon" / "cameras.npz"))
        self.assertAlmostEqual(source.fov_at(0.0), math.degrees(2 * math.atan(H / 2 / F)), places=6)

    def test_no_person_or_floor(self):
        empty = self.tmp / "empty"
        shutil.copytree(self.tmp / "recon", empty)
        for f in (empty / "dynamic_mask").glob("*.png"):
            import cv2
            cv2.imwrite(str(f), np.zeros((H, W), np.uint8))
        self.assertEqual(ps.main(["--recon", str(empty), "--scene-id", "x", "--output-dir", str(self.tmp / "o2")]), 4)


if __name__ == "__main__":
    unittest.main()
