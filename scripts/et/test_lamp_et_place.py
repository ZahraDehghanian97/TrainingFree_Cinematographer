"""LAMP placement on an E.T. scene: starts at E.T.'s first camera and converts back to E.T. format."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "competitors"))
import et_lib as el  # noqa: E402
import et_to_scene as ets  # noqa: E402
import lamp_et_place as lep  # noqa: E402
import test_et  # noqa: E402
import tfc_to_et as tte  # noqa: E402
from test_lamp_to_tfc import lamp_orbit  # noqa: E402


class PlaceTest(unittest.TestCase):
    def test_subject_and_world(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            et, sid, poses, char = test_et.synthetic_et(root)
            tpl = test_et.template_scene(root)
            env = json.loads((tpl / "environment" / "tpl.json").read_text())
            manifest = json.loads((tpl / "environment" / "manifest.json").read_text())
            scenes = root / "scenes"
            name = ets.write_scene(scenes, env, manifest, el.load_sample(et, sid), "pure")
            run = root / "lamp" / sid / "seed0"
            run.mkdir(parents=True)
            c2w, subject = lamp_orbit()
            np.savez(run / "lamp_path.npz", c2w=c2w, w2c=np.linalg.inv(c2w), subject=subject)
            (run / "run.json").write_text(json.dumps({"prompt": "orbit", "cameraChain": "relative"}))
            for mode in ("subject", "world"):
                lep.place_one(scenes / "video" / name, run, mode, f"lamp-caption-{mode}")
                back = tte.convert(scenes, sid, f"lamp-caption-{mode}")
                self.assertEqual(len(back), len(poses))
                # pinned to E.T.'s first camera, in E.T.'s own coordinates
                np.testing.assert_allclose(back[0, :3, :4], poses[0], atol=1e-6)
            meta = json.loads((scenes / "video" / name / "shots" / "lamp-caption-subject" / "metadata.json").read_text())
            self.assertEqual(meta["checks"]["manBehindCameraFrames"], 0)


if __name__ == "__main__":
    unittest.main()
