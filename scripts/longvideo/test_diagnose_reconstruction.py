"""python3 -m unittest discover -s scripts/longvideo -p "test_*.py"   (from the repo root)

diagnose_reconstruction.py on a synthetic prepared folder in Morteza's layout (manifest.json, global_reconstruction/,
static_map.npz, cameras_global.npz), rendered exactly from pi3_scene's analytic test scene (floor, wall, a person):
 1. a clean reconstruction: frames agree with each other everywhere, no free-space conflicts;
 2. the camera pans, so a target camera turned further sees wall that only LATER source frames saw: the full map
    covers more than the causal one (non-causal gain > 0), and a map built only from the first half loses coverage;
 3. a reconstruction whose last two windows have a depth-scale error (as a badly aligned window) and a focal jump:
    agreement drops across windows but not within them, and the seam shows inside the overlap where it switches.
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
import test_pi3_scene as scene  # noqa: E402

N, WINDOW, STRIDE = 48, 16, 12


def make_prepared(folder: Path, *, broken=False):
    import cv2
    recon = folder / "global_reconstruction"
    (recon / "depths").mkdir(parents=True)
    (recon / "dynamic_mask").mkdir()
    poses = np.repeat(np.eye(4)[None], N, axis=0)
    targets = poses.copy()
    for i in range(N):
        poses[i, :3, :3] = scene.yaw(-0.8 * i)                 # pans left: new wall comes into view
        poses[i, :3, 3] = [0.0, 0.0, -0.03 * i]
        targets[i, :3, :3] = scene.yaw(-0.8 * i - 12.0)        # the target looks further left than the source
        targets[i, :3, 3] = poses[i, :3, 3]
    intrinsics = np.tile([scene.F, scene.F, scene.W / 2, scene.H / 2], (N, 1)).astype(np.float64)
    for i in range(N):
        depth, person = scene.render(poses[i], 3.0 - 0.02 * i)
        if broken and i >= 28:
            depth = depth * 1.10                                # windows 2 and 3 are 10% off in scale
        np.save(recon / "depths" / f"{i:05d}.npy", depth)
        cv2.imwrite(str(recon / "dynamic_mask" / f"{i:05d}.png"), person.astype(np.uint8) * 255)
    if broken:
        intrinsics[28:, :2] *= 1.05                             # and their lens disagrees
    np.savez(recon / "cameras.npz", cam_c2w=poses.astype(np.float32), intrinsics=intrinsics.astype(np.float32))
    np.savez(folder / "cameras_global.npz", cam_c2w=targets.astype(np.float32), intrinsics=intrinsics.astype(np.float32))
    windows = [{"index": k, "frame_indices": [min(s + j, N - 1) for j in range(WINDOW)]}
               for k, s in enumerate(range(0, N - WINDOW + STRIDE, STRIDE))]
    manifest = {"kind": "synthetic", "num_frames": N, "windows": windows,
                "static_map_report": {"voxel_size_world": 0.01}, "alignment": []}
    (folder / "manifest.json").write_text(json.dumps(manifest))
    return poses


def write_half_map(folder: Path):
    """A 'current' static map from the first half only, every 6th frame: what a causal, capped map keeps."""
    np.savez(folder / "static_map.npz", points=np.zeros((1, 3), np.float32))   # placeholder so loading succeeds
    data = dr.load_prepared(folder)
    points, origin = [], []
    for i in range(0, N // 2, 6):
        world = dr.frame_points(data, i, step=2)
        points.append(world)
        origin.append(np.full(len(world), i))
    np.savez(folder / "static_map.npz", points=np.concatenate(points).astype(np.float32),
             origin_frame=np.concatenate(origin).astype(np.int32))


class DiagnoseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        for name, broken in (("clean", False), ("broken", True)):
            make_prepared(cls.tmp / name, broken=broken)
            write_half_map(cls.tmp / name)
        cls.clean = dr.run(cls.tmp / "clean", cls.tmp / "out_clean", stride=6)
        cls.broken = dr.run(cls.tmp / "broken", cls.tmp / "out_broken", stride=6, plots=False)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def test_clean_reconstruction_is_consistent(self):
        summary = self.clean["A_consistency"]["summary"]
        for key in ("sameWindow", "differentWindows"):
            self.assertGreater(summary[key]["agreeMedian"], 0.95, key)
            self.assertLess(summary[key]["frontConflictMedian"], 0.01, key)
        self.assertEqual(self.clean["joins"], [12, 24, 36])
        self.assertLess(self.clean["D_seams"]["focalRangeRelative"], 1e-6)

    def test_non_causal_gain_and_cap_loss(self):
        cover = self.clean["C_targetCoverage"]
        for full, causal, current in zip(cover["full"], cover["causal"], cover["current"]):
            self.assertGreaterEqual(full + 1e-9, causal)
            self.assertGreaterEqual(full + 1e-9, current)
        self.assertGreater(cover["nonCausalGainMean"], 0.02)    # later frames saw wall the target needs earlier
        self.assertGreater(cover["capLossMean"], 0.02)          # the half map misses what the second half saw
        self.assertAlmostEqual(cover["causal"][-1], cover["full"][-1], places=9)   # at the last frame they coincide
        comp = self.clean["B_completeness"]["means"]
        self.assertGreater(comp["full map (every 2nd frame, uncapped)"], 0.8)
        self.assertGreater(comp["full map (every 2nd frame, uncapped)"], comp["current map"] + 0.05)
        self.assertEqual(sorted(map(int, self.clean["map"]["currentPointsByOriginFrame"])), [0, 6, 12, 18])

    def test_misaligned_window_shows_across_windows_and_at_the_join(self):
        summary = self.broken["A_consistency"]["summary"]
        self.assertGreater(summary["sameWindow"]["agreeMedian"], 0.9)
        self.assertLess(summary["differentWindows"]["agreeMedian"], summary["sameWindow"]["agreeMedian"] - 0.1)
        join = self.broken["D_seams"]["joins"]["24"]              # window 2 starts at 24; the switch is at 28
        self.assertEqual(join["overlap"], [24, 28])
        self.assertEqual((join["focalLogStep"]["frame"], join["depthLogStep"]["frame"]), (28, 28))
        self.assertGreater(join["focalLogStep"]["value"], 0.04)
        self.assertGreater(join["depthLogStep"]["value"], 0.05)
        self.assertLess(self.broken["D_seams"]["joins"]["12"]["focalLogStep"]["value"], 1e-6)
        self.assertAlmostEqual(self.broken["D_seams"]["focalRangeRelative"], 0.05, places=4)

    def test_outputs(self):
        out = self.tmp / "out_clean"
        for name in ("report.json", "consistency.png", "completeness.png", "target_coverage.png", "seams.png",
                     "target_views.jpg"):
            self.assertTrue((out / name).is_file(), name)
        report = json.loads((out / "report.json").read_text())
        self.assertEqual(report["frames"], N)
        self.assertEqual(report["sampledFrames"][-1], N - 1)

    def test_cli_refuses_a_missing_folder(self):
        self.assertEqual(dr.main(["--prepared", str(self.tmp / "nope"), "--output-dir", str(self.tmp / "x")]), 2)


if __name__ == "__main__":
    unittest.main()
