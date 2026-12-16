"""python3 -m unittest discover -s scripts/vista4d -p "test_*.py"   (from the repo root)

Synthetic checks of the optimizer -> Vista4D camera converter (no GPU, no Vista4D install):
 1. a reconstruction that is an exact similarity of our scene (rotation, scale 4.6, first camera = identity) is
    recovered, and the target path comes out where that similarity puts it;
 2. axis conventions: environment right/up/back become OpenCV right/down/back;
 3. the file passes run_pianist.py's own checks (bit-exact first camera and intrinsics);
 4. a zooming or unpinned trajectory is refused; the command line writes the .npz + report.
"""
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import trajectory_to_vista4d as tv  # noqa: E402

FPS = 24.0
TIMES = np.arange(tv.FRAMES) / FPS


def quat_yaw(deg):
    h = math.radians(deg) / 2
    return [0.0, math.sin(h), 0.0, math.cos(h)]


def source_samples(metres_per_unit=1.0):
    """Source camera pulling back (+Z in the environment) and panning a little, positions in tracker units."""
    out = []
    for i, t in enumerate(np.arange(60) / FPS):
        out.append({"t": float(t), "sourceFrame": i, "rotation": quat_yaw(2.0 * t),
                    "position": [0.05 * t / metres_per_unit, 1.6 / metres_per_unit, (0.8 * t) / metres_per_unit]})
    return out


def trajectory_doc(samples, *, fov=40.0, zoom_to=None, offset=(0.6, 0.2, -0.3), environment="synthetic"):
    """Pinned at the source camera, then drifting by `offset` (environment metres) over the clip."""
    out = []
    duration = TIMES[-1]
    for k in range(0, 13):
        t = duration * k / 12
        src = next(s for s in samples if abs(s["t"] - round(t * FPS) / FPS) < 1e-9)
        s = (t / duration) ** 2 * (3 - 2 * t / duration)
        out.append({"t": float(t),
                    "position": [src["position"][a] + s * offset[a] for a in range(3)],
                    "rotation": quat_yaw(2.0 * t + 15 * s),
                    "fovYDegrees": fov if zoom_to is None else fov + (zoom_to - fov) * s})
    # sample times of the doc must match the source camera exactly at t=0; the rest is interpolated
    return {"schemaVersion": "1.0", "kind": "cameraTrajectory", "environmentId": environment,
            "orientation": {"mode": "quaternion"}, "interpolation": {"position": "linear"}, "samples": out}


class FakeSource(tv.SourceCamera):
    def __init__(self, samples, metres_per_unit=1.0):
        self.scene_id = "synthetic"
        self.metres_per_unit = metres_per_unit
        self.t = np.array([s["t"] for s in samples])
        self.frames = [s["sourceFrame"] for s in samples]
        self.p = np.array([s["position"] for s in samples]) * metres_per_unit
        self.q = np.array([s["rotation"] for s in samples])


def pi3x_like(source, times, k):
    """Reconstruction = similarity of our source camera with frame 0 at the identity (as Pi3X writes it)."""
    B = [tv.to_cv(R, c) for c, R in (source.at(t) for t in times)]
    R0, c0 = B[0][:3, :3], B[0][:3, 3]
    A = np.array([tv.pose(R0.T @ b[:3, :3], k * R0.T @ (b[:3, 3] - c0)) for b in B]).astype(np.float32)
    A[0] = np.eye(4, dtype=np.float32)
    intrinsics = np.tile(np.array([718.2283, 729.6288, 336.0, 192.0], np.float32), (len(times), 1))
    return A, intrinsics, (R0, c0)


