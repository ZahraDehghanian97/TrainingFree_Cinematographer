"""Tests for path_metrics on a synthetic scene: a man walking toward a camera that backs away."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from scipy.spatial.transform import Rotation

sys.path.insert(0, str(Path(__file__).resolve().parent))
import path_metrics as pm  # noqa: E402

FPS, N, MPU = 24, 240, 1.5
T_TRACKER_TO_ENV = np.diag([1.0, -1.0, -1.0, 1.0])     # OpenCV world (y down, z forward) -> y up, -z forward


def look_at_gl(eye, target):
    f = np.asarray(target, float) - eye
    f /= np.linalg.norm(f)
    r = np.cross(f, [0, 1.0, 0]); r /= np.linalg.norm(r)
    return np.stack([r, np.cross(r, f), -f], axis=1)


def build(root):
    scene = root / "video" / "demo"
    for d in ("environment", "source", "shots/orbit-a"):
        (scene / d).mkdir(parents=True)
    t = np.arange(N) / FPS
    man = np.stack([np.zeros(N), np.full(N, 1.3), -2.0 + 0.8 * t], axis=1)       # walks toward +z
    cam = np.stack([np.zeros(N), np.full(N, 1.65), 0.8 * t], axis=1)            # backs away at his pace
    rots = [look_at_gl(c, m) for c, m in zip(cam, man)]
    env = {"id": "demo", "clock": {"durationSeconds": 10, "fpsHint": FPS},
           "entities": [{"id": "subject_1", "layout": {"role": "subject"},
                         "transform": {"position": {"keyframes": [{"t": float(a), "value": m.tolist()} for a, m in zip(t, man)]},
                                       "scale": {"keyframes": [{"t": 0, "value": [0.5, 0.73, 0.3]}]}}}]}
    (scene / "environment" / "demo.json").write_text(json.dumps(env))
    (scene / "scene.json").write_text(json.dumps({"scale": {"metersPerUnit": MPU}}))
    intr = {"fx": 789.8, "fy": 802.35, "cx": 336, "cy": 192, "imageSize": [672, 384]}
    samples = [{"t": float(a), "position": (c / MPU).tolist(), "rotation": Rotation.from_matrix(R).as_quat().tolist(),
                "intrinsics": intr} for a, c, R in zip(t, cam, rots)]
    tracking = {"source": {"frames": N}, "cameraTrajectory": {"samples": samples},
                "coordinates": {"trackerWorldToEnvironment": T_TRACKER_TO_ENV.tolist()}}
    (scene / "source" / "scene.tracking.json").write_text(json.dumps(tracking))
    (scene / "shots" / "orbit-a" / "keyframes.json").write_text(json.dumps({"keyframes": [
        {"id": "source-camera-start", "position": cam[0].tolist()}]}))
    return scene, t, man, cam, rots


def write_shot(scene, name, t, pos, rots, fov=26.9):
    d = scene / "shots" / name
    d.mkdir(parents=True, exist_ok=True)
    d.joinpath("trajectory.json").write_text(json.dumps({"samples": [
        {"t": float(a), "position": p.tolist(), "rotation": Rotation.from_matrix(R).as_quat().tolist(), "fovYDegrees": fov}
        for a, p, R in zip(t, pos, rots)]}))


def build_reference(root, cam, rots):
    """Static map + reconstruction cameras in the tracker world (units = metres / MPU)."""
    ref = root / "ref"
    (ref / "global_reconstruction").mkdir(parents=True)
    Tinv = np.linalg.inv(T_TRACKER_TO_ENV)
    c2w = np.tile(np.eye(4), (N, 1, 1))
    for i, (c, R) in enumerate(zip(cam, rots)):
        c2w[i, :3, :3] = Tinv[:3, :3] @ R @ pm.CV_TO_GL
        c2w[i, :3, 3] = Tinv[:3, :3] @ (c / MPU)
    np.savez(ref / "global_reconstruction" / "cameras.npz", cam_c2w=c2w)
    rng = np.random.default_rng(0)
    street = np.stack([rng.uniform(-6, 6, 40000), np.zeros(40000), rng.uniform(-30, 10, 40000)], axis=1)
    walls = np.stack([np.r_[np.full(20000, -6), np.full(20000, 6)], rng.uniform(0, 8, 40000), rng.uniform(-30, 10, 40000)], axis=1)
    pts_env = np.r_[street, walls] / MPU
    np.savez(ref / "static_map.npz", points=(Tinv[:3, :3] @ pts_env.T).T)
    return ref


class MetricsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.scene_dir, self.t, self.man, self.cam, self.rots = build(root)
        self.scene = pm.load_scene(self.scene_dir)
        self.ref = build_reference(root, self.cam, self.rots)

    def tearDown(self):
        self.tmp.cleanup()

    def metrics(self, pos, rots):
        write_shot(self.scene_dir, "x", self.t, pos, rots)
        p, r, f = pm.load_shot(self.scene_dir / "shots" / "x" / "trajectory.json", self.scene["times"])
        return pm.path_metrics(p, r, f, self.scene, 0.5)

    def test_source_path_scores_as_no_change(self):
        self.assertLess(pm.check_source_start(self.scene, self.scene_dir), 1e-6)
        m = self.metrics(self.cam, self.rots)
        self.assertLess(m["viewChangeDeg"]["max"], 0.01)
        self.assertAlmostEqual(m["orbitDeg"], 0.0, places=3)
        self.assertEqual(m["manInFrame"]["share"], 1.0)
        self.assertEqual(m["collisionFrames"], 0)
        self.assertLess(m["distanceMetres"]["spread"], 1e-6)

    def test_orbit_sign_screen_left_is_positive(self):
        for deg, sign in ((90, -1), (-90, +1)):      # rotation about +Y: +90 = counter-clockwise from above
            pos, rots = [], []
            for i, a in enumerate(np.linspace(0, deg, N)):
                off = Rotation.from_euler("y", a, degrees=True).apply(self.cam[0] - self.man[0])
                pos.append(self.man[i] + off)
                rots.append(look_at_gl(pos[-1], self.man[i]))
            m = self.metrics(np.array(pos), rots)
            self.assertAlmostEqual(m["orbitDeg"], sign * 90, delta=0.5)
            # the camera is 0.35 m above his centre, so a 90 deg turn about the vertical is a bit less in 3D
            self.assertTrue(85 < m["viewChangeDeg"]["end"] <= 90)
            # counter-clockwise from above ends on +x = screen right; so its sign is negative
            self.assertEqual(np.sign(pos[-1][0] - self.man[-1][0]), -sign)

    def test_collision_and_leaving_frame(self):
        pos = self.cam.copy()
        pos[:, 2] = np.linspace(0, -4, N)                 # camera pushes forward through the man
        rots = [self.rots[0]] * N
        m = self.metrics(pos, rots)
        self.assertGreater(m["collisionFrames"], 0)
        self.assertLess(m["distanceMetres"]["min"], 0.5)
        self.assertLess(m["manInFrame"]["share"], 1.0)
        self.assertGreater(m["manInFrame"]["offAxisDegMax"], 90)

    def test_height(self):
        pos = self.cam.copy()
        pos[:, 1] = np.linspace(1.65, 0.3, N)
        m = self.metrics(pos, [look_at_gl(p, q) for p, q in zip(pos, self.man)])
        self.assertAlmostEqual(m["heightMetres"]["end"], 0.3, places=3)
        self.assertEqual(m["belowStreetFrames"], 0)

    def test_coverage_mapping_found_and_drops_when_turning_away(self):
        cov = pm.Coverage(self.ref, self.scene, points=50000)
        self.assertTrue(cov.ok)
        self.assertAlmostEqual(cov.factor, MPU)
        frames = np.arange(0, N, 40)
        fov = np.full(N, 26.9)
        src = cov.share(self.scene["sourcePos"], self.scene["sourceRot"], fov, frames)
        self.assertGreater(src.mean(), 0.5)
        up = [R @ Rotation.from_euler("x", 80, degrees=True).as_matrix() for R in self.scene["sourceRot"]]
        sky = cov.share(self.scene["sourcePos"], np.array(up), fov, frames)
        self.assertLess(sky.mean(), src.mean())


class ShotSelectionTest(unittest.TestCase):
    def test_patterns(self):
        with tempfile.TemporaryDirectory() as tmp:
            scene = Path(tmp)
            for n in ("ours-orbit-left", "lamp-orbit-left-s0-subject", "orbit-a"):
                (scene / "shots" / n).mkdir(parents=True)
                (scene / "shots" / n / "trajectory.json").write_text("{}")
            self.assertEqual(pm.find_shots(scene, ["ours-*", "lamp-*"]),
                             ["lamp-orbit-left-s0-subject", "ours-orbit-left"])
            self.assertEqual(len(pm.find_shots(scene, None)), 3)


if __name__ == "__main__":
    unittest.main()
