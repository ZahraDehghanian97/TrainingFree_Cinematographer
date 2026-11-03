"""python3 -m unittest discover -s scripts/scene -p "test_*.py"   (from the repo root)

propose_subjects.py (concept version) with a fake model: no network, real ffmpeg only for a tiny synthetic clip.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import propose_subjects as ps  # noqa: E402

GOOD = {
    "scene_description": "A man walks through bombed ruins at dusk.", "subject_ref": "him",
    "subjects": [{"id": 1, "name": "man", "label": "Man in dark coat", "kind": "human", "ground_contact": True,
                  "phrase": "man in tan jacket", "fallback_phrase": "man", "instances": "one"}],
}


def make_clip(path: Path) -> bool:
    if not shutil.which("ffmpeg"):
        return False
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x160:rate=10:duration=2",
                    "-pix_fmt", "yuv420p", str(path)], check=True)
    return True


def args(tmp, **kw):
    base = dict(video=str(tmp / "c.mp4"), out=str(tmp / "out"), slug="s", prompt="orbit the man", model=ps.DEFAULT_MODEL,
                effort="high", frames=3, ffmpeg="ffmpeg", ffprobe="ffprobe", review=False, force=False, dry_run=False)
    base.update(kw)
    return Namespace(**base)


class ConversionTest(unittest.TestCase):
    def test_valid_answer_becomes_subjects_json_without_boxes(self):
        doc = ps.to_subjects(GOOD, "s")
        s = doc["subjects"][0]
        self.assertEqual((s["id"], s["phrase"], s["instances"], s["kind"]), (1, "man in tan jacket", "one", "human"))
        self.assertEqual(s["fallback_phrase"], "man")
        self.assertNotIn("prompts", s)
        self.assertEqual(doc["floor_polygons"], [])

    def test_rejections(self):
        def bad(**changes):
            answer = json.loads(json.dumps(GOOD))
            answer["subjects"][0].update(changes)
            with self.assertRaises(ps.ProposalError):
                ps.to_subjects(answer, "s")
        bad(phrase="")
        bad(phrase="a " * 6)
        bad(fallback_phrase="a big old man here")
        bad(instances="several")
        bad(kind="animal")
        bad(id=0)
        with self.assertRaises(ps.ProposalError):
            ps.to_subjects({"subjects": []}, "s")
        many = {"subjects": [dict(GOOD["subjects"][0], id=i) for i in range(1, 7)]}
        with self.assertRaises(ps.ProposalError):
            ps.to_subjects(many, "s")

    def test_missing_fallback_defaults_to_phrase(self):
        answer = json.loads(json.dumps(GOOD))
        del answer["subjects"][0]["fallback_phrase"]
        self.assertEqual(ps.to_subjects(answer, "s")["subjects"][0]["fallback_phrase"], "man in tan jacket")

    def test_duplicate_ids_rejected(self):
        answer = {"subjects": [dict(GOOD["subjects"][0]), dict(GOOD["subjects"][0])]}
        with self.assertRaises(ps.ProposalError):
            ps.to_subjects(answer, "s")

    def test_parse_json_handles_fences(self):
        self.assertEqual(ps.parse_json("```json\n{\"a\": 1}\n```"), {"a": 1})
        with self.assertRaises(ps.ProposalError):
            ps.parse_json("sorry, no")

    def test_pick_frames(self):
        self.assertEqual(ps.pick_frames(81, 3), [0, 40, 80])
        self.assertEqual(ps.pick_frames(2, 5), [0, 1])


class RunTest(unittest.TestCase):
    def setUp(self):
        os.environ["AI_GATEWAY_API_KEY"] = "test"

    def test_run_resume_and_force(self):
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            if not make_clip(tmp / "c.mp4"):
                self.skipTest("no ffmpeg")
            calls = []

            def fake(model, effort, text, images, key):
                calls.append((model, effort, [i for i, _ in images], text))
                return json.dumps(GOOD)

            self.assertEqual(ps.run(args(tmp), fake), 0)
            self.assertEqual(calls[0][:2], ("openai/gpt-6.1-sol", "high"))
            self.assertIn("orbit the man", calls[0][3])
            out = tmp / "out"
            self.assertEqual(json.loads((out / "subjects.json").read_text())["subjects"][0]["instances"], "one")
            self.assertEqual(json.loads((out / "subjects.proposal.json").read_text())["subjectRef"], "him")
            self.assertEqual(ps.run(args(tmp), fake), 0)
            self.assertEqual(len(calls), 1)                       # skipped
            self.assertEqual(ps.run(args(tmp, prompt="other"), fake), 0)
            self.assertEqual(len(calls), 2)                       # prompt changed -> redone
            self.assertEqual(ps.run(args(tmp, force=True), fake), 0)
            self.assertEqual(len(calls), 3)

    def test_review_stops_with_exit_3(self):
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            if not make_clip(tmp / "c.mp4"):
                self.skipTest("no ffmpeg")
            self.assertEqual(ps.run(args(tmp, review=True), lambda *a: json.dumps(GOOD)), 3)


if __name__ == "__main__":
    unittest.main()