class ConverterTest(unittest.TestCase):
    def setUp(self):
        self.samples = source_samples()
        self.source = FakeSource(self.samples)
        self.A, self.K, (self.R0, self.c0) = pi3x_like(self.source, TIMES, k=4.6)

    def test_recovers_similarity_and_maps_target(self):
        doc = trajectory_doc(self.samples)
        poses, intrinsics, report, _ = tv.convert(doc, self.source, self.A, self.K, TIMES)
        self.assertAlmostEqual(report["alignment"]["piUnitsPerMetre"], 4.6, places=3)
        self.assertEqual(report["alignment"]["scaleMethod"], "camera paths")
        self.assertLess(report["consistency"]["rotationDegMax"], 1e-3)
        trajectory = tv.Trajectory(doc)
        for i in (10, 30, 48):
            p, R, _ = trajectory.at(TIMES[i])
            want = tv.pose(self.R0.T @ R @ tv.FLIP, 4.6 * self.R0.T @ (p - self.c0))
            np.testing.assert_allclose(poses[i], want, atol=2e-4)
        tv.validate_for_runner(poses, intrinsics, self.A, self.K)

    def test_follow_source_matches_global_when_consistent(self):
        doc = trajectory_doc(self.samples)
        g, *_ = tv.convert(doc, self.source, self.A, self.K, TIMES, alignment="global")
        f, *_ = tv.convert(doc, self.source, self.A, self.K, TIMES, alignment="follow-source")
        np.testing.assert_allclose(g, f, atol=2e-4)

    def test_axes_right_up_back(self):
        """Source camera with identity rotation: env +X (right) -> +X, env +Y (up) -> -Y, env +Z (back) -> -Z."""
        samples = [{"t": float(t), "sourceFrame": i, "rotation": [0, 0, 0, 1], "position": [0, 1.5, 0.5 * t]}
                   for i, t in enumerate(np.arange(60) / FPS)]
        source = FakeSource(samples)
        A, K, _ = pi3x_like(source, TIMES, k=2.0)
        doc = trajectory_doc(samples, offset=(1.0, 0.5, 0.25))
        for s in doc["samples"]:
            s["rotation"] = [0, 0, 0, 1]
        poses, *_ = tv.convert(doc, source, A, K, TIMES)
        moved = poses[-1][:3, 3] - (A[-1][:3, 3])          # target minus source camera at the last frame
        np.testing.assert_allclose(moved, [2.0 * 1.0, -2.0 * 0.5, -2.0 * 0.25], atol=1e-4)
        np.testing.assert_allclose(poses[-1][:3, :3], np.eye(3), atol=1e-6)

    def test_metres_per_tracker_unit(self):
        """Tracking positions in tracker units x 15.2 = metres; the scale is reported per metre."""
        samples = source_samples(metres_per_unit=15.2)
        source = FakeSource(samples, metres_per_unit=15.2)
        A, K, _ = pi3x_like(source, TIMES, k=0.3)
        doc = trajectory_doc([{**s, "position": [v * 15.2 for v in s["position"]]} for s in samples])
        _, _, report, _ = tv.convert(doc, source, A, K, TIMES)
        self.assertAlmostEqual(report["alignment"]["piUnitsPerMetre"], 0.3, places=4)

    def test_zoom_refused_unless_allowed(self):
        doc = trajectory_doc(self.samples, zoom_to=30.0)
        with self.assertRaisesRegex(ValueError, "zooms"):
            tv.convert(doc, self.source, self.A, self.K, TIMES)
        _, intrinsics, report, _ = tv.convert(doc, self.source, self.A, self.K, TIMES, allow_zoom=True)
        ratio = math.tan(math.radians(20)) / math.tan(math.radians(15))
        self.assertAlmostEqual(float(intrinsics[-1, 0] / self.K[-1, 0]), ratio, places=3)
        self.assertTrue(report["lens"]["zoomApplied"])

    def test_small_drift_held_large_refused(self):
        """Default policy: up to 2% image-size change the start lens is held (warning), beyond it the plan is refused."""
        f0 = 40.0
        small = f0 + 0.5           # tan ratio about 1.3%: held
        doc = trajectory_doc(self.samples, zoom_to=small)
        poses, intrinsics, report, _ = tv.convert(doc, self.source, self.A, self.K, TIMES)
        self.assertTrue(np.array_equal(intrinsics, self.K))
        tv.validate_for_runner(poses, intrinsics, self.A, self.K)
        self.assertEqual(report["lens"]["lensHeld"], "tolerance")
        self.assertLess(report["lens"]["plannedImageSizeChange"], 0.02)
        self.assertTrue(any("within the 2% tolerance" in w for w in report["warnings"]))
        free, _, _, _ = tv.convert(doc, self.source, self.A, self.K, TIMES, allow_zoom=True)
        self.assertTrue(np.allclose(poses, free))                       # the lens never moves the camera
        with self.assertRaisesRegex(ValueError, "more than the 1% tolerance"):
            tv.convert(doc, self.source, self.A, self.K, TIMES, lens_tolerance=0.01)
        big = trajectory_doc(self.samples, zoom_to=f0 + 2.0)            # about 5%: refused by default
        with self.assertRaisesRegex(ValueError, "--lock-lens .* --allow-zoom"):
            tv.convert(big, self.source, self.A, self.K, TIMES)
        exact = trajectory_doc(self.samples)
        _, _, report, _ = tv.convert(exact, self.source, self.A, self.K, TIMES)
        self.assertIsNone(report["lens"]["lensHeld"])                    # nothing to hold, no warning
        self.assertFalse(any("lens" in w and "held" in w for w in report["warnings"]))

    def test_lock_lens_holds_source_lens(self):
        doc = trajectory_doc(self.samples, zoom_to=30.0)
        poses, intrinsics, report, _ = tv.convert(doc, self.source, self.A, self.K, TIMES, lock_lens=True)
        self.assertTrue(np.array_equal(intrinsics, self.K))         # unchanged: the stock runner accepts it
        tv.validate_for_runner(poses, intrinsics, self.A, self.K)
        self.assertTrue(report["lens"]["lensLocked"])
        self.assertFalse(report["lens"]["zoomApplied"])
        self.assertGreater(report["lens"]["plannedFovYDegrees"][1] - report["lens"]["plannedFovYDegrees"][0], 1.0)
        self.assertTrue(any("lens locked" in w for w in report["warnings"]))
        # poses are the same as without the lock (the lens never moved the camera)
        free, _, _, _ = tv.convert(doc, self.source, self.A, self.K, TIMES, allow_zoom=True)
        self.assertTrue(np.allclose(poses, free))
        with self.assertRaisesRegex(ValueError, "contradict"):
            tv.convert(doc, self.source, self.A, self.K, TIMES, lock_lens=True, allow_zoom=True)

    def test_lens_warnings(self):
        """The real pianist case: ours fovY 15.7 deg (fy 1015.6 at 280 px), Pi3X's 29.6 deg (fy 729.6 at 384 px)."""
        self.source.fov = np.full(len(self.source.t), tv.fov_y({"fy": 1015.593, "imageSize": [518, 280]}))
        _, _, report, _ = tv.convert(trajectory_doc(self.samples, fov=15.70), self.source, self.A, self.K, TIMES)
        self.assertAlmostEqual(report["lens"]["reconFovYDegrees"], 29.47, places=1)
        self.assertTrue(any("Pi3X's lens estimate" in w for w in report["warnings"]))
        self.assertFalse(any("not the source lens" in w for w in report["warnings"]))
        _, _, report, _ = tv.convert(trajectory_doc(self.samples, fov=40.0), self.source, self.A, self.K, TIMES)
        self.assertTrue(any("not the source lens" in w for w in report["warnings"]))

    def test_unpinned_start_refused(self):
        doc = trajectory_doc(self.samples)
        doc["samples"][0]["position"][0] += 0.5
        with self.assertRaisesRegex(ValueError, "does not start on the source camera"):
            tv.convert(doc, self.source, self.A, self.K, TIMES)

    def test_static_camera_needs_another_scale(self):
        samples = [{**s, "position": [0, 1.6, 0], "rotation": [0, 0, 0, 1]} for s in self.samples]
        source = FakeSource(samples)
        A, K, _ = pi3x_like(source, TIMES, k=3.0)
        doc = trajectory_doc(samples)
        with self.assertRaisesRegex(ValueError, "no depth scale"):
            tv.convert(doc, source, A, K, TIMES)
        poses, _, report, _ = tv.convert(doc, source, A, K, TIMES, scale=3.0)
        self.assertEqual(report["alignment"]["scaleMethod"], "given")

    def test_command_line_writes_npz_and_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            scene = tmp / "video" / "synthetic"
            (scene / "source").mkdir(parents=True)
            (scene / "scene.json").write_text(json.dumps({"sceneId": "synthetic", "metersPerTrackerUnitApplied": 1}))
            (scene / "source" / "scene.tracking.json").write_text(json.dumps({"cameraTrajectory": {"samples": self.samples}}))
            trajectory = tmp / "trajectory.json"
            trajectory.write_text(json.dumps(trajectory_doc(self.samples)))
            recon = tmp / "recon_and_seg"
            recon.mkdir()
            np.savez(recon / "cameras.npz", cam_c2w=self.A, intrinsics=self.K)
            out = tmp / "out" / "cameras_tfc.npz"
            self.assertEqual(tv.main(["--scene-dir", str(scene), "--trajectory", str(trajectory), "--recon", str(recon),
                                      "--start", "0", "--fps", str(FPS), "--output", str(out),
                                      "--preview", str(tmp / "out" / "align.png")]), 0)
            with np.load(out) as data:
                tv.validate_for_runner(data["cam_c2w"], data["intrinsics"], self.A, self.K)
            report = json.loads(out.with_suffix(".json").read_text())
            self.assertEqual(report["kind"], "tfc-optimizer-camera-for-vista4d")
            self.assertEqual(len(report["clipTimesSeconds"]), tv.FRAMES)
            self.assertTrue((tmp / "out" / "align.png").is_file())


if __name__ == "__main__":
    unittest.main()
