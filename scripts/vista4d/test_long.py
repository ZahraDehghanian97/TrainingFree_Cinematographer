"""python3 -m unittest discover -s scripts/vista4d -p "test_*.py"   (from the repo root)

The long-video path without a GPU, Morteza's tools or his data:
 1. long_camera.external_camera: our cameras re-attached to this run's source cameras (follow-source offset kept,
    frame 0 exact), make_orbit's lens policy with our zoom on top, and its refusals;
 2. long_camera.main: a stand-in prepare script that imports make_orbit from its own geometry.py gets ours instead;
 3. the converter takes a reconstruction of any length (here 120 frames);
 4. run_long_shot.py and new_clip.py --long dry runs: the commands and their order.
"""
import contextlib
import io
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
import long_camera as lc  # noqa: E402
import new_clip as nc  # noqa: E402
import run_long_shot as rl  # noqa: E402
import test_trajectory_to_vista4d as synthetic  # noqa: E402
import trajectory_to_vista4d as tv  # noqa: E402


def yaw(deg):
    h = math.radians(deg)
    return np.array([[math.cos(h), 0, math.sin(h)], [0, 1, 0], [-math.sin(h), 0, math.cos(h)]])


def source_world(n=30):
    """Source cameras walking back along +Z (OpenCV world), looking at a subject at the origin; frame 0 = identity."""
    poses = np.repeat(np.eye(4)[None], n, axis=0)
    for i in range(n):
        poses[i, :3, :3] = yaw(0.5 * i)
        poses[i, :3, 3] = [0.01 * i, 0, -0.05 * i]
    poses[0] = np.eye(4)
    intrinsics = np.tile([718.0, 729.0, 336.0, 192.0], (n, 1)) + np.arange(n)[:, None] * [0.4, 0.4, 0, 0]  # focal jitter
    centers = np.tile([0.0, 0.0, 3.0], (n, 1))
    return poses.astype(np.float32), intrinsics.astype(np.float32), centers


def our_camera(poses, angle=20.0):
    """A camera that swings around the subject relative to each source camera (offset grows to `angle`)."""
    n = len(poses)
    out = poses.astype(np.float64).copy()
    for i in range(1, n):
        s = i / (n - 1)
        offset = np.eye(4)
        offset[:3, :3] = yaw(angle * s)
        offset[:3, 3] = [0.4 * s, 0, 0.1 * s]
        out[i] = poses[i].astype(np.float64) @ offset
    return out.astype(np.float32)


class ExternalCameraTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.poses, self.K, self.centers = source_world()
        self.ours = our_camera(self.poses)
        np.savez(self.tmp / "ours.npz", cam_c2w=self.ours, intrinsics=self.K)
        np.savez(self.tmp / "reference.npz", cam_c2w=self.poses, intrinsics=self.K)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def make(self, **kw):
        return lc.external_camera(self.tmp / "ours.npz", self.tmp / "reference.npz", **kw)

    def test_same_reconstruction_gives_our_camera_and_his_lens(self):
        target, lens, info = self.make()(self.poses, self.K, self.centers, 90, "right")
        np.testing.assert_allclose(target, self.ours, atol=1e-5)
        self.assertTrue(np.array_equal(target[0], self.poses[0]))
        self.assertTrue(np.array_equal(lens, np.repeat(self.K[:1], len(self.K), axis=0)))   # make_orbit's policy
        self.assertTrue(info["first_pose_exact"] and info["first_intrinsics_exact"])
        self.assertEqual(info["zoom_range"], [1.0, 1.0])
        self.assertEqual(len(info["camera_subject_coordinates"]), len(self.poses))

    def test_offsets_follow_this_runs_source_cameras(self):
        """A prepare that is not bit-identical to the reference: each camera keeps its offset from its source camera."""
        moved = self.poses.astype(np.float64).copy()
        moved[:, :3, 3] += 1e-4 * np.arange(len(moved))[:, None]
        moved = moved.astype(np.float32)
        target, _, info = self.make()(moved, self.K, self.centers)
        for i in (5, 17, 29):
            want = moved[i].astype(np.float64) @ np.linalg.inv(self.poses[i].astype(np.float64)) @ self.ours[i]
            np.testing.assert_allclose(target[i], want, atol=1e-5)
        self.assertTrue(np.array_equal(target[0], moved[0]))
        self.assertGreater(info["reference_max_position_error"], 0)

    def test_zoom_on_top_of_the_constant_lens(self):
        zoomed = self.K.copy()
        zoomed[:, :2] *= np.linspace(1.0, 1.2, len(zoomed))[:, None]
        np.savez(self.tmp / "ours.npz", cam_c2w=self.ours, intrinsics=zoomed)
        _, lens, info = self.make()(self.poses, self.K, self.centers)
        np.testing.assert_allclose(lens[-1, :2], self.K[0, :2] * 1.2, rtol=1e-5)
        np.testing.assert_allclose(lens[:, 2:], np.repeat(self.K[:1, 2:], len(lens), axis=0))
        self.assertTrue(np.array_equal(lens[0], self.K[0]))
        self.assertAlmostEqual(info["zoom_range"][1], 1.2, places=5)

    def test_refusals(self):
        other = self.poses.copy()
        other[:, :3, 3] *= 3.0                                  # another reconstruction, not numerical noise
        other[0] = self.poses[0]
        with self.assertRaisesRegex(ValueError, "another reconstruction"):
            self.make()(other, self.K, self.centers)
        with self.assertRaisesRegex(ValueError, "shape"):
            self.make()(self.poses[:20], self.K[:20], self.centers[:20])
        with self.assertRaisesRegex(ValueError, "behind"):
            self.make()(self.poses, self.K, -self.centers)
        start = self.ours.copy()
        start[0, 0, 3] += 0.1
        np.savez(self.tmp / "ours.npz", cam_c2w=start, intrinsics=self.K)
        with self.assertRaisesRegex(ValueError, "first source camera"):
            self.make()(self.poses, self.K, self.centers)


