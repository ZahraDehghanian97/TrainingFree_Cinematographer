"""python3 -m unittest discover -s scripts/longvideo -p "test_*.py"   (from the repo root)

merge_windows.py on synthetic RAW windows: four 16-frame windows (stride 12, so every neighbouring pair shares 4
frames), each its own reconstruction of one true scene, off by a Sim(3) of its own (scale 4-8%, ~1 degree, a shift)
and windows 1-3 with a 4% longer lens. Unlike the merged input of global_align.py, the overlap frames exist twice.
 1. the fit recovers each window's scale and rotation and the one true focal length;
 2. the two windows' copies of every overlap frame end up in the same place (they start ~0.1 units apart);
 3. after blending, the cameras match the truth everywhere, including through the overlaps: no speed bump;
 4. the output is a prepared folder the diagnostics read, and the input folders are untouched.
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
import global_align as ga  # noqa: E402
import merge_windows as mw  # noqa: E402
import test_global_align as tga  # noqa: E402
import test_pi3_scene as scene  # noqa: E402

N = tga.N


def make_run(root: Path):
    """<root>/raw/window_*/recon_and_seg (each window in its own erroneous world) and <root>/preprocessed."""
    import cv2
    poses, targets = tga.true_cameras()
    prepared = root / "preprocessed"
    recon = prepared / "global_reconstruction"
    (recon / "depths").mkdir(parents=True)
    (recon / "dynamic_mask").mkdir()
    rng = np.random.default_rng(3)
    writer = cv2.VideoWriter(str(recon / "video.mp4"), cv2.VideoWriter_fourcc(*"mp4v"), 24, (scene.W, scene.H))
    truth_depth, person = [], []
    for i in range(N):
        d, p = scene.render(poses[i], 3.0 - 0.02 * i)
        truth_depth.append(d)
        person.append(p)
        np.save(recon / "depths" / f"{i:05d}.npy", d.astype(np.float32))
        cv2.imwrite(str(recon / "dynamic_mask" / f"{i:05d}.png"), p.astype(np.uint8) * 255)
        writer.write(rng.integers(0, 255, (scene.H, scene.W, 3), dtype=np.uint8))
    writer.release()
    k_true = np.tile([scene.F, scene.F, scene.W / 2, scene.H / 2], (N, 1))
    np.savez(recon / "cameras.npz", cam_c2w=poses.astype(np.float32), intrinsics=k_true.astype(np.float32))
    np.savez(prepared / "cameras_global.npz", cam_c2w=targets.astype(np.float32), intrinsics=k_true.astype(np.float32))
    np.savez(prepared / "static_map.npz", points=np.zeros((10, 3), np.float32))
    entries, alignment = [], []
    gauge_rng = np.random.default_rng(11)
    for k, frames in enumerate(tga.windows()):
        frames_u = list(dict.fromkeys(frames))
        e = np.asarray(tga.ERRORS[k], float)
        s, R, t = np.exp(e[0]), ga.rotvec_to_matrix(e[1:4][None])[0], e[4:7]
        folder = root / "raw" / f"window_{k:03d}" / "recon_and_seg"
        (folder / "depths").mkdir(parents=True)
        (folder / "dynamic_mask").mkdir()
        # Each raw window is its own Pi3X run in its own world: an arbitrary gauge G_k (scale, ~20 deg, metres),
        # which his alignment (the manifest's) undoes exactly; what is left is the planted error, as in global_align.
        gs = 1.0 if k == 0 else float(np.exp(gauge_rng.uniform(-0.4, 0.4)))
        gR = np.eye(3) if k == 0 else ga.rotvec_to_matrix(gauge_rng.normal(0, 0.2, 3)[None])[0]
        gt = np.zeros(3) if k == 0 else gauge_rng.normal(0, 2.0, 3)
        alignment.append({"index": k, "scale": gs, "rotation": gR.tolist(), "translation": gt.tolist()})
        c2w = np.repeat(np.eye(4)[None], len(frames), axis=0)
        for j, f in enumerate(frames):
            rot = R.T @ poses[f, :3, :3]                                        # recorded = correction^-1 (truth)
            pos = R.T @ (poses[f, :3, 3] - t) / s
            c2w[j, :3, :3] = gR.T @ rot                                         # raw = G_k^-1 (recorded)
            c2w[j, :3, 3] = gR.T @ (pos - gt) / gs
            np.save(folder / "depths" / f"{j:05d}.npy", (truth_depth[f] / s / gs).astype(np.float32))
            cv2.imwrite(str(folder / "dynamic_mask" / f"{j:05d}.png"), person[f].astype(np.uint8) * 255)
        lens = np.tile([scene.F, scene.F, scene.W / 2, scene.H / 2], (len(frames), 1))
        if k:
            lens[:, :2] *= tga.LENS
        np.savez(folder / "cameras.npz", cam_c2w=c2w.astype(np.float32), intrinsics=lens.astype(np.float32))
        entries.append({"index": k, "frame_indices": frames, "reconstruction": str(folder)})
    (prepared / "manifest.json").write_text(json.dumps({
        "kind": "synthetic", "num_frames": N, "fps": 24, "windows": entries,
        "static_map_report": {"voxel_size_world": 0.01}, "alignment": alignment,
        "orbit": {"degrees": 90, "direction": "right"}}))
    return prepared, poses


class MergeWindowsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.prepared, cls.truth = make_run(cls.tmp / "run")
        cls.stamp = {p: p.stat().st_mtime_ns for p in (cls.tmp / "run").rglob("*") if p.is_file()}
        cls.report = mw.run(cls.prepared, cls.tmp / "merged", tools_dir=None, sample_stride=4, per_frame=200,
                            map_stride=2, verify_stride=4, max_points=20000, log=lambda *a: None)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def test_overlap_pairs_are_the_same_source_frames(self):
        data = mw.load_windows(self.prepared)
        a, b = mw.overlap_pairs(data)
        self.assertEqual(len(a), 3 * 4)                                         # 3 joins x 4 shared frames
        np.testing.assert_array_equal(data["frame_of"][a], data["frame_of"][b])
        np.testing.assert_array_equal(data["window_of"][b] - data["window_of"][a], 1)

    def test_recovers_each_window_and_one_lens(self):
        """The full correction of raw window k is error_k after gauge_k (what his alignment undoes)."""
        gauges = json.loads((self.prepared / "manifest.json").read_text())["alignment"]
        for k, w in enumerate(self.report["windows"]):
            e = np.asarray(tga.ERRORS[k], float)
            g = gauges[k]
            R = ga.rotvec_to_matrix(e[1:4][None])[0] @ np.asarray(g["rotation"])
            self.assertAlmostEqual(w["scale"], np.exp(e[0]) * g["scale"], delta=0.01 * g["scale"], msg=f"window {k}")
            self.assertAlmostEqual(w["rotationDeg"], np.degrees(np.linalg.norm(mw.rotation_log(R[None])[0])), delta=0.15)
            self.assertAlmostEqual(w["focal"], scene.F, delta=0.01 * scene.F)

    def test_needs_his_alignment_to_start(self):
        data = mw.load_windows(self.prepared)
        model = ga.Model(data, disparity=True)
        data["manifest"]["alignment"] = []
        with self.assertRaisesRegex(ValueError, "alignment"):
            mw.initial_guess(data, model)

    def test_overlap_copies_agree(self):
        before, after = self.report["check"]["overlapCopiesBefore"], self.report["check"]["overlapCopiesAfter"]
        self.assertGreater(before["positionMedian"], 0.03)
        self.assertLess(after["positionMedian"], 0.005)
        self.assertLess(after["rotationMedianDeg"], 0.05)

    def test_blended_cameras_match_the_truth_without_bumps(self):
        with np.load(self.tmp / "merged" / "global_reconstruction" / "cameras.npz") as data:
            poses = data["cam_c2w"]
        error = np.linalg.norm(poses[:, :3, 3] - self.truth[:, :3, 3], axis=1)
        self.assertLess(error.max(), 0.02)
        speed = np.linalg.norm(np.diff(poses[:, :3, 3], axis=0), axis=1)
        self.assertLess(speed.max() / np.median(speed), 1.15)                  # the true camera moves steadily
        depth = np.load(self.tmp / "merged" / "global_reconstruction" / "depths" / "00014.npy")   # an overlap frame
        truth, _ = scene.render(self.truth[14], 3.0 - 0.02 * 14)
        ok = truth > 0
        np.testing.assert_allclose(depth[ok], truth[ok], rtol=0.02)

    def test_output_reads_as_a_prepared_folder(self):
        out = self.tmp / "merged"
        manifest = json.loads((out / "manifest.json").read_text())
        self.assertEqual(manifest["merge_windows"]["kind"], "tfc-merge-windows-v1")
        self.assertEqual(ga.sha256(manifest["static_map"]), manifest["static_map_sha256"])
        diag = json.loads((out / "diagnostics" / "report.json").read_text())
        self.assertGreater(diag["A_consistency"]["summary"]["differentWindows"]["agreeMedian"], 0.9)
        self.assertIn("orbit not rebuilt (his tools not available): target cameras = source cameras",
                      manifest["merge_windows"]["notes"])
        after = {p: p.stat().st_mtime_ns for p in (self.tmp / "run").rglob("*") if p.is_file()}
        self.assertEqual(after, self.stamp)                                     # his folders untouched


class RepeatsAndPersonTest(unittest.TestCase):
    def test_repeat_groups_find_runs_of_identical_frames(self):
        rng = np.random.default_rng(0)
        video = rng.integers(0, 255, (12, 8, 8, 3), dtype=np.uint8)
        video[3] = video[2]
        video[7] = video[6]
        video[8] = video[6]
        self.assertEqual(mw.repeat_groups(video), [[2, 3], [6, 7, 8]])

    def test_identical_frames_get_one_geometry(self):
        n, H, W = 6, 4, 5
        depths = np.full((n, H, W), 4.0, np.float32)
        depths[3] = 4.4                                   # the repeated frame came out 10% farther
        depths[3, 0, 0] = 0.0                             # an invalid pixel keeps the valid estimate
        poses = np.repeat(np.eye(4)[None], n, axis=0)
        poses[3, 0, 3] = 0.2
        poses[3, :3, :3] = ga.rotvec_to_matrix(np.array([[0, 0.02, 0]]))[0]
        intr = np.tile([800.0, 800.0, 2.0, 2.0], (n, 1))
        dynamic = np.zeros((n, H, W), bool)
        dynamic[3, 1, 1] = True
        self.assertEqual(mw.unify_repeats(depths, poses, intr, dynamic, [[2, 3]]), 1)
        np.testing.assert_allclose(depths[2], depths[3])
        self.assertAlmostEqual(float(depths[2, 1, 2]), float(np.sqrt(4.0 * 4.4)), places=4)   # log-mean
        self.assertAlmostEqual(float(depths[3, 0, 0]), 4.0, places=5)
        np.testing.assert_allclose(poses[2], poses[3])
        self.assertAlmostEqual(poses[2, 0, 3], 0.1)
        self.assertAlmostEqual(np.degrees(np.linalg.norm(mw.rotation_log(poses[2:3, :3, :3])[0])),
                               np.degrees(0.01), places=4)
        np.testing.assert_array_equal(dynamic[3], dynamic[2])

    @staticmethod
    def frames_with_people(columns):
        """Frames of 60x120 px, depth 2, people as 24x20 px blocks whose left edges per frame are given."""
        n = len(columns)
        depths = np.full((n, 60, 120), 2.0, np.float32)
        dynamic = np.zeros((n, 60, 120), bool)
        for g, cols in enumerate(columns):
            for c in cols:
                dynamic[g, 20:44, c:c + 20] = True
        poses = np.repeat(np.eye(4)[None], n, axis=0)
        intr = np.tile([50.0, 50.0, 60.0, 30.0], (n, 1))
        return poses, depths, intr, dynamic

    def test_one_person_lands_between_his_real_positions(self):
        # he walks right 4 px a frame; frame 3 repeats 2, frames 5 and 6 repeat 4 (the picture did not change)
        cols = [[10], [14], [18], [18], [26], [26], [26], [38]]
        poses, depths, intr, dynamic = self.frames_with_people(cols)
        shifted, moved, skipped = mw.interpolate_repeats(poses, depths, intr, dynamic, [[2, 3], [4, 5, 6]])
        self.assertEqual((len(moved), skipped), (3, {}))
        px = 2.0 / 50.0                                   # one pixel at depth 2 with f = 50, in world units
        self.assertAlmostEqual(shifted[3, 0, 3], 4 * px, places=6)    # halfway from 18 to 26
        self.assertAlmostEqual(shifted[5, 0, 3], 4 * px, places=6)    # a third of the way from 26 to 38
        self.assertAlmostEqual(shifted[6, 0, 3], 8 * px, places=6)
        np.testing.assert_array_equal(shifted[[0, 1, 2, 4, 7]], poses[[0, 1, 2, 4, 7]])
        np.testing.assert_array_equal(poses[3], np.eye(4))           # the input is not changed

    def test_people_moving_alike_are_moved_together(self):
        cols = [[10, 60], [10, 60], [18, 68]]                        # both step 8 px right
        poses, depths, intr, dynamic = self.frames_with_people(cols)
        shifted, moved, skipped = mw.interpolate_repeats(poses, depths, intr, dynamic, [[0, 1]])
        self.assertEqual((len(moved), skipped), (1, {}))
        self.assertAlmostEqual(shifted[1, 0, 3], 4 * 2.0 / 50.0, places=6)

    def test_a_small_detached_part_is_not_another_person(self):
        cols = [[10], [10], [18]]
        poses, depths, intr, dynamic = self.frames_with_people(cols)
        dynamic[2, 50:56, 100:104] = True                 # a 24 px fragment of the mask in the later frame
        shifted, moved, skipped = mw.interpolate_repeats(poses, depths, intr, dynamic, [[0, 1]])
        self.assertEqual((len(moved), skipped), (1, {}))

    def test_frames_are_left_as_is_when_one_shift_cannot_be_right(self):
        cases = {"people move differently": [[10, 60], [10, 60], [18, 52]],          # they walk apart
                 "people appear, leave or cannot be paired": [[10], [10], [14, 80]],  # someone enters
                 "no person": [[], [], []]}
        for reason, cols in cases.items():
            poses, depths, intr, dynamic = self.frames_with_people(cols)
            shifted, moved, skipped = mw.interpolate_repeats(poses, depths, intr, dynamic, [[0, 1]])
            self.assertEqual((moved, skipped), ([], {reason: 1}), reason)
            np.testing.assert_array_equal(shifted, poses)

    def test_person_distance_is_steadied_and_only_the_person_changes(self):
        n, H, W = 40, 48, 48
        rng = np.random.default_rng(1)
        true = 3.0 - 0.02 * np.arange(n)                  # he walks steadily toward the camera
        noisy = true * (1 + rng.normal(0, 0.03, n))      # 3% per-frame distance flicker
        depths = np.full((n, H, W), 9.0, np.float32)     # the street behind him
        dynamic = np.zeros((n, H, W), bool)
        dynamic[:, 4:44, 14:34] = True
        for g in range(n):
            depths[g][dynamic[g]] = noisy[g]
        report = mw.steady_person_depth(depths, dynamic, [])
        after = np.array([np.median(depths[g][dynamic[g]]) for g in range(n)])
        self.assertLess(np.std(np.log(after / true)), 0.5 * np.std(np.log(noisy / true)))
        np.testing.assert_allclose(depths[:, 0, 0], 9.0)  # background untouched
        self.assertGreater(report["personDistanceJitterMedian"], 0.01)


if __name__ == "__main__":
    unittest.main()
