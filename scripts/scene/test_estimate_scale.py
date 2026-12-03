"""python3 -m unittest discover -s scripts/scene -p "test_*.py"   (from the repo root)

estimate_scale.py on synthetic sidecars and masks: no pipeline run needed.
"""
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import estimate_scale as es  # noqa: E402

FRAMES = 100


def track(subject_id=1, top=0.13, bottom=0.03, jitter=0.0, with_raw=True, frames=FRAMES):
    samples = []
    for i in range(frames):
        t = top * (1 + jitter * np.sin(i))
        height = t - bottom
        sample = {"state": "observed", "sourceFrameIndex": i, "sampledFrame": i,
                  "center": [0, bottom + height / 2, 0], "size": [0.05, height * 1.1, 0.02]}   # proxy: bigger, constant
        if with_raw:
            sample["rawMeasurementCenter"] = [0, bottom + height / 2, 0]
            sample["rawMeasurementSize"] = [0.05, height, 0.02]
        samples.append(sample)
    return {"subjectId": subject_id, "label": f"person {subject_id}", "samples": samples}


def tracking(*tracks, status=es.FLOOR_OK):
    return {"coordinates": {"gravityAlignment": {"status": status, "identification": "test"}}, "tracks": list(tracks)}


SUBJECTS = {"subjects": [{"id": 1, "kind": "human", "ground_contact": True},
                         {"id": 2, "kind": "human", "ground_contact": True},
                         {"id": 3, "kind": "vehicle", "ground_contact": True}]}


def masks(top_touching=(), subject_ids=(1,)):
    """Packed masks [frames, subjects, 8 rows, 2 packed bytes]; frames in top_touching have a pixel in row 0."""
    packed = np.zeros((FRAMES, len(subject_ids), 8, 2), dtype=np.uint8)
    for f in top_touching:
        packed[f, 0, 0, 0] = 0b10000000
    return packed, np.arange(FRAMES), np.asarray(subject_ids)


