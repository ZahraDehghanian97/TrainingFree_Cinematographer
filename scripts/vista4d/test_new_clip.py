"""python3 -m unittest discover -s scripts/vista4d -p "test_*.py"   (from the repo root)

The new-clip path without a GPU, a network or a Vista4D install:
 1. recon_only.py runs a stand-in run_pianist.py with only the recon stage and labels its state (reconOnly, no video);
    flags that belong to later stages are refused;
 2. new_clip.py's dry run: build_scene.py with --frames 49, then recon_only.py on the same clip;
 3. the scene.json `vista4d` block it writes becomes run_vista4d_shot.py's defaults, and flags still override it.
"""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import new_clip as nc  # noqa: E402
import recon_only as ro  # noqa: E402
import run_vista4d_shot as rs  # noqa: E402

STAND_IN = '''import argparse, json, sys
from pathlib import Path
STAGES = ("recon", "camera", "render", "inference")
def save_state(filename, state):
    Path(filename).write_text(json.dumps(state))
def parse_args(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--root"); p.add_argument("--input"); p.add_argument("--run-name"); p.add_argument("--gpu")
    p.add_argument("--wait-for-gpu", action="store_true"); p.add_argument("--rerun-from", choices=STAGES)
    return p.parse_args(argv)
def main():
    args = parse_args(sys.argv[1:])
    state_path = Path(args.root) / "state.json"
    state = {"stages": {}}
    for stage in STAGES:
        state["stages"][stage] = {"status": "complete"}
        save_state(state_path, state)
    state.update(status="complete", final_video=f"runs/{args.run_name}/vista4d_384p/video.mp4")
    save_state(state_path, state)
    return 0
'''


class ReconOnlyTest(unittest.TestCase):
    def test_runs_only_recon_and_labels_the_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "tools").mkdir()
            (Path(tmp) / "tools" / "run_pianist.py").write_text(STAND_IN)
            code = ro.main(["--root", tmp, "--input", "/x/clip.mp4", "--run-name", "tfc_recon_x", "--gpu", "auto"])
            self.assertEqual(code, 0)
            state = json.loads((Path(tmp) / "state.json").read_text())
            self.assertEqual(list(state["stages"]), ["recon"])
            self.assertEqual(state["status"], "complete")        # what --reuse-recon-from requires
            self.assertTrue(state["reconOnly"])
            self.assertIsNone(state["final_video"])              # no video path that never exists

    def test_refuses_flags_of_later_stages(self):
        base = ["--input", "c.mp4", "--run-name", "r"]
        for extra in (["--camera-path", "x.npz"], ["--reuse-recon-from", "other"], ["--rerun-from", "render"]):
            with self.assertRaises(ValueError):
                ro.check_arguments(base + extra)
        with self.assertRaisesRegex(ValueError, "--run-name"):
            ro.check_arguments(["--input", "c.mp4"])             # the default would be the pianist test run
        ro.check_arguments(base + ["--rerun-from", "recon"])


class NewClipTest(unittest.TestCase):
    def test_dry_run_cuts_49_frames_and_reconstructs_the_same_clip(self):
        """Pi3X path: cut 49 frames -> recon_only on that clip -> pi3_scene on its recon_and_seg -> register."""
        with tempfile.TemporaryDirectory() as tmp:
            machine = Path(tmp) / "machine.json"
            machine.write_text(json.dumps({"work_root": f"{tmp}/work"}))
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                code = nc.main(["--scene", "my-clip", "--video", "/films/a.mp4", "--start", "12.5", "--machine", str(machine),
                                "--description", "A man walks.", "--subject-label", "the man", "--vista4d-root", "/v4d",
                                "--dry-run"])
            self.assertEqual(code, 0)
            text = buffer.getvalue()
            order = [text.index(f"=== {name}:") for name in ("cut", "recon", "scene", "register")]
            self.assertEqual(order, sorted(order))
            self.assertIn(f"-ss 12.5 -i /films/a.mp4 -frames:v 49", text)
            self.assertIn(f"recon_only.py --root /v4d --input {tmp}/work/my-clip/clip.mp4 --run-name tfc_recon_my-clip", text)
            self.assertIn("pi3_scene.py --recon /v4d/runs/tfc_recon_my-clip/recon_and_seg --scene-id my-clip", text)
            self.assertIn("--subject-label 'the man'", text)
            self.assertIn("video:register -- --scene my-clip", text)
            self.assertIn("--description 'A man walks.'", text)
            self.assertNotIn("build_scene.py", text)                     # no SpaTracker, no VLM
            self.assertFalse((nc.REPO / "video" / "my-clip").exists())
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                nc.main(["--scene", "my-clip", "--video", "/films/a.mp4", "--machine", str(machine), "--vista4d-root", "/v4d",
                         "--scene-builder", "spatracker", "--dry-run"])
            self.assertIn("build_scene.py --scene my-clip", buffer.getvalue())   # the previous path, kept for comparison

    def test_link_block_feeds_the_shot_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            scene_dir, clip = Path(tmp) / "video" / "my-clip", Path(tmp) / "clip.mp4"
            scene_dir.mkdir(parents=True)
            (scene_dir / "scene.json").write_text(json.dumps({"sceneId": "my-clip", "description": "A man walks."}))
            clip.write_bytes(b"49 frames")
            block = nc.link_block(scene_dir, clip, "tfc_recon_my-clip", Path("/v4d"))
            document = json.loads((scene_dir / "scene.json").read_text())
            self.assertEqual(document["description"], "A man walks.")                 # registration kept
            self.assertEqual((block["frames"], block["clipFirstSourceFrame"]), (49, 0))
            args = SimpleNamespace(input=None, recon_run=None, clip_first_source_frame=None)
            rs.resolve_clip(args, scene_dir)
            self.assertEqual((args.input, args.recon_run, args.clip_first_source_frame), (clip, "tfc_recon_my-clip", 0))
            self.assertEqual(rs.window(args.clip_first_source_frame, 49), list(range(49)))
            flags = SimpleNamespace(input=Path("/o.mp4"), recon_run="other", clip_first_source_frame=5)
            rs.resolve_clip(flags, scene_dir)
            self.assertEqual((flags.input, flags.recon_run, flags.clip_first_source_frame), (Path("/o.mp4"), "other", 5))

    def test_pianist_keeps_its_defaults(self):
        args = SimpleNamespace(input=None, recon_run=None, clip_first_source_frame=None)
        rs.resolve_clip(args, rs.REPO / "video" / "the-pianist")
        self.assertEqual((str(args.input), args.recon_run, args.clip_first_source_frame),
                         (rs.DEFAULT_INPUT, "pianist_lateral_384p49", 0))


if __name__ == "__main__":
    unittest.main()
