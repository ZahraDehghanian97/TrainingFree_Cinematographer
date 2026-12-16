"""python3 -m unittest discover -s scripts/longvideo -p "test_*.py"   (from the repo root)

compare_renders.py: windows joined on the source timeline, labels side by side, and the person's jumps measured on
frames where only the person is lit, with jumps on repeated source frames counted."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import compare_renders as cr  # noqa: E402


def write_video(path, frames):
    import cv2
    path.parent.mkdir(parents=True, exist_ok=True)
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 24, (frames[0].shape[1], frames[0].shape[0]))
    for f in frames:
        writer.write(f)
    writer.release()


def make(folder: Path, x_of, n=40, stride=16, window=20):
    """A prepared folder whose renders show a 20x40 lit block at x_of(g) on black."""
    windows = []
    for k, start in enumerate(range(0, n - window + stride, stride)):
        idx = [min(start + j, n - 1) for j in range(window)]
        frames = []
        for g in idx:
            im = np.zeros((96, 160, 3), np.uint8)
            x = int(round(x_of(g)))
            im[40:80, x:x + 20] = 200
            frames.append(im)
        render = folder / "windows" / f"window_{k:03d}" / "render_384p"
        write_video(render / "video_pc.mp4", frames)
        windows.append({"index": k, "frame_indices": idx, "render_dir": str(render)})
    source = folder / "global_reconstruction"
    video = [np.full((96, 160, 3), 5 * g, np.uint8) for g in range(n)]
    video[21] = video[20]                                  # one repeated source frame
    write_video(source / "video.mp4", video)
    (folder / "manifest.json").write_text(json.dumps({"num_frames": n, "windows": windows,
                                                      "global_reconstruction": str(source)}))


class CompareRendersTest(unittest.TestCase):
    def test_side_by_side_and_jumps(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            make(tmp / "a", lambda g: 30 + g + (15 if g == 21 else 0))   # a 15 px snap on the repeated frame
            make(tmp / "b", lambda g: 30 + g)                             # steady
            out = tmp / "cmp" / "orbit.mp4"
            self.assertEqual(cr.main(["--render", f"A={tmp / 'a'}", "--render", f"B={tmp / 'b'}", "--output", str(out)]), 0)
            frames = cr.read_video(out)
            self.assertEqual(len(frames), 40)
            self.assertEqual(frames[0].shape[1], 320)
            report = json.loads(out.with_suffix(".json").read_text())
            self.assertEqual([j["frame"] for j in report["A"]["largeJumps"]], [21, 22])
            self.assertEqual(report["A"]["largeJumpsOnRepeats"], 2)
            self.assertEqual(report["B"]["largeJumps"], [])
            self.assertLess(report["B"]["jumpP90Px"], 2.0)

    def test_refuses_missing_renders(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "manifest.json").write_text(json.dumps({"windows": [{"index": 0, "frame_indices": [0]}]}))
            self.assertEqual(cr.main(["--render", f"A={tmp}", "--output", f"{tmp}/x.mp4"]), 2)


if __name__ == "__main__":
    unittest.main()
