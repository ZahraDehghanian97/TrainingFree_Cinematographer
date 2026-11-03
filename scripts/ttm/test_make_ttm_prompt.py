"""python3 -m unittest scripts/ttm/test_make_ttm_prompt.py   (from the repo root)"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import make_ttm_prompt as m  # noqa: E402

ENV = {"entities": [{"id": "subject_1", "label": "Main man in brown coat"}, {"id": "static_floor"}]}
CSL = {"sections": [{"actions": [
    {"id": "a", "movement": {"act": "arcRight", "targets": [{"id": "subject_1", "description": "Main man in brown coat"}],
                             "parameters": {"arcAngle": 25}}},
    {"id": "b", "movement": {"act": "dollyIn", "targets": [{"id": "subject_1"}], "parameters": {"distance": 2}}},
]}]}


class PromptTest(unittest.TestCase):
    def test_scene_description_falls_back_to_subject_labels(self):
        self.assertEqual(m.scene_description({}, ENV), "A cinematic live-action shot of main man in brown coat")

    def test_registry_description_wins(self):
        self.assertEqual(m.scene_description({"description": "A pianist on a road. "}, ENV), "A pianist on a road")

    def test_numeric_style_keeps_angles_targets_and_order(self):
        text = m.build_prompt({}, ENV, CSL, style="numeric")
        self.assertIn("the camera arcs to the right around main man in brown coat by about 25 degrees, "
                      "then the camera dollies in toward main man in brown coat for about 2 metres", text)

    def test_soft_style_has_no_digits_and_follows_reference_layout(self):
        text = m.build_prompt({"description": "A wounded man walks through a ruined street.", "subjectRef": "him"}, ENV, CSL)
        self.assertFalse(any(c.isdigit() for c in text))
        self.assertTrue(text.startswith("A wounded man walks through a ruined street. Preserve the man's appearance"))
        self.assertIn("The camera gently moves around him to the right, then the camera dollies in toward him, "
                      "revealing a different perspective of the same scene.", text)
        self.assertTrue(text.endswith("natural lighting."))

    def test_none_style_omits_camera(self):
        text = m.build_prompt({}, ENV, CSL, style="none")
        self.assertNotIn("camera", text)

    def test_full_circle_and_unknown_movement(self):
        csl = {"sections": [{"actions": [{"id": "x", "movement": {"act": "orbit", "targets": [], "parameters": {"arcAngle": 360}}}]}]}
        self.assertIn("moves all the way around the subject", m.build_prompt({}, ENV, csl))
        self.assertIn("orbits around the subject in a full circle", m.build_prompt({}, ENV, csl, style="numeric"))
        csl["sections"][0]["actions"][0]["movement"]["act"] = "newMove"
        self.assertIn("The camera newMove.", m.build_prompt({}, ENV, csl))

    def test_degree_words(self):
        self.assertEqual([m.degree_word(v) for v in (5, 25, 60, 180, 360, None)],
                         ["slightly", "gently", "steadily", "widely", "all the way", "smoothly"])

    def test_empty_csl(self):
        self.assertIn("The camera stays steady.", m.build_prompt({}, ENV, {"sections": []}))


if __name__ == "__main__":
    unittest.main()
