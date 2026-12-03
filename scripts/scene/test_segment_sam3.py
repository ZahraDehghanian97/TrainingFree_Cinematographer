"""python3 -m unittest discover -s scripts/scene -p "test_*.py"   (from the repo root)

segment_sam3.py / run_pipeline_sam3.py with a FAKE SAM 3 backend.
The full-run tests need the supervisor's handoff folder (for its real segment_subjects.py helpers):
  HANDOFF=/path/to/spatracker_handoff_20261028 python3 -m unittest ...
and a `decord` module. If decord is not installed (e.g. a laptop), a tiny cv2-backed stand-in is injected FOR THE TESTS
ONLY; the production script never falls back to anything.
"""
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from argparse import Namespace
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import segment_sam3 as seg  # noqa: E402

HANDOFF = Path(os.environ["HANDOFF"]) if os.environ.get("HANDOFF") else next(iter(sorted(HERE.parents[1].glob("spatracker_handoff_*"))), None)
W, H, N = 64, 48, 12


def install_decord_stub():
    try:
        import decord  # noqa: F401
        return
    except ImportError:
        pass
    import cv2
    module = types.ModuleType("decord")

    class Frame:
        def __init__(self, array):
            self.array = array

        def asnumpy(self):
            return self.array

    class VideoReader:
        def __init__(self, path, ctx=None, num_threads=1):
            cap = cv2.VideoCapture(str(path))
            self.frames, self.fps = [], cap.get(cv2.CAP_PROP_FPS)
            while True:
                ok, frame = cap.read()
                if not ok:
                    break
                self.frames.append(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
            cap.release()

        def __len__(self):
            return len(self.frames)

        def __getitem__(self, i):
            return Frame(self.frames[i])

        def get_frame_timestamp(self, indices):
            return np.asarray([[i / self.fps, (i + 1) / self.fps] for i in indices])

        def get_avg_fps(self):
            return self.fps

    module.VideoReader = VideoReader
    module.cpu = lambda i: i
    sys.modules["decord"] = module


def make_video(path):
    import cv2
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 12, (W, H))
    for i in range(N):
        frame = np.full((H, W, 3), 40, np.uint8)
        frame[10:30, 4 + i * 3:20 + i * 3] = (200, 120, 60)
        writer.write(frame)
    writer.release()


def square(x0, y0, x1, y1):
    mask = np.zeros((H, W), bool)
    mask[y0:y1, x0:x1] = True
    return mask


class FakeBackend:
    """track(phrase) returns scripted tracks: {phrase: {obj_id: {frame: (mask, prob)}}}."""

    def __init__(self, script):
        self.script, self.loaded, self.closed, self.opened = script, False, False, None

    def load(self):
        self.loaded = True

    def open(self, frames_dir, size):
        self.opened = (Path(frames_dir), size)

    def track(self, phrase):
        return {obj: {f: (seg.pack_mask(m), p) for f, (m, p) in frames.items()}
                for obj, frames in self.script.get(phrase, {}).items()}

    def close(self):
        self.closed = True


class PureLogicTest(unittest.TestCase):
    def tracks(self):
        long_ = {f: (seg.pack_mask(square(0, 0, 10, 10)), 0.8) for f in range(10)}
        short = {f: (seg.pack_mask(square(20, 20, 30, 30)), 0.99) for f in range(3)}
        return {1: long_, 2: short}

    def test_one_keeps_longest_most_confident_track(self):
        chosen = seg.select_track(self.tracks(), "one", "x")
        self.assertEqual(len(chosen), 10)

    def test_all_is_union(self):
        chosen = seg.select_track(self.tracks(), "all", "x")
        mask = seg.unpack_mask(chosen[0][0], W)
        self.assertTrue(mask[5, 5] and mask[25, 25])
        self.assertAlmostEqual(chosen[0][1], 0.99)

    def test_nothing_found_names_the_phrase(self):
        with self.assertRaises(seg.SegmentError) as ctx:
            seg.select_track({}, "one", "man in coat")
        self.assertIn("man in coat", str(ctx.exception))

    def test_pack_roundtrip(self):
        mask = square(3, 4, 40, 20)
        self.assertTrue(np.array_equal(seg.unpack_mask(seg.pack_mask(mask), W), mask))

    def test_subjects_need_phrases(self):
        with tempfile.TemporaryDirectory() as t:
            path = Path(t) / "s.json"
            path.write_text(json.dumps({"subjects": [{"id": 1, "label": "x"}]}))
            with self.assertRaises(seg.SegmentError):
                seg.load_subjects(path)


