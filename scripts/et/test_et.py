import io
"""Tests for the E.T. conversions, on a synthetic sample and a minimal template scene."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from scipy.spatial.transform import Rotation

sys.path.insert(0, str(Path(__file__).resolve().parent))
import et_lib as el  # noqa: E402
import et_to_scene as ets  # noqa: E402
import tfc_to_et as tte  # noqa: E402


def synthetic_et(root, sample_id="2011_test_00000_00000", frames=60):
    """A truck-right shot: camera 2 m behind a walking character, slightly above, y down."""
    et = root / "et-data"
    for d in ("traj", "char", "intrinsics", "caption", "caption_cam", "cam_segments"):
        (et / d).mkdir(parents=True, exist_ok=True)
    t = np.arange(frames)
    char = np.stack([0.01 * t, np.zeros(frames), 0.002 * t], axis=1)            # starts at the origin
    R = Rotation.from_euler("y", np.linspace(0, 10, frames)[:, None], degrees=True).as_matrix()
    cam = np.stack([0.02 * t, np.full(frames, -0.5), np.full(frames, -2.0)], axis=1)
    rows = np.concatenate([R, cam[:, :, None]], axis=2).reshape(frames, 12)
    np.savetxt(et / "traj" / f"{sample_id}.txt", rows)
    np.save(et / "char" / f"{sample_id}.npy", char)
    np.save(et / "intrinsics" / f"{sample_id}.npy", np.array([492, 492, 320, 172], np.float16))
    (et / "caption" / f"{sample_id}.txt").write_text("The camera trucks right as the character walks.")
    (et / "caption_cam" / f"{sample_id}.txt").write_text("The camera trucks right.")
    np.save(et / "cam_segments" / f"{sample_id}.npy", np.full(frames - 1, 9))
    (et / "pure_test_split.txt").write_text(f"{sample_id}\nother_a\nother_b\n")
    return et, sample_id, rows.reshape(frames, 3, 4), char


def template_scene(root):
    tpl = root / "tpl"
    (tpl / "environment").mkdir(parents=True)
    env = {"schemaVersion": "1.0", "kind": "environment", "id": "tpl", "promptExampleId": "tpl", "prompt": "",
           "clock": {"durationSeconds": 10, "timeDomain": "playback", "fpsHint": 24},
           "world": {"ground": {"y": 0}, "overviewCamera": {"position": [0, 0, 0], "target": [0, 0, 0]}},
           "entities": [
               {"id": "static_floor", "layout": {"role": "floor"},
                "transform": {"position": {"keyframes": [{"t": 0, "value": [9, 0, 9]}]}}},
               {"id": "subject_1", "label": "x", "layout": {"role": "subject"},
                "transform": {"space": "world", "position": {}, "rotation": [0, 0, 0, 1], "scale": {}}}],
           "semanticAnchors": [{"id": "subject_1_center", "entityId": "subject_1", "label": "x"}]}
    (tpl / "environment" / "tpl.json").write_text(json.dumps(env))
    (tpl / "environment" / "manifest.json").write_text(json.dumps({"environments": [{"id": "tpl"}]}))
    return tpl


class MappingTest(unittest.TestCase):
    def test_points_round_trip(self):
        p = np.random.default_rng(0).normal(size=(10, 3))
        np.testing.assert_allclose(el.points_scene_to_et(el.points_et_to_scene(p, 1.3), 1.3), p, atol=1e-12)

    def test_rotations_round_trip_and_proper(self):
        R = Rotation.random(5, random_state=1).as_matrix()
        S = el.rotations_et_to_scene(R)
        np.testing.assert_allclose(np.linalg.det(S), 1.0, atol=1e-9)
        np.testing.assert_allclose(el.rotations_scene_to_et(S), R, atol=1e-12)

    def test_camera_looking_at_hip_stays_looking_at_it(self):
        # identity camera in E.T. looks down +z (OpenCV); in our scene it must look down -z
        S = el.rotations_et_to_scene(np.eye(3)[None])[0]
        np.testing.assert_allclose(-S[:, 2], [0, 0, -1], atol=1e-12)   # our forward = -z axis of the camera
        np.testing.assert_allclose(S[:, 1], [0, 1, 0], atol=1e-12)     # our camera up = world up

    def test_floor_and_box(self):
        char = np.array([[0.0, 0.0, 0.0], [0.0, 0.02, 0.0]])
        c = el.floor_offset(char)
        centres = el.subject_box_centres(char, c)
        self.assertAlmostEqual(float(np.median(el.points_et_to_scene(char, c)[:, 1])), el.HIP_HEIGHT)
        self.assertAlmostEqual(float(np.median(centres[:, 1])), el.BOX_SIZE[1] / 2)

    def test_fov(self):
        self.assertAlmostEqual(el.fov_y_degrees([492, 492, 320, 172]), 38.53, places=1)


class SceneRoundTripTest(unittest.TestCase):
    def test_scene_files_and_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            et, sid, poses, char = synthetic_et(root)
            tpl = template_scene(root)
            env = json.loads((tpl / "environment" / "tpl.json").read_text())
            manifest = json.loads((tpl / "environment" / "manifest.json").read_text())
            out = root / "scenes"
            name = ets.write_scene(out, env, manifest, el.load_sample(et, sid), "pure")
            base = out / "video" / name
            scene_env = json.loads((base / "environment" / f"{name}.json").read_text())
            self.assertEqual(scene_env["clock"]["fpsHint"], 25.0)
            self.assertAlmostEqual(scene_env["clock"]["durationSeconds"], 59 / 25)
            subject = [e for e in scene_env["entities"] if e["id"] == "subject_1"][0]
            self.assertEqual(len(subject["transform"]["position"]["keyframes"]), 60)
            self.assertEqual(subject["transform"]["scale"]["keyframes"][0]["value"], list(el.BOX_SIZE))
            floor = [e for e in scene_env["entities"] if e["id"] == "static_floor"][0]
            self.assertEqual(floor["transform"]["position"]["keyframes"][0]["value"][1], 0)
            manifest_out = json.loads((base / "environment" / "manifest.json").read_text())
            self.assertEqual(manifest_out["environments"][0]["url"], f"/environments/{name}.json")
            tracking = json.loads((base / "source" / "scene.tracking.json").read_text())
            first = tracking["cameraTrajectory"]["samples"][0]
            self.assertEqual(first["intrinsics"]["imageSize"], [640.0, 344.0])
            # the camera starts above the floor and in front of... behind the character, like in E.T.
            self.assertGreater(first["position"][1], 0)
            # E.T. -> scene -> E.T. reproduces the original poses
            back = tte.convert(out, sid, tte.GROUND_TRUTH)
            np.testing.assert_allclose(back[:, :3, :4], poses, atol=1e-6)

    def test_choose_ids_is_seeded(self):
        with tempfile.TemporaryDirectory() as tmp:
            et, _, _, _ = synthetic_et(Path(tmp))
            a = ets.choose_ids(et, "pure", 2, 0)
            self.assertEqual(a, ets.choose_ids(et, "pure", 2, 0))
            self.assertEqual(len(a), 2)
            self.assertEqual(len(ets.choose_ids(et, "pure", 0, 0)), 3)


class LibraryTest(unittest.TestCase):
    def test_every_function_the_scripts_use_exists(self):
        """et_lib lost kitti_lines once in an edit; tfc_to_et.py only failed on the server."""
        import re
        used = set()
        for script in Path(__file__).resolve().parent.glob("*.py"):
            used |= set(re.findall(r"\bel\.([A-Za-z_]\w*)", script.read_text()))
        missing = sorted(name for name in used if not hasattr(el, name))
        self.assertEqual(missing, [])

    def test_kitti_lines_round_trip(self):
        c2w = np.tile(np.eye(4), (3, 1, 1))
        c2w[:, :3, 3] = [[0, 0, 0], [1, 2, 3], [-1.5, 0.25, 4]]
        back = np.loadtxt(io.StringIO(el.kitti_lines(c2w))).reshape(-1, 3, 4)
        np.testing.assert_allclose(back, c2w[:, :3, :4], atol=1e-5)


class SubjectBoxTest(unittest.TestCase):
    K = [492, 492, 320, 172]   # 38.5 degree vertical view, 640 x 344

    def camera_at_head_height(self, distance):
        """E.T. camera (y down, +z forward), level, 0.1 m below the head top, `distance` m from the hip.
        A level camera this high sees little below the chest up close, so the head box wins up to ~1.5 m."""
        c2w = np.eye(4)
        c2w[:3, 3] = [0, -el.HEAD_TOP_ABOVE_HIP + 0.1, -distance]
        return c2w

    def test_full_box_drop_unchanged(self):
        self.assertAlmostEqual(el.box_drop(el.BOX_SIZE), el.BOX_DROP)

    def test_tier_shrinks_with_distance(self):
        hip = np.zeros(3)
        tiers = [el.choose_subject_box(self.camera_at_head_height(d), hip, self.K) for d in (8.0, 3.5, 2.0, 0.9)]
        self.assertEqual([t[0] for t in tiers], ["full", "waist-up", "head-shoulders", "head"])

    def test_boxes_share_the_head_top(self):
        tops = [-el.box_drop(size) + size[1] / 2 for _, size in el.SUBJECT_TIERS]   # top above the hip (scene, y up)
        np.testing.assert_allclose(tops, el.HEAD_TOP_ABOVE_HIP)

    def test_nothing_in_frame(self):
        c2w = np.eye(4)
        c2w[:3, 3] = [0, 0, 0.3]                 # the hip is behind the camera
        self.assertIsNone(el.choose_subject_box(c2w, np.zeros(3), self.K))

    def test_head_cropped_when_only_part_of_the_head_shows(self):
        c2w = self.camera_at_head_height(0.45)    # so close that even the head box sticks out of the frame
        self.assertEqual(el.choose_subject_box(c2w, np.zeros(3), self.K)[0], "head-cropped")

    def test_fit_scene_records_the_tier(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            et, sid, _, _ = synthetic_et(root)
            tpl = template_scene(root)
            env = json.loads((tpl / "environment" / "tpl.json").read_text())
            man = json.loads((tpl / "environment" / "manifest.json").read_text())
            sample = el.load_sample(et, sid)
            ets.write_scene(root / "out", env, man, sample, "pure", "fit")
            meta = json.loads((root / "out" / "video" / f"et_{sid}" / "scene.json").read_text())["et"]
            self.assertEqual(meta["box"]["tier"], ets.subject_box(sample, "fit")[0])
            self.assertEqual(meta["box"]["mode"], "fit")


if __name__ == "__main__":
    unittest.main()
