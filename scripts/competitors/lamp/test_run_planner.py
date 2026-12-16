"""Tests for run_planner's pure helpers (no model, no LAMP checkout needed)."""

import sys
import unittest
from pathlib import Path

import numpy as np
from scipy.spatial.transform import Rotation

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_planner as rp  # noqa: E402

K = np.array([[415.7, 0, 360], [0, 415.7, 240], [0, 0, 1]])


def lamp_like(n=5, seed=0):
    """Cameras and subject the way LAMP returns them: mirrored by S."""
    rng = np.random.default_rng(seed)
    S = rp.REFLECT_X
    w2c_true, obj_true = [], []
    for _ in range(n):
        W = np.eye(4)
        W[:3, :3] = Rotation.random(random_state=rng).as_matrix()
        p = np.eye(4)
        p[:3, 3] = rng.normal(size=3)
        W[:3, 3] = -W[:3, :3] @ p[:3, 3] + np.array([0, 0, 4.0])   # subject 4 units ahead
        w2c_true.append(W)
        obj_true.append(p)
    w2c_true, obj_true = np.array(w2c_true), np.array(obj_true)
    return S @ w2c_true, np.einsum("ij,fjk->fik", S, obj_true), w2c_true, obj_true


class ProperCameraTest(unittest.TestCase):
    def test_recovers_proper_camera_and_world(self):
        E, q, W, p = lamp_like()
        self.assertTrue(np.all(np.linalg.det(E[:, :3, :3]) < 0))   # LAMP's output is a mirror
        w2c, obj = rp.proper_camera(E, q)
        np.testing.assert_allclose(np.linalg.det(w2c[:, :3, :3]), 1.0, atol=1e-9)
        # S is its own inverse, so this undoes the mirror exactly
        np.testing.assert_allclose(obj, p, atol=1e-12)

    def test_projection_unchanged(self):
        E, q, _, _ = lamp_like(seed=3)
        w2c, obj = rp.proper_camera(E, q)
        self.assertLess(rp.check_projection(K, E, q, w2c, obj), 1e-9)

    def test_subject_in_front(self):
        E, q, _, _ = lamp_like(seed=7)
        w2c, obj = rp.proper_camera(E, q)
        for W, o in zip(w2c, obj):
            _, z = rp.project(K, W, o[None, :3, 3])
            self.assertGreater(z[0], 0)


class MessageTest(unittest.TestCase):
    def test_text_only_turn(self):
        m = rp.user_message("orbit left" + rp.CAMERA_SUFFIX)
        self.assertEqual(m["role"], "user")
        self.assertEqual(m["content"], [{"type": "text", "text": "orbit left  Generate Camera Tags: "}])

    def test_suffixes_match_demo(self):
        self.assertEqual(rp.OBJECT_SUFFIX, ". Generate Object Trajectory: ")
        self.assertEqual(rp.CAMERA_SUFFIX, "  Generate Camera Tags: ")

    def test_chain_name(self):
        self.assertEqual(rp.camera_chain_kind(None), "free_form")
        self.assertEqual(rp.camera_chain_kind("Warning: missing parameters"), "relative")


class PromptsFileTest(unittest.TestCase):
    def test_prompts(self):
        import json
        spec = json.loads((Path(rp.__file__).parent / "prompts.json").read_text())
        ids = [q["id"] for q in spec["prompts"]]
        self.assertEqual(ids, ["orbit_left", "push_in_rise", "track_reveal", "ground_follow"])
        self.assertIn("toward the camera", spec["object_text"])


if __name__ == "__main__":
    unittest.main()