@unittest.skipUnless(HANDOFF and (HANDOFF / "pipeline" / "segment_subjects.py").is_file(),
                     "set HANDOFF to the supervisor's handoff folder")
class FullRunTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import cv2  # noqa: F401  (the clip writer and the decord stand-in need it)
        except ImportError:
            raise unittest.SkipTest("cv2 is not installed in this python; these tests need it (the real pipeline "
                                    "runs in the supervisor's venv, which has cv2 and decord)")
        install_decord_stub()
        sys.path.insert(0, str(HANDOFF / "pipeline"))
        import segment_subjects
        cls.base = segment_subjects

    def prepare(self, tmp, subjects, script):
        video = tmp / "clip.mp4"
        make_video(video)
        subjects_path = tmp / "subjects.json"
        subjects_path.write_text(json.dumps({"subjects": subjects}))
        args = Namespace(video=video, subjects=subjects_path, tracks=None, output=tmp / "seg", sam3_source=tmp,
                         checkpoint=video, version="sam3", min_presence=0.6)
        return args, FakeBackend(script)

    def test_two_subjects_exclusive_masks_and_outputs(self):
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            man = {f: (square(4 + f * 3, 10, 20 + f * 3, 30), 0.9) for f in range(N)}
            distractor = {f: (square(0, 40, 8, 46), 0.99) for f in range(3)}
            box = {f: (square(10, 15, 30, 35), 0.6) for f in range(N)}     # overlaps the man; weaker score
            args, backend = self.prepare(tmp, [
                {"id": 1, "name": "man", "label": "Man", "kind": "human", "phrase": "man", "instances": "one"},
                {"id": 2, "name": "box", "label": "Box", "kind": "object", "phrase": "box", "instances": "one"}],
                {"man": {7: man, 8: distractor}, "box": {3: box}})
            self.assertEqual(seg.run(args, backend, self.base), 0)
            out = tmp / "seg"
            self.assertTrue(backend.loaded and backend.closed)
            self.assertEqual(backend.opened[1], (H, W))
            status = json.loads((out / "status.json").read_text())
            self.assertEqual(status["stage"], "complete")
            with np.load(out / "masks.npz") as m:
                self.assertEqual(m["mask_shape"].tolist(), [N, 2, H, W])
                self.assertEqual(m["subject_ids"].tolist(), [1, 2])
                self.assertTrue(m["mask_valid"].all())
                masks = np.unpackbits(m["masks_packed"][0], axis=-1, count=W, bitorder="big").astype(bool)
                self.assertFalse((masks[0] & masks[1]).any())                  # exclusive
                self.assertTrue(masks[0][12, 6] and not masks[1][12, 6])       # man wins the overlap region
                self.assertTrue(np.allclose(m["mean_positive_logit"][:, 0], 0.9))
                self.assertEqual(len(m["timestamps"]), N)
            meta = json.loads((out / "mask_metadata.json").read_text())
            self.assertEqual(meta["sam3_summaries"]["1"]["candidate_tracks"], 2)
            self.assertIn("NOT a SAM2 logit", meta["mean_positive_logit_definition"])
            for name in ("validation.json", "preview.mp4", "preview_keyframes.jpg"):
                self.assertTrue((out / name).is_file(), name)
            frames = sorted(p.name for p in (out / "sam3_frames").iterdir())
            self.assertEqual(frames, [f"{i:06d}.jpg" for i in range(N)])

    def test_fallback_phrase_used_when_main_phrase_grounds_nothing(self):
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            man = {f: (square(4 + f * 3, 10, 20 + f * 3, 30), 0.9) for f in range(N)}
            args, backend = self.prepare(tmp, [
                {"id": 1, "name": "man", "label": "Man", "kind": "human", "phrase": "man in tan jacket with armband",
                 "fallback_phrase": "man", "instances": "one"}],
                {"man": {7: man}})                       # the long phrase is unknown to the fake -> empty
            self.assertEqual(seg.run(args, backend, self.base), 0)
            meta = json.loads((tmp / "seg" / "mask_metadata.json").read_text())
            summary = meta["sam3_summaries"]["1"]
            self.assertTrue(summary["used_fallback"])
            self.assertEqual(summary["phrase_used"], "man")

    def test_both_phrases_failing_names_both(self):
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            args, backend = self.prepare(tmp, [
                {"id": 1, "name": "x", "label": "X", "kind": "object", "phrase": "red unicorn",
                 "fallback_phrase": "unicorn", "instances": "one"}], {})
            with self.assertRaises(seg.SegmentError) as ctx:
                seg.run(args, backend, self.base)
            self.assertIn("red unicorn", str(ctx.exception))
            self.assertIn("'unicorn'", str(ctx.exception))

    def test_presence_gate_stops_with_phrase_in_message(self):
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            flicker = {f: (square(4, 10, 20, 30), 0.9) for f in range(3)}
            args, backend = self.prepare(tmp, [
                {"id": 1, "name": "man", "label": "Man", "kind": "human", "phrase": "tall man", "instances": "one"}],
                {"tall man": {1: flicker}})
            with self.assertRaises(seg.SegmentError) as ctx:
                seg.run(args, backend, self.base)
            self.assertIn("tall man", str(ctx.exception))
            self.assertTrue(backend.closed)
            self.assertEqual(json.loads((tmp / "seg" / "status.json").read_text())["stage"], "failed")

    def test_ungrounded_phrase_fails_clearly(self):
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            args, backend = self.prepare(tmp, [
                {"id": 1, "name": "x", "label": "X", "kind": "object", "phrase": "unicorn", "instances": "one"}], {})
            with self.assertRaises(seg.SegmentError) as ctx:
                seg.run(args, backend, self.base)
            self.assertIn("unicorn", str(ctx.exception))


