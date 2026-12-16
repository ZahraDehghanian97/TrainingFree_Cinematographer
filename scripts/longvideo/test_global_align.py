"""python3 -m unittest discover -s scripts/longvideo -p "test_*.py"   (from the repo root)

global_align.py on a synthetic prepared folder whose windows carry known errors, built the way chained alignment
goes wrong: windows 1-3 are each off by a Sim(3) (scale 4-8%, ~1 degree, a small shift), blended through the
overlaps with his smootherstep, and their lens is 4% too long. Depth maps are rendered exactly from the true scene.
 1. the fit recovers each window's error and the one true focal length;
 2. the corrected cameras and target cameras match the truth, window 0 (the gauge) is untouched;
 3. frame pairs across windows agree again (diagnostics before vs after), the rebuilt map and the manifest are
    consistent (hashes, his static_map.npz keys and dtypes), and his folder is not modified.
"""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "scene"))
import diagnose_reconstruction as dr  # noqa: E402
import global_align as ga  # noqa: E402
import test_pi3_scene as scene  # noqa: E402

N, WINDOW, STRIDE = 48, 16, 12
ERRORS = [(0, 0, 0, 0, 0, 0, 0), (0.06, 0.010, -0.012, 0.004, 0.05, -0.02, 0.03),
          (-0.05, -0.008, 0.015, 0.0, -0.04, 0.03, 0.06), (0.08, 0.012, 0.005, -0.01, 0.06, 0.0, -0.05)]
LENS = 1.04


def windows():
    return [[min(s + j, N - 1) for j in range(WINDOW)] for s in range(0, N - WINDOW + STRIDE, STRIDE)]


def true_cameras():
    poses = np.repeat(np.eye(4)[None], N, axis=0)
    targets = poses.copy()
    for i in range(N):
        poses[i, :3, :3] = scene.yaw(-0.8 * i)
        poses[i, :3, 3] = [0.0, 0.0, -0.03 * i]
        targets[i, :3, :3] = scene.yaw(-0.8 * i - 12.0)
        targets[i, :3, 3] = poses[i, :3, 3] + [0.2, 0.0, 0.0]
    return poses, targets


def correction(W):
    """The per-frame correction the tool should find (window parameters blended like the model does)."""
    p = W @ np.asarray(ERRORS, float)
    return np.exp(p[:, 0]), ga.rotvec_to_matrix(p[:, 1:4]), p[:, 4:7]


def distort(poses, s, R, t):
    """Recorded = correction^-1 applied to the truth: R^T (c - t) / s, rotation R^T Rc."""
    out = poses.copy()
    out[:, :3, :3] = np.transpose(R, (0, 2, 1)) @ poses[:, :3, :3]
    out[:, :3, 3] = np.einsum("nji,nj->ni", R, poses[:, :3, 3] - t) / s[:, None]
    return out


def make_prepared(folder: Path, *, broken=True, disparity=None, noise=0.0):
    import cv2
    recon = folder / "global_reconstruction"
    (recon / "depths").mkdir(parents=True)
    (recon / "dynamic_mask").mkdir()
    poses, targets = true_cameras()
    W = ga.window_weights(windows(), N)
    s, R, t = correction(W) if broken else (np.ones(N), np.repeat(np.eye(3)[None], N, 0), np.zeros((N, 3)))
    rng = np.random.default_rng(1)
    writer = cv2.VideoWriter(str(recon / "video.mp4"), cv2.VideoWriter_fourcc(*"mp4v"), 24, (scene.W, scene.H))
    frame = None
    for i in range(N):
        depth, person = scene.render(poses[i], 3.0 - 0.02 * i)
        recorded = depth / s[i]
        if disparity is not None:                               # z_true / s = z / (1 + beta z)  =>  z = ... / (1 - beta ...)
            beta = float(W[i] @ np.asarray(disparity))
            recorded = np.where(depth > 0, recorded / (1 - beta * recorded), 0)
        if noise:                                               # smooth per-frame depth error, like a depth network's
            a, b, c = rng.normal(0, 1, 3) / np.sqrt(3)
            u, v = np.meshgrid(np.linspace(-1, 1, scene.W), np.linspace(-1, 1, scene.H))
            recorded = recorded * (1 + noise * (a + b * u + c * v))
        np.save(recon / "depths" / f"{i:05d}.npy", recorded.astype(np.float32))
        cv2.imwrite(str(recon / "dynamic_mask" / f"{i:05d}.png"), person.astype(np.uint8) * 255)
        if i != 5:                                               # frame 5 repeats frame 4
            frame = rng.integers(0, 255, (scene.H, scene.W, 3), dtype=np.uint8)
        writer.write(frame)
    writer.release()
    intrinsics = np.tile([scene.F, scene.F, scene.W / 2, scene.H / 2], (N, 1)).astype(np.float64)
    if broken:
        intrinsics[:, :2] *= (1 + (LENS - 1) * (1 - W[:, 0]))[:, None]
    np.savez(recon / "cameras.npz", cam_c2w=distort(poses, s, R, t).astype(np.float32), intrinsics=intrinsics.astype(np.float32))
    np.savez(folder / "cameras_global.npz", cam_c2w=distort(targets, s, R, t).astype(np.float32),
             intrinsics=np.tile([scene.F, scene.F, scene.W / 2, scene.H / 2], (N, 1)).astype(np.float32))
    np.savez(folder / "static_map.npz", points=np.zeros((10, 3), np.float32), origin_frame=np.zeros(10, np.int32))
    manifest = {"kind": "synthetic", "num_frames": N,
                "windows": [{"index": k, "frame_indices": w} for k, w in enumerate(windows())],
                "static_map_report": {"voxel_size_world": 0.01}, "alignment": [],
                "subject_centers_world": distort(np.repeat(np.eye(4)[None], N, 0) + 0, s, R, t)[:, :3, 3].tolist()}
    (folder / "manifest.json").write_text(json.dumps(manifest))
    return poses, targets


class GlobalAlignTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.true_poses, cls.true_targets = make_prepared(cls.tmp / "prepared")
        cls.before = {p: (cls.tmp / "prepared" / p).stat().st_mtime_ns
                      for p in ("manifest.json", "static_map.npz", "cameras_global.npz")}
        cls.report = ga.run(cls.tmp / "prepared", cls.tmp / "aligned", sample_stride=4, map_stride=2, verify_stride=4,
                            max_points=20000, diagnose=True, log=lambda *a: None)
        cls.diag_before = dr.run(cls.tmp / "prepared", cls.tmp / "diag_before", stride=6, plots=False)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def test_weights_reproduce_the_hand_off(self):
        W = ga.window_weights(windows(), N)
        np.testing.assert_allclose(W.sum(axis=1), 1.0)
        self.assertEqual(W[0, 0], 1.0)
        np.testing.assert_allclose(W[12:16, 1], ga.smootherstep(4))            # window 1 fades in over the overlap
        self.assertEqual(W[20, 1], 1.0)
        self.assertEqual(W[47, 3], 1.0)

    def test_smoothed_acceleration_sees_bumps_not_steady_motion(self):
        frames = [f for f in range(60) if f not in (5, 21, 22, 40)]            # repeated frames left out
        G = ga.smoother(frames)
        times = G @ np.asarray(frames, float)
        steady = np.outer(frames, [0.03, 0.0, -0.01])
        np.testing.assert_allclose(ga.acceleration(G @ steady, times), 0, atol=1e-12)
        bump = steady.copy()
        bump[:, 0] += 0.2 * ga.smootherstep(len(frames))                      # a 0.2 slide spread over the clip
        local = steady.copy()
        local[:, 0] += 0.2 * np.clip((np.asarray(frames) - 25) / 17, 0, 1)    # the same slide over 17 frames
        self.assertGreater(np.abs(ga.acceleration(G @ local, times)).max(),
                           3 * np.abs(ga.acceleration(G @ bump, times)).max())

    def test_pivots_keep_a_scale_change_from_moving_the_camera(self):
        """Two windows 10% apart in scale, the camera 20 units from the origin: blended about the origin the camera
        would slide ~2 units through the overlap; about each window's own pivot only its local travel scales."""
        n = 48
        poses = np.repeat(np.eye(4)[None], n, axis=0)
        poses[:, 0, 3] = 20.0 + 0.03 * np.arange(n)
        data = {"n": n, "windows": windows(), "depths": np.full((n, 4, 4), 5.0, np.float32), "poses": poses,
                "intrinsics": np.tile([100.0, 100.0, 2.0, 2.0], (n, 1))}
        model = ga.Model(data, disparity=False)
        x = np.zeros(model.size)
        x[7 * 1] = np.log(1.1)                                                  # window 2 scale (windows 1..3 in x)
        m = model.frames(x, poses)[1]
        speed = np.linalg.norm(np.diff(m, axis=0), axis=1)
        self.assertLess(speed.max() / 0.03, 1.5)                               # about the origin: x30 or more
        np.testing.assert_allclose(m[:12], poses[:12, :3, 3])                   # window 0 untouched

    def test_recovers_window_errors_and_one_lens(self):
        for k, w in enumerate(self.report["windows"]):
            self.assertAlmostEqual(w["scale"], np.exp(ERRORS[k][0]), delta=0.01, msg=f"window {k}")
            self.assertAlmostEqual(w["focal"], scene.F, delta=0.01 * scene.F)
        self.assertGreater(self.report["sampledPairAgreement"]["aligned"]["agree"], 0.9)
        self.assertLess(self.report["sampledPairAgreement"]["identity"]["agree"], 0.6)

    def test_cameras_match_the_truth(self):
        with np.load(self.tmp / "aligned" / "global_reconstruction" / "cameras.npz") as data:
            poses, k = data["cam_c2w"], data["intrinsics"]
        error = np.linalg.norm(poses[:, :3, 3] - self.true_poses[:, :3, 3], axis=1)
        self.assertLess(error.max(), 0.03)                                       # depth ~3-6 units
        np.testing.assert_allclose(poses[0], self.true_poses[0], atol=1e-5)     # gauge
        self.assertAlmostEqual(float(np.ptp(k[:, 1])), 0.0, places=3)           # one lens
        with np.load(self.tmp / "aligned" / "cameras_global.npz") as data:
            targets = data["cam_c2w"]
        self.assertLess(np.linalg.norm(targets[:, :3, 3] - self.true_targets[:, :3, 3], axis=1).max(), 0.03)
        centres = np.asarray(json.loads((self.tmp / "aligned" / "manifest.json").read_text())["subject_centers_world"])
        self.assertLess(np.abs(centres).max(), 0.03)                           # the truth is the origin

    def test_frames_agree_again(self):
        after = json.loads((self.tmp / "aligned" / "diagnostics" / "report.json").read_text())
        b = self.diag_before["A_consistency"]["summary"]["differentWindows"]["agreeMedian"]
        a = after["A_consistency"]["summary"]["differentWindows"]["agreeMedian"]
        self.assertLess(b, 0.6)
        self.assertGreater(a, 0.9)
        self.assertLess(after["D_seams"]["focalRangeRelative"], 1e-5)

    def test_outputs_are_consistent(self):
        out = self.tmp / "aligned"
        manifest = json.loads((out / "manifest.json").read_text())
        self.assertEqual(ga.sha256(manifest["static_map"]), manifest["static_map_sha256"])
        self.assertEqual(ga.sha256(manifest["global_camera"]), manifest["global_camera_sha256"])
        recon = Path(manifest["global_reconstruction"])
        for name, expected in manifest["global_reconstruction_sha256"].items():
            self.assertEqual(ga.sha256(recon / name), expected)
        for entry in manifest["windows"]:
            self.assertEqual(ga.sha256(entry["camera_path"]), entry["camera_sha256"])
            self.assertTrue(entry["camera_path"].startswith(str(out.resolve())))
        with np.load(out / "static_map.npz") as data:
            self.assertEqual(sorted(data.files), ["colors", "confidence", "origin_frame", "points"])
            self.assertEqual((data["points"].dtype, data["colors"].dtype, data["origin_frame"].dtype),
                             (np.float32, np.uint8, np.int32))
            self.assertLessEqual(len(data["points"]), 20000)
        depth = np.load(recon / "depths" / "00030.npy")
        truth, _ = scene.render(self.true_poses[30], 3.0 - 0.02 * 30)
        ok = truth > 0
        np.testing.assert_allclose(depth[ok], truth[ok], rtol=0.02)            # depths back at the true scale
        self.assertEqual(self.report["duplicates"]["frames"], [5])
        after = {p: (self.tmp / "prepared" / p).stat().st_mtime_ns for p in self.before}
        self.assertEqual(after, self.before)                                    # his folder untouched

    def test_seams_skip_repeated_frames(self):
        after = json.loads((self.tmp / "aligned" / "diagnostics" / "report.json").read_text())
        series = after["D_seams"]["series"]
        self.assertEqual(series["duplicateFrames"], [5])
        self.assertIsNone(series["cameraStep"][5]) if series["cameraStep"][5] is None else \
            self.assertTrue(np.isnan(series["cameraStep"][5]))
        self.assertAlmostEqual(series["cameraStep"][6], series["cameraStep"][7], delta=0.01)   # per frame of time

    def test_cap_thins_evenly_at_the_same_voxel(self):
        data = dr.load_prepared(self.tmp / "aligned")
        _, full = ga.build_map(data, map_stride=4, verify_stride=8, max_points=10 ** 7, voxel=0.01, log=lambda *a: None)
        thin, capped = ga.build_map(data, map_stride=4, verify_stride=8, max_points=3000, voxel=0.01, log=lambda *a: None)
        self.assertEqual(len(thin["points"]), 3000)
        self.assertEqual(capped["voxel_size_world"], 0.01)
        self.assertEqual(capped["unique_voxels_before_cap"], full["points"])

    def test_pixel_error_in_the_target_view(self):
        before = self.diag_before["A_consistency"]["summary"]["targetPixelError"]
        after = json.loads((self.tmp / "aligned" / "diagnostics" / "report.json").read_text())
        after = after["A_consistency"]["summary"]["targetPixelError"]
        for gap in after:
            self.assertLess(after[gap]["median"], 0.05, gap)                   # consistent: no visible error
            self.assertGreater(before[gap]["median"], 5 * after[gap]["median"] + 0.05, gap)
            self.assertGreater(after[gap]["within1px"], 0.95, gap)

    def test_refuses_unsafe_output_folders(self):
        with self.assertRaisesRegex(ValueError, "outside the prepared folder"):
            ga.run(self.tmp / "prepared", self.tmp / "prepared" / "x", diagnose=False, log=lambda *a: None)
        other = self.tmp / "someone_else"
        other.mkdir()
        (other / "keep.txt").write_text("x")
        with self.assertRaisesRegex(ValueError, "not an earlier global_align output"):
            ga.run(self.tmp / "prepared", other, overwrite=True, diagnose=False, log=lambda *a: None)
        self.assertTrue((other / "keep.txt").is_file())