STAND_IN_GEOMETRY = "def make_orbit(poses, intrinsics, centers, degrees=90, direction='right'):\n    raise RuntimeError('orbit')\n"
STAND_IN_PREPARE = '''import argparse, sys
import numpy as np
from geometry import make_orbit
def main():
    p = argparse.ArgumentParser(); p.add_argument("--source"); p.add_argument("--output-dir")
    a = p.parse_args()
    d = np.load(a.source)
    target, lens, info = make_orbit(d["cam_c2w"], d["intrinsics"], np.tile([0.0, 0.0, 3.0], (len(d["cam_c2w"]), 1)), 90, "right")
    np.savez(a.output_dir + "/out.npz", target=target, lens=lens)
    print(info["source"])
'''


class LauncherTest(unittest.TestCase):
    def test_prepare_gets_our_camera(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "tools" / "preprocess").mkdir(parents=True)
            (tmp / "tools" / "preprocess" / "geometry.py").write_text(STAND_IN_GEOMETRY)
            (tmp / "tools" / "preprocess" / "prepare_stable_longvideo.py").write_text(STAND_IN_PREPARE)
            poses, K, _ = source_world()
            ours = our_camera(poses)
            np.savez(tmp / "ours.npz", cam_c2w=ours, intrinsics=K)
            np.savez(tmp / "source.npz", cam_c2w=poses, intrinsics=K)
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                code = lc.main(["--camera", str(tmp / "ours.npz"), "--reference", str(tmp / "source.npz"),
                                "--tools-dir", str(tmp / "tools"), "--",
                                "--source", str(tmp / "source.npz"), "--output-dir", str(tmp)])
            self.assertEqual(code, 0)
            self.assertIn("external camera", buffer.getvalue())
            with np.load(tmp / "out.npz") as out:
                np.testing.assert_allclose(out["target"], ours, atol=1e-5)
            sys.modules.pop("prepare_stable_longvideo", None)
            sys.modules.pop("geometry", None)


class LongConverterTest(unittest.TestCase):
    def test_any_frame_count(self):
        n, fps = 120, synthetic.FPS
        samples = [{"t": float(t), "sourceFrame": i, "rotation": synthetic.quat_yaw(2.0 * t),
                    "position": [0.05 * t, 1.6, 0.8 * t]} for i, t in enumerate(np.arange(150) / fps)]
        source = synthetic.FakeSource(samples)
        times = np.arange(n) / fps
        A, K, _ = synthetic.pi3x_like(source, times, k=4.6)
        doc = {"schemaVersion": "1.0", "kind": "cameraTrajectory", "environmentId": "synthetic",
               "orientation": {"mode": "quaternion"}, "interpolation": {"position": "linear"},
               "samples": [{"t": s["t"], "rotation": s["rotation"], "fovYDegrees": 40.0,
                            "position": [s["position"][0] + 0.004 * k, s["position"][1], s["position"][2]]}
                           for k, s in enumerate(samples[:n])]}
        poses, intrinsics, report, _ = tv.convert(doc, source, A, K, times)
        self.assertEqual(poses.shape, (n, 4, 4))
        self.assertAlmostEqual(report["alignment"]["piUnitsPerMetre"], 4.6, places=3)
        tv.validate_for_runner(poses, intrinsics, A, K)
        self.assertEqual(len(report["targetFromSourceMetres"]), n)