@unittest.skipUnless(HANDOFF and (HANDOFF / "run_pipeline.py").is_file(), "set HANDOFF to the supervisor's handoff folder")
class WrapperTest(unittest.TestCase):
    def config(self, tmp, **changes):
        base = {"python": "/usr/bin/python3", "frontend_weights": str(tmp / "fw"), "tracker_weights": str(tmp / "tw"),
                "sam2_source": str(tmp / "s2"), "sam2_checkpoint": str(tmp / "s2.pt"), "video": str(tmp / "v.mp4"),
                "subjects": str(tmp / "subjects.json"), "output_dir": str(tmp / "out"), "slug": "demo",
                "sam_device": "cuda", "sam3_source": str(tmp / "sam3src"), "sam3_checkpoint": str(tmp / "sam3.pt")}
        base.update(changes)
        path = tmp / "config.json"
        path.write_text(json.dumps(base))
        return path

    def plan(self, config):
        return subprocess.run([sys.executable, str(HERE / "run_pipeline_sam3.py"), "--config", str(config),
                               "--handoff", str(HANDOFF), "--plan"], capture_output=True, text=True)

    def test_plan_uses_sam3_segment_and_keeps_other_stages(self):
        with tempfile.TemporaryDirectory() as t:
            result = self.plan(self.config(Path(t)))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("segment_sam3.py", result.stdout)
            self.assertNotIn("segment_subjects.py", result.stdout)
            self.assertIn("--sam3-source", result.stdout)
            self.assertIn("frontend/run_inference.py", result.stdout)
            self.assertIn("pipeline/build_environment.py", result.stdout)

    def test_cpu_device_is_refused(self):
        with tempfile.TemporaryDirectory() as t:
            result = self.plan(self.config(Path(t), sam_device="cpu"))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("cuda", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
