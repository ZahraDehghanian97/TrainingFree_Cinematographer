"""python3 -m unittest discover -s scripts/vista4d -p "test_*.py"   (from the repo root)

The one-command runner and the zoom launcher, without a GPU or a Vista4D install:
 1. the shot window is the clip's centre 49 frames (as Vista4D slices it), timed from the source camera;
 2. commands: --auto-lens + run_pianist.py normally; no --auto-lens, converter --allow-zoom and run_pianist_zoom.py
    with --allow-zoom; a dry run of the real the-pianist scene prints them and writes nothing;
 3. the relaxed zoom check accepts the converter's zoom output and still refuses what Vista4D cannot use.
"""
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import run_pianist_zoom as rz  # noqa: E402
import run_vista4d_shot as rs  # noqa: E402
import test_trajectory_to_vista4d as synthetic  # noqa: E402
import trajectory_to_vista4d as tv  # noqa: E402

PIANIST = rs.REPO / "video" / "the-pianist"


class WindowTest(unittest.TestCase):
    def test_centre_slice(self):
        self.assertEqual(rs.window(0, 132)[0], 41)          # pianist_s3/clip.mp4: 132 frames -> 41..89
        self.assertEqual(rs.window(0, 132)[-1], 89)
        self.assertEqual(rs.window(100, 49), list(range(100, 149)))
        with self.assertRaises(rs.StepFailed):
            rs.window(0, 30)

    def test_timing_from_source_camera(self):
        tracking = json.loads((PIANIST / "source" / "scene.tracking.json").read_text())
        start, seconds = rs.shot_timing(tracking, rs.window(0, 132))
        self.assertAlmostEqual(start, 1.705538869, places=6)
        self.assertGreater(start + seconds, 3.7075)          # covers frame 89 (t = 3.7075 s)


class CommandTest(unittest.TestCase):
    def args(self, **extra):
        base = dict(scene="the-pianist", shot="t1", prompt="Arc right.", scene_prompt="A man walks.", allow_zoom=False,
                    input=Path("/x/clip.mp4"), recon_run="pianist_lateral_384p49", scale=None, seed=1, gpu="auto",
                    npm="npm", skip_llm=False, net2=False, lock_lens=False,
                    lens_tolerance=None, max_vram_gib=16, min_free_gib=20)
        base.update(extra)
        return SimpleNamespace(**base)

    def build(self, args):
        return rs.build_commands(args, root=Path("/v4d"), scene_dir=PIANIST, shot_dir=PIANIST / "shots" / "t1",
                                 frames=list(range(41, 90)), start=1.7055, seconds=2.04, run_name="tfc_x")

    def test_default_holds_lens_and_uses_runner(self):
        c = self.build(self.args())
        self.assertIn("--auto-lens", c["trajectory"])
        self.assertIn("--no-net2", c["trajectory"])          # no login from the script by default
        self.assertNotIn("--no-net2", self.build(self.args(net2=True))["trajectory"])
        self.assertIn("41-89", c["camera"])
        self.assertNotIn("--allow-zoom", c["camera"])
        self.assertTrue(c["vista4d"][1].endswith("tools/run_pianist.py"))
        self.assertEqual(c["vista4d"][c["vista4d"].index("--camera-path") + 1],
                         str(PIANIST / "shots" / "t1" / "vista4d" / "cameras_tfc.npz"))

    def test_memory_settings_for_a_shared_gpu(self):
        v = self.build(self.args())["vista4d"]
        self.assertEqual(v[v.index("--adaptive-max-gib") + 1], "16")
        self.assertEqual(v[v.index("--inference-min-free-gib") + 1], "20")
        self.assertIn("--adaptive-vram", v)
        fixed = self.build(self.args(max_vram_gib=0, min_free_gib=12))["vista4d"]
        self.assertNotIn("--adaptive-vram", fixed)                # 0: the fixed 6 GiB cache, smallest footprint
        self.assertNotIn("--adaptive-max-gib", fixed)
        self.assertEqual(fixed[fixed.index("--inference-min-free-gib") + 1], "12")
        c = self.build(self.args(lens_tolerance=0.05))["camera"]
        self.assertEqual(c[c.index("--lens-tolerance") + 1], "0.05")

    def test_resume_takes_the_earlier_settings(self):
        previous = {"scenePrompt": "A man walks.", "seed": 7, "allowZoom": True, "lockLens": False}
        args = self.args(scene_prompt=None, seed=None, allow_zoom=False)
        rs.resume_settings(args, previous)
        self.assertEqual((args.scene_prompt, args.seed, args.allow_zoom), ("A man walks.", 7, True))
        with self.assertRaisesRegex(rs.StepFailed, "start over"):
            rs.resume_settings(self.args(scene_prompt="Another prompt.", seed=None), previous)
        with self.assertRaisesRegex(rs.StepFailed, "no run.json"):
            rs.resume_settings(self.args(), None)
        old = {"scenePrompt": "A man walks.", "allowZoom": False}          # run.json from before "seed" was recorded
        args = self.args(scene_prompt=None, seed=None)
        rs.resume_settings(args, old)
        self.assertIsNone(args.seed)                                   # main() then uses the default, 10027

    def test_resume_dry_run_keeps_the_camera_file(self):
        shot = PIANIST / "shots" / "resume-test"
        try:
            (shot / "vista4d").mkdir(parents=True)
            (shot / "trajectory.json").write_text("{}")
            (shot / "vista4d" / "cameras_tfc.npz").write_bytes(b"camera")
            (shot / "run.json").write_text(json.dumps({"scenePrompt": "A man walks.", "seed": 10027, "allowZoom": True}))
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                code = rs.main(["--scene", "the-pianist", "--shot", "resume-test", "--resume", "--dry-run",
                                "--input", "/nonexistent/clip.mp4"])
            text = buffer.getvalue()
            self.assertEqual(code, 0)
            self.assertNotIn("=== trajectory", text)
            self.assertNotIn("=== camera", text)                       # a rewritten file would restart everything
            self.assertIn("run_pianist_zoom.py", text)                 # lens mode of the resumed run
            self.assertIn("A man walks.", text)
            self.assertEqual(json.loads((shot / "run.json").read_text())["seed"], 10027)   # dry run: untouched
        finally:
            import shutil
            shutil.rmtree(shot, ignore_errors=True)

    def test_lock_lens_keeps_stock_runner(self):
        c = self.build(self.args(lock_lens=True))
        self.assertIn("--auto-lens", c["trajectory"])
        self.assertIn("--lock-lens", c["camera"])
        self.assertNotIn("--allow-zoom", c["camera"])
        self.assertTrue(c["vista4d"][1].endswith("tools/run_pianist.py"))
        self.assertNotIn("--lock-lens", self.build(self.args())["camera"])

    def test_zoom_switches_all_three(self):
        c = self.build(self.args(allow_zoom=True))
        self.assertNotIn("--auto-lens", c["trajectory"])
        self.assertIn("--allow-zoom", c["camera"])
        self.assertTrue(c["vista4d"][1].endswith("run_pianist_zoom.py"))

    def test_skip_llm_has_no_trajectory_step(self):
        self.assertNotIn("trajectory", self.build(self.args(skip_llm=True, prompt=None)))

    def test_dry_run_on_the_real_scene(self):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = rs.main(["--scene", "the-pianist", "--shot", "dry-run-test", "--prompt", "Arc right.",
                            "--scene-prompt", "A man walks.", "--dry-run", "--input", "/nonexistent/clip.mp4"])
        self.assertEqual(code, 0)
        text = buffer.getvalue()
        self.assertIn("source frames 41-89", text)
        self.assertIn("run_pianist.py", text)
        self.assertFalse((PIANIST / "shots" / "dry-run-test").exists())


