"""Tests for lamp_to_tfc with a synthetic scene and a synthetic LAMP orbit."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from scipy.spatial.transform import Rotation

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lamp_to_tfc as lt  # noqa: E402


def look_at_gl(eye, target, up=(0, 1, 0)):
    """Camera-to-world rotation, camera looking down -Z (our axes)."""
    f = np.asarray(target, float) - eye
    f /= np.linalg.norm(f)
    r = np.cross(f, up); r /= np.linalg.norm(r)
    u = np.cross(r, f)
    return np.stack([r, u, -f], axis=1)


def lamp_orbit(n=81, radius=2.5, degrees=90.0):
    """A LAMP-world orbit around a fixed subject, stored the way run_planner saves it."""
    subject = np.array([0.3, -0.2, 4.0])              # arbitrary LAMP world, arbitrary units
    rng = np.random.default_rng(0)
    W = Rotation.random(random_state=rng).as_matrix()  # LAMP's world axes are unrelated to ours
    c2w = []
    for a in np.radians(np.linspace(0, degrees, n)):
        eye_local = np.array([radius * np.sin(a), 0.0, -radius * np.cos(a)])
        eye = W @ eye_local + subject
        R_gl = look_at_gl(eye, subject, up=W @ np.array([0, 1.0, 0]))
        M = np.eye(4)
        M[:3, :3] = R_gl @ lt.CV_TO_GL               # store as OpenCV axes, like LAMP
        M[:3, 3] = eye
        c2w.append(M)
    c2w = np.array(c2w)
    return c2w, np.repeat(subject[None], n, axis=0)


def write_scene(root, walk=1.0):
    """A scene where the man walks toward the camera (+Z) and the source camera looks at him."""
    scene = root / "video" / "demo"
    (scene / "environment").mkdir(parents=True)
    (scene / "shots" / "orbit-a").mkdir(parents=True)
    times = np.arange(240) / 24
    man = np.stack([np.zeros(240), np.full(240, 1.3), -2.0 + walk * times / 10], axis=1)
    env = {"id": "demo", "clock": {"durationSeconds": 10, "fpsHint": 24},
           "entities": [{"id": "static_floor", "layout": {"role": "floor"}},
                        {"id": "subject_1", "layout": {"role": "subject"},
                         "transform": {"position": {"keyframes": [
                             {"t": float(t), "value": m.tolist()} for t, m in zip(times, man)]}}}]}
    (scene / "environment" / "demo.json").write_text(json.dumps(env))
    (scene / "environment" / "manifest.json").write_text("{}")
    start = np.array([0.0, 1.65, 0.0])
    q = Rotation.from_matrix(look_at_gl(start, man[0])).as_quat()
    (scene / "shots" / "orbit-a" / "keyframes.json").write_text(json.dumps({"keyframes": [
        {"id": "source-camera-start", "position": start.tolist(), "rotation": q.tolist(),
         "fovYDegrees": 26.9}]}))
    return scene, man


def write_run(root, c2w, subject):
    run = root / "runs" / "orbit_left" / "seed0"
    run.mkdir(parents=True)
    np.savez(run / "lamp_path.npz", c2w=c2w, w2c=np.linalg.inv(c2w), subject=subject)
    (run / "run.json").write_text(json.dumps({"prompt": "orbit", "objectText": "man", "seed": 0,
                                              "cameraChain": "relative"}))
    return run


class PlaceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.scene_dir, self.man = write_scene(root)
        self.run = write_run(root, *lamp_orbit())
        self.scene = lt.load_scene(self.scene_dir, "orbit-a")

    def tearDown(self):
        self.tmp.cleanup()

    def converted(self, mode):
        name, meta = lt.convert(self.run, self.scene, self.scene_dir, mode, overwrite=True)
        doc = json.loads((self.scene_dir / "shots" / name / "trajectory.json").read_text())
        pos = np.array([s["position"] for s in doc["samples"]])
        rot = Rotation.from_quat([s["rotation"] for s in doc["samples"]]).as_matrix()
        t = np.array([s["t"] for s in doc["samples"]])
        return name, meta, doc, pos, rot, t

    def test_start_pose_pinned_in_both_modes(self):
        for mode in ("subject", "world"):
            _, _, _, pos, rot, _ = self.converted(mode)
            np.testing.assert_allclose(pos[0], self.scene["startPosition"], atol=1e-9)
            np.testing.assert_allclose(rot[0], self.scene["startRotation"], atol=1e-9)

    def test_subject_mode_orbits_the_real_man(self):
        name, meta, doc, pos, rot, t = self.converted("subject")
        man = self.scene["man"](t)
        d = np.linalg.norm(pos - man, axis=1)
        # LAMP keeps a constant radius around its subject -> constant real distance
        np.testing.assert_allclose(d, d[0], rtol=1e-3)
        self.assertAlmostEqual(meta["competitor"]["startShiftMetres"], 0.0, places=6)
        self.assertLess(meta["checks"]["manOffViewAxisDegrees"]["max"], 0.5)
        # the 90 degree orbit survives the placement
        a0, a1 = pos[0] - man[0], pos[-1] - man[-1]
        a0[1] = a1[1] = 0
        angle = np.degrees(np.arccos(a0 @ a1 / np.linalg.norm(a0) / np.linalg.norm(a1)))
        self.assertAlmostEqual(angle, 90.0, delta=0.5)

    def test_world_mode_ignores_the_walk(self):
        _, meta, _, pos, _, t = self.converted("world")
        # same orbit shape, but around where the man STARTED: he walks off its centre
        centre = self.man[0]
        d = np.linalg.norm(pos - centre, axis=1)
        np.testing.assert_allclose(d, d[0], rtol=1e-3)
        dist_to_man = meta["checks"]["distanceToManMetres"]
        self.assertGreater(dist_to_man["max"] - dist_to_man["min"], 0.05)

    def test_trajectory_format(self):
        name, _, doc, pos, _, t = self.converted("subject")
        self.assertTrue(name.startswith("lamp-orbit-left-s0-"))
        self.assertEqual(len(doc["samples"]), 241)
        self.assertEqual(t[0], 0.0)
        self.assertAlmostEqual(t[-1], 10.0)
        self.assertTrue(np.all(np.diff(t) > 0))
        s = doc["samples"][5]
        for key in ("t", "position", "rotation", "fovYDegrees", "positionVelocity", "positionAcceleration"):
            self.assertIn(key, s)
        self.assertTrue(np.all(np.isfinite(s["positionVelocity"])))
        self.assertEqual(doc["coordinates"]["cameraForwardAxis"], "-Z")

    def test_skips_existing_unless_overwrite(self):
        lt.convert(self.run, self.scene, self.scene_dir, "world", overwrite=True)
        name, meta = lt.convert(self.run, self.scene, self.scene_dir, "world", overwrite=False)
        self.assertIsNone(meta)


class AxesTest(unittest.TestCase):
    def test_cv_to_gl_keeps_the_view_direction(self):
        R_cv = Rotation.from_euler("y", 30, degrees=True).as_matrix()
        R_gl = R_cv @ lt.CV_TO_GL
        np.testing.assert_allclose(R_cv[:, 2], -R_gl[:, 2])     # OpenCV +Z forward == our -Z forward
        np.testing.assert_allclose(R_cv[:, 1], -R_gl[:, 1])     # OpenCV y down == our y up flipped
        self.assertAlmostEqual(np.linalg.det(R_gl), 1.0)


if __name__ == "__main__":
    unittest.main()