PIANIST_TRACKING = rl.REPO / "video" / "the-pianist" / "source" / "scene.tracking.json"


class DryRunTest(unittest.TestCase):
    def setUp(self):
        self.scene = "long-dry-run-test"
        self.dir = rl.REPO / "video" / self.scene
        (self.dir / "source").mkdir(parents=True)
        shutil.copy(PIANIST_TRACKING, self.dir / "source" / "scene.tracking.json")
        (self.dir / "scene.json").write_text(json.dumps({"description": "A man walks.", "vista4dLong": {
            "rawRun": "/raw/run", "rawManifest": "/raw/run/raw_manifest.json", "input240": "/raw/run/source/input_240.mp4",
            "frames": 200, "fps": 24, "overlap": 17, "toolsDir": "/v4d/longvideo/tools/stable_v3",
            "runtimeRepo": "/v4d/longvideo/runtime/repo"}}))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def run_main(self, module, argv):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = module.main(argv)
        return code, buffer.getvalue()

    def test_long_shot_commands(self):
        code, text = self.run_main(rl, ["--scene", self.scene, "--shot", "s1", "--prompt", "Orbit him.",
                                        "--vista4d-root", "/v4d", "--dry-run"])
        self.assertEqual(code, 0)
        order = [text.index(f"=== {name}") for name in ("reference", "trajectory", "camera", "prepare", "render-0", "render-6")]
        self.assertEqual(order, sorted(order))
        self.assertIn("--start 0.000000000", text)                       # one plan from t = 0, no window
        self.assertIn("--source-frames 0-199", text)
        self.assertIn("long_camera.py --camera", text)
        self.assertIn("prepare_stable_longvideo.py --raw-manifest /raw/run/raw_manifest.json", text)
        self.assertNotIn("=== generate", text)                           # stops after the renders by default
        code, text = self.run_main(rl, ["--scene", self.scene, "--shot", "s1", "--prompt", "Orbit him.",
                                        "--vista4d-root", "/v4d", "--dry-run", "--generate"])
        self.assertIn("longvideo_runner.py run", text)
        self.assertIn("--adaptive-max-gib 16", text)
        self.assertIn("--prompt 'A man walks.'", text)
        self.assertIn("=== qa", text)

    def test_new_clip_long(self):
        with tempfile.TemporaryDirectory() as tmp:
            machine = Path(tmp) / "machine.json"
            machine.write_text(json.dumps({"work_root": f"{tmp}/work"}))
            raw = Path(tmp) / "raw"
            raw.mkdir()
            (raw / "raw_manifest.json").write_text(json.dumps({"source": {"normalized_video": f"{tmp}/norm/input_240.mp4"}}))
            code, text = self.run_main(nc, ["--scene", "nc-long-test", "--machine", str(machine), "--long",
                                            "--raw-run", str(raw), "--vista4d-root", "/v4d", "--dry-run"])
            self.assertEqual(code, 0)                                     # no --video needed with --raw-run
            self.assertNotIn("preprocess_driver.py", text)
            self.assertIn(f"prepare_stable_longvideo.py --raw-manifest {raw}/raw_manifest.json --frames 240", text)
            self.assertIn(f"--output-dir {tmp}/work/nc-long-test/long_prepared", text)          # his alignment first
            self.assertIn(f"merge_windows.py --prepared {tmp}/work/nc-long-test/long_prepared "
                          f"--output-dir {tmp}/work/nc-long-test/long_reference", text)         # then our merge
            self.assertIn(f"pi3_scene.py --recon {tmp}/work/nc-long-test/long_reference/global_reconstruction", text)
            self.assertIn(f"--source-video {tmp}/norm/input_240.mp4", text)
            self.assertIn("--fps 24", text)
            code, text = self.run_main(nc, ["--scene", "nc-long-test", "--video", "/films/a.mp4", "--start", "3",
                                            "--machine", str(machine), "--long", "--vista4d-root", "/v4d", "--dry-run"])
            self.assertIn(f"-ss 3.0 -i /films/a.mp4 -t 10.5", text)
            self.assertIn("preprocess_driver.py --root /v4d --input", text)
            self.assertIn("--run-name tfc_long_nc-long-test", text)
            order = [text.index(f"=== {name}:") for name in ("cut", "raw", "prepare", "merge", "scene", "register")]
            self.assertEqual(order, sorted(order))
            self.assertFalse((nc.REPO / "video" / "nc-long-test").exists())

    def test_new_clip_long_with_an_existing_reference(self):
        with tempfile.TemporaryDirectory() as tmp:
            machine = Path(tmp) / "machine.json"
            machine.write_text(json.dumps({"work_root": f"{tmp}/work"}))
            raw = Path(tmp) / "raw"
            raw.mkdir()
            (raw / "raw_manifest.json").write_text(json.dumps({"source": {"normalized_video": f"{tmp}/norm/input_240.mp4"}}))
            code, text = self.run_main(nc, ["--scene", "nc-long-test", "--machine", str(machine), "--long",
                                            "--raw-run", str(raw), "--reference", f"{raw}/preprocessed",
                                            "--vista4d-root", "/v4d", "--dry-run"])
            self.assertEqual(code, 0)
            self.assertNotIn("prepare_stable_longvideo.py", text)        # no prepare: his finished one is used
            self.assertIn(f"merge_windows.py --prepared {raw}/preprocessed --output-dir {tmp}/work/nc-long-test/long_reference", text)
            self.assertIn(f"pi3_scene.py --recon {tmp}/work/nc-long-test/long_reference/global_reconstruction", text)
            code, text = self.run_main(nc, ["--scene", "nc-long-test", "--machine", str(machine), "--long",
                                            "--raw-run", str(raw), "--reference", f"{raw}/preprocessed", "--no-merge",
                                            "--vista4d-root", "/v4d", "--dry-run"])
            self.assertNotIn("merge_windows.py", text)                   # --no-merge: his folder is the reference
            self.assertIn(f"pi3_scene.py --recon {raw}/preprocessed/global_reconstruction", text)
            ours = Path(tmp) / "merged"
            ours.mkdir()
            (ours / "manifest.json").write_text(json.dumps({"derived_from": {"tool": "tfc merge_windows v1"}}))
            code, text = self.run_main(nc, ["--scene", "nc-long-test", "--machine", str(machine), "--long",
                                            "--raw-run", str(raw), "--reference", str(ours),
                                            "--vista4d-root", "/v4d", "--dry-run"])
            self.assertNotIn("merge_windows.py", text)                   # already ours: used as is
            self.assertIn(f"pi3_scene.py --recon {ours}/global_reconstruction", text)

    def test_long_shot_reuses_the_scene_reference(self):
        doc = json.loads((self.dir / "scene.json").read_text())
        doc["vista4dLong"]["reference"] = "/work/scene/long_reference"
        (self.dir / "scene.json").write_text(json.dumps(doc))
        code, text = self.run_main(rl, ["--scene", self.scene, "--shot", "s1", "--prompt", "Orbit him.",
                                        "--vista4d-root", "/v4d", "--dry-run"])
        self.assertIn("--recon /work/scene/long_reference/global_reconstruction", text)
        self.assertIn("--reference /work/scene/long_reference/global_reconstruction/cameras.npz", text)

    def test_long_shot_uses_our_corrected_reference_as_is(self):
        with tempfile.TemporaryDirectory() as tmp:
            ref = Path(tmp) / "aligned"
            ref.mkdir()
            (ref / "manifest.json").write_text(json.dumps({"derived_from": {"tool": "tfc merge_windows v1"}}))
            doc = json.loads((self.dir / "scene.json").read_text())
            doc["vista4dLong"]["reference"] = str(ref)
            (self.dir / "scene.json").write_text(json.dumps(doc))
            code, text = self.run_main(rl, ["--scene", self.scene, "--shot", "s1", "--prompt", "Orbit him.",
                                            "--vista4d-root", "/v4d", "--dry-run"])
            self.assertEqual(code, 0)
            self.assertIn(f"use_reference.py --reference {ref}", text)
            self.assertNotIn("long_camera.py", text)                      # his prepare would redo his alignment
            self.assertIn(f"--recon {ref}/global_reconstruction", text)

    def test_long_shot_refuses_a_scene_from_another_reconstruction(self):
        with tempfile.TemporaryDirectory() as tmp:
            ref = Path(tmp) / "merged"
            (ref / "global_reconstruction").mkdir(parents=True)
            np.savez(ref / "global_reconstruction" / "cameras.npz", cam_c2w=np.repeat(np.eye(4)[None], 3, 0))
            (ref / "manifest.json").write_text(json.dumps({"derived_from": {"tool": "tfc merge_windows v1"}}))
            doc = json.loads((self.dir / "scene.json").read_text())
            doc["vista4dLong"]["reference"] = str(ref)
            (self.dir / "scene.json").write_text(json.dumps(doc))
            tracking_path = self.dir / "source" / "scene.tracking.json"
            tracking = json.loads(tracking_path.read_text())
            tracking.setdefault("provenance", {})["reconCamerasSha256"] = "0" * 64        # built from something else
            tracking_path.write_text(json.dumps(tracking))
            argv = ["--scene", self.scene, "--shot", "s1", "--prompt", "Orbit him.", "--vista4d-root", "/v4d", "--dry-run"]
            errors = io.StringIO()
            with contextlib.redirect_stderr(errors):
                code, text = self.run_main(rl, argv)
            self.assertNotEqual(code, 0)
            self.assertIn("different reconstruction than its reference", text + errors.getvalue())
            code, _ = self.run_main(rl, argv + ["--allow-reference-mismatch"])
            self.assertEqual(code, 0)
            tracking["provenance"]["reconCamerasSha256"] = rl.sha256(ref / "global_reconstruction" / "cameras.npz")
            tracking_path.write_text(json.dumps(tracking))
            code, _ = self.run_main(rl, argv)                                       # the same reconstruction: fine
            self.assertEqual(code, 0)