DISP = [0.0, 0.03, -0.04, 0.05]          # inverse-depth shift per window, in 1 / scene unit


class DepthModelTest(unittest.TestCase):
    """Windows whose depth is also wrong in an inverse-depth way (near and far rescale differently)."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.true_poses, _ = make_prepared(cls.tmp / "prepared", disparity=DISP)
        cls.plain = ga.run(cls.tmp / "prepared", cls.tmp / "plain", disparity=False, sample_stride=4, map_stride=4, verify_stride=8,
                           max_points=5000, diagnose=False, log=lambda *a: None)
        cls.fitted = ga.run(cls.tmp / "prepared", cls.tmp / "disp", disparity=True, sample_stride=4, map_stride=4,
                            verify_stride=8, max_points=5000, diagnose=False, log=lambda *a: None)
        cls.knots = ga.run(cls.tmp / "prepared", cls.tmp / "knots", disparity=True, depth_knots=5, sample_stride=4,
                           map_stride=4, verify_stride=8, max_points=5000, diagnose=False, log=lambda *a: None)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def test_the_shift_removes_what_sim3_and_lens_cannot(self):
        error = lambda report: [b["medianAbs"] for b in report["sampledPairAgreement"]["aligned"]["breakdown"]["bySourceDepth"]]
        plain, fitted = error(self.plain), error(self.fitted)
        self.assertGreater(max(plain), 0.003)                                   # Sim(3) + lens leave it behind
        self.assertLess(max(fitted), 0.001)
        self.assertGreater(self.fitted["sampledPairAgreement"]["aligned"]["agree"],
                           self.plain["sampledPairAgreement"]["aligned"]["agree"])

    def test_recovers_the_shift(self):
        data = dr.load_prepared(self.tmp / "prepared")
        unit = float(np.median(data["depths"][data["depths"] > 0]))
        for k, w in enumerate(self.fitted["windows"]):
            self.assertAlmostEqual(w["inverseDepthShift"] / unit, DISP[k], delta=0.006, msg=f"window {k}")
            self.assertAlmostEqual(w["scale"], np.exp(ERRORS[k][0]), delta=0.015, msg=f"window {k}")
        depth = np.load(self.tmp / "disp" / "global_reconstruction" / "depths" / "00030.npy")
        truth, _ = scene.render(self.true_poses[30], 3.0 - 0.02 * 30)
        ok = truth > 0
        np.testing.assert_allclose(depth[ok], truth[ok], rtol=0.03)

    def test_knots_stay_near_one_when_nothing_drifts(self):
        scales = [k["depthScale"] for k in self.knots["depthKnots"]]
        self.assertEqual(len(scales), 5)
        self.assertLess(max(abs(v - 1) for v in scales), 0.02)
        self.assertGreater(self.knots["sampledPairAgreement"]["aligned"]["agree"], 0.95)


def surface_error(points):
    """Distance of map points to the true static surfaces (floor y = 1, wall z = 6)."""
    return np.minimum(np.abs(points[:, 1] - scene.FLOOR_Y), np.abs(points[:, 2] - scene.WALL_Z))


class AveragingTest(unittest.TestCase):
    """Each frame's depth carries a smooth 3% error of its own; averaging the views of each point should beat
    keeping one observation."""

    def test_averaging_brings_the_map_closer_to_the_true_surfaces(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            make_prepared(tmp / "prepared", broken=False, noise=0.03)
            data = dr.load_prepared(tmp / "prepared")
            kw = dict(map_stride=2, verify_stride=2, max_points=10 ** 7, voxel=0.01, log=lambda *a: None)
            single, _ = ga.build_map(data, refine=False, **kw)
            averaged, report = ga.build_map(data, refine=True, **kw)
            e1, e2 = np.median(surface_error(single["points"])), np.median(surface_error(averaged["points"]))
            self.assertLess(e2, 0.7 * e1)
            self.assertGreater(report["averaging"]["median_views_averaged"], 5)
        finally:
            shutil.rmtree(tmp)


if __name__ == "__main__":
    unittest.main()