class EstimateTest(unittest.TestCase):
    def test_head_top_sets_the_scale_and_ignores_the_crop(self):
        for bottom in (0.0, 0.03, 0.06):                        # full body, knee crop, thigh crop: same answer
            result = es.estimate(tracking(track(top=0.13, bottom=bottom)), SUBJECTS, masks())
            self.assertAlmostEqual(result["metersPerUnit"], 1.75 / 0.13, places=3)
        cropped = es.estimate(tracking(track(top=0.13, bottom=0.03)), SUBJECTS, masks())["subjects"][0]
        self.assertAlmostEqual(cropped["visibleShareOfHeadHeight"], 0.769, places=2)
        self.assertEqual(cropped["framesUsed"], FRAMES)

    def test_raw_measurement_is_used_not_the_inflated_proxy(self):
        result = es.estimate(tracking(track(top=0.13, bottom=0.03)), SUBJECTS, masks())
        proxy_top = 0.03 + (0.10 * 1.1) / 2 + 0.10 / 2          # what centre + size/2 of the exported box would give
        self.assertGreater(proxy_top, 0.13)
        self.assertAlmostEqual(result["metersPerUnit"], 1.75 / 0.13, places=3)

    def test_frames_with_clipped_head_are_dropped(self):
        t = track(top=0.13)
        for sample in t["samples"][:55]:                        # a majority of frames: the head was cut off, looks shorter
            sample["rawMeasurementSize"][1] *= 0.5
            sample["rawMeasurementCenter"][1] -= sample["rawMeasurementSize"][1] / 2
        wrong = es.estimate(tracking(t), SUBJECTS, None)
        right = es.estimate(tracking(t), SUBJECTS, masks(top_touching=range(55)))
        self.assertAlmostEqual(right["metersPerUnit"], 1.75 / 0.13, places=3)
        self.assertEqual(right["subjects"][0]["framesDroppedHeadClipped"], 55)
        self.assertNotAlmostEqual(wrong["metersPerUnit"], right["metersPerUnit"], places=1)
        self.assertTrue(any("no masks given" in w for w in wrong["warnings"]))

    def test_only_human_ground_contact_subjects_count(self):
        vehicle = track(subject_id=3, top=0.5, bottom=0.0)
        result = es.estimate(tracking(track(), vehicle), SUBJECTS, masks())
        self.assertEqual([s["subjectId"] for s in result["subjects"]], [1])
        with self.assertRaises(es.Unavailable):
            es.estimate(tracking(vehicle), SUBJECTS, masks())

    def test_two_people_median_and_disagreement_warning(self):
        agree = es.estimate(tracking(track(1, top=0.13), track(2, top=0.135)), SUBJECTS, masks(subject_ids=(1, 2)))
        self.assertEqual(agree["warnings"], [])
        disagree = es.estimate(tracking(track(1, top=0.13), track(2, top=0.08)), SUBJECTS, masks(subject_ids=(1, 2)))
        self.assertTrue(any("disagree" in w for w in disagree["warnings"]))

    def test_unavailable_cases(self):
        with self.assertRaisesRegex(es.Unavailable, "floor"):
            es.estimate(tracking(track(), status="ground-unknown-first-camera-up-used"), SUBJECTS, masks())
        with self.assertRaisesRegex(es.Unavailable, "older pipeline"):
            es.estimate(tracking(track(with_raw=False)), SUBJECTS, masks())
        with self.assertRaisesRegex(es.Unavailable, "usable"):
            es.estimate(tracking(track(frames=5)), SUBJECTS, None)
        with self.assertRaisesRegex(es.Unavailable, "usable"):   # head clipped in almost every frame
            es.estimate(tracking(track()), SUBJECTS, masks(top_touching=range(FRAMES - 5)))
        with self.assertRaisesRegex(es.Unavailable, "below the floor"):
            es.estimate(tracking(track(top=-0.01, bottom=-0.1)), SUBJECTS, masks())

    def test_warnings_for_unsteady_height_and_feet_below_floor(self):
        wobbly = es.estimate(tracking(track(top=0.13, jitter=0.3)), SUBJECTS, masks())
        self.assertTrue(any("varies a lot" in w for w in wobbly["warnings"]))
        sunk = es.estimate(tracking(track(top=0.13, bottom=-0.05)), SUBJECTS, masks())
        self.assertTrue(any("below the floor" in w for w in sunk["warnings"]))

    def test_does_not_modify_its_input(self):
        doc = tracking(track())
        before = copy.deepcopy(doc)
        es.estimate(doc, SUBJECTS, masks())
        self.assertEqual(doc, before)


class CliTest(unittest.TestCase):
    def test_cli_writes_json_and_uses_exit_codes(self):
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            (tmp / "tracking.json").write_text(json.dumps(tracking(track(top=0.13))))
            (tmp / "subjects.json").write_text(json.dumps(SUBJECTS))
            np.savez(tmp / "masks.npz", masks_packed=masks()[0], frame_indices=masks()[1], subject_ids=masks()[2])
            base = ["--tracking", str(tmp / "tracking.json"), "--subjects", str(tmp / "subjects.json"),
                    "--masks", str(tmp / "masks.npz")]
            self.assertEqual(es.main(base + ["--output", str(tmp / "out" / "scale.json")]), 0)
            doc = json.loads((tmp / "out" / "scale.json").read_text())
            self.assertEqual((doc["kind"], doc["method"]), ("sceneScaleEstimate", "head-top-above-floor"))
            self.assertAlmostEqual(doc["metersPerUnit"], 13.4615, places=3)
            self.assertEqual(es.main(base + ["--human-height", "3"]), 2)
            (tmp / "tracking.json").write_text(json.dumps(tracking(track(), status="unsupported")))
            self.assertEqual(es.main(base), 4)
            self.assertEqual(es.main(["--tracking", str(tmp / "missing.json")]), 2)


if __name__ == "__main__":
    unittest.main()