class ZoomCheckTest(unittest.TestCase):
    def setUp(self):
        samples = synthetic.source_samples()
        source = synthetic.FakeSource(samples)
        self.A, self.K, _ = synthetic.pi3x_like(source, synthetic.TIMES, k=4.6)
        doc = synthetic.trajectory_doc(samples, zoom_to=30.0)
        self.poses, self.intrinsics, _, _ = tv.convert(doc, source, self.A, self.K, synthetic.TIMES, allow_zoom=True)

    def test_accepts_converter_zoom(self):
        rz.validate_zoom_camera(self.poses, self.intrinsics, self.A, self.K)
        rz.validate_zoom_camera(self.A.copy(), self.K.copy(), self.A, self.K)    # no zoom passes too

    def test_refuses_what_vista4d_cannot_use(self):
        moved = self.intrinsics.copy()
        moved[5, 2] += 3                       # principal point
        with self.assertRaisesRegex(ValueError, "principal point"):
            rz.validate_zoom_camera(self.poses, moved, self.A, self.K)
        squash = self.intrinsics.copy()
        squash[5, 0] *= 1.2                    # fx without fy
        with self.assertRaisesRegex(ValueError, "same factor"):
            rz.validate_zoom_camera(self.poses, squash, self.A, self.K)
        first = self.intrinsics.copy()
        first[0, 0] *= 1.01
        with self.assertRaisesRegex(ValueError, "exact intrinsics"):
            rz.validate_zoom_camera(self.poses, first, self.A, self.K)
        start = self.poses.copy()
        start[0, 0, 3] += 0.01
        with self.assertRaisesRegex(ValueError, "first reconstruction camera"):
            rz.validate_zoom_camera(start, self.intrinsics, self.A, self.K)

    def test_launcher_patches_only_that_check(self):
        """A stand-in run_pianist.py: the launcher swaps validate_external_camera and runs main() unchanged."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            tools = Path(tmp) / "tools"
            tools.mkdir()
            np.savez(Path(tmp) / "src.npz", cam_c2w=self.A, intrinsics=self.K)
            np.savez(Path(tmp) / "zoom.npz", cam_c2w=self.poses, intrinsics=self.intrinsics)
            (tools / "run_pianist.py").write_text(
                "import sys\nimport numpy as np\n"
                "def camera_arrays(f):\n    d = np.load(f)\n    return d['cam_c2w'], d['intrinsics']\n"
                "def validate_external_camera(f, s):\n    raise ValueError('strict')\n"
                "def main():\n    validate_external_camera(sys.argv[1], sys.argv[2])\n    print('ran', sys.argv[1:])\n    return 0\n")
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                code = rz.main([str(Path(tmp) / "zoom.npz"), str(Path(tmp) / "src.npz"), "--root", tmp])
            self.assertEqual(code, 0)
            self.assertIn("ran", buffer.getvalue())


if __name__ == "__main__":
    unittest.main()