class ReferenceMatchTest(unittest.TestCase):
    def test_merged_from_checks_the_exact_prepared_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            prepared, merged = Path(tmp) / "prepared", Path(tmp) / "merged"
            prepared.mkdir()
            merged.mkdir()
            (prepared / "manifest.json").write_text('{"a": 1}')
            (merged / "merge_report.json").write_text("{}")
            (merged / "manifest.json").write_text(json.dumps({"derived_from": {
                "manifest_sha256": nc.sha256(prepared / "manifest.json")}}))
            self.assertTrue(nc.merged_from(merged, prepared))
            (prepared / "manifest.json").write_text('{"a": 2}')            # his prepare was redone: merge again
            self.assertFalse(nc.merged_from(merged, prepared))


class UseReferenceTest(unittest.TestCase):
    def test_writes_a_prepared_manifest_around_our_camera(self):
        import use_reference as ur
        with tempfile.TemporaryDirectory() as tmp:
            ref, run = Path(tmp) / "ref", Path(tmp) / "run"
            (ref / "global_reconstruction").mkdir(parents=True)
            poses = np.repeat(np.eye(4)[None], 60, axis=0)
            k = np.tile([800.0, 800.0, 336.0, 192.0], (60, 1))
            np.savez(ref / "global_reconstruction" / "cameras.npz", cam_c2w=poses, intrinsics=k)
            np.savez(ref / "static_map.npz", points=np.zeros((5, 3), np.float32))
            windows = [{"index": i, "frame_indices": list(range(s, min(s + 20, 60)))} for i, s in enumerate((0, 16, 32, 48))]
            (ref / "manifest.json").write_text(json.dumps({
                "derived_from": {"tool": "tfc global_align v1"}, "global_reconstruction": str(ref / "global_reconstruction"),
                "static_map": str(ref / "static_map.npz"), "static_map_sha256": ur.sha256(ref / "static_map.npz"),
                "windows": windows}))
            camera = Path(tmp) / "cameras_global.npz"
            target = poses.copy()
            target[:, 0, 3] = np.arange(60) * 0.01
            np.savez(camera, cam_c2w=target, intrinsics=k)
            self.assertTrue(ur.is_ours(ref))
            self.assertEqual(ur.main(["--reference", str(ref), "--camera", str(camera), "--output-dir", str(run)]), 0)
            m = json.loads((run / "manifest.json").read_text())
            self.assertEqual(m["global_reconstruction"], str(ref / "global_reconstruction"))   # ours, untouched
            self.assertEqual(ur.sha256(m["global_camera"]), m["global_camera_sha256"])
            with np.load(m["windows"][2]["camera_path"]) as data:
                np.testing.assert_allclose(data["cam_c2w"][:, 0, 3], np.arange(32, 52) * 0.01)
            self.assertTrue(m["windows"][0]["render_dir"].startswith(str(run)))
            short = Path(tmp) / "short.npz"
            np.savez(short, cam_c2w=target[:59], intrinsics=k[:59])
            self.assertEqual(ur.main(["--reference", str(ref), "--camera", str(short), "--output-dir", str(run)]), 2)
            (ref / "manifest.json").write_text(json.dumps({"kind": "his"}))
            self.assertFalse(ur.is_ours(ref))


if __name__ == "__main__":
    unittest.main()
