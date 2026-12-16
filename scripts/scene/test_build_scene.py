"""python3 -m unittest discover -s scripts/scene -p "test_*.py"   (from the repo root)

build_scene.py with a fake outside world: no GPU, no network, no npm. Ingest uses the real ffmpeg on a tiny clip.
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_scene as bs  # noqa: E402
import test_estimate_scale as tes  # noqa: E402
from test_propose_subjects import make_clip  # noqa: E402

MACHINE_CONFIG = {"python": "/venv/bin/python", "frontend_weights": "/w/f", "tracker_weights": "/w/t", "sam2_source": "/w/s2",
                  "sam2_checkpoint": "/w/s2.pt", "sam3_source": "/w/s3", "sam3_checkpoint": "/w/s3.pt", "gpu": 0,
                  "extra_site_packages": "/extra", "frontend_memory_gb": 22, "tracker_memory_gb": 22, "sam_memory_gb": 20,
                  "video": "/old/video.mp4", "subjects": "/old/subjects.json", "output_dir": "/old/run", "slug": "old",
                  "sam_device": "cuda"}


class FakeWorld:
    """Records every command and creates the files the real tools would create."""
    def __init__(self, repo: Path, tracking_status=tes.es.FLOOR_OK):
        self.repo, self.calls, self.sleeps = repo, [], 0
        self.gateway_up = True
        self.net2_calls = []
        self.oom_failures = 0
        self.hard_failure = False
        self.free_mib = [10**6]
        self.tracking_status = tracking_status
        self.phrase = "man in tan jacket"

    def services(self):
        s = bs.Services()
        s.run, s.gateway_answers, s.gpu_free_mib, s.sleep = self.run, self.answers, self.gpu, self.nap
        return s

    def answers(self, *a, **k):
        return self.gateway_up

    def gpu(self, gpu):
        return self.free_mib.pop(0) if len(self.free_mib) > 1 else self.free_mib[0]

    def nap(self, seconds):
        self.sleeps += 1
        if not self.gateway_up and self.net2_calls and self.net2_calls[-1].endswith("login"):
            self.gateway_up = True           # the route opens a little after login

    def kinds(self):
        return [self.kind(c) for c in self.calls]

    @staticmethod
    def kind(command):
        text = " ".join(str(c) for c in command)
        for name in ("ffmpeg", "propose_subjects.py", "run_pipeline_sam3.py", "video:register", "net2"):
            if name in text:
                return name
        return text.split()[0]

    def run(self, command, cwd=None, env=None, log=None):
        self.calls.append([str(c) for c in command])
        kind = self.kind(command)
        arg = lambda flag: str(command[[str(c) for c in command].index(flag) + 1])  # noqa: E731
        if kind == "ffmpeg":
            return bs.run_command(command)
        if kind == "net2":
            self.net2_calls.append(" ".join(str(c) for c in command))
            return 0, ""
        if kind == "propose_subjects.py":
            out = Path(arg("--out"))
            out.mkdir(parents=True, exist_ok=True)
            subjects = {"subjects": [{"id": 1, "name": "man", "label": "Man", "kind": "human", "ground_contact": True,
                                      "phrase": self.phrase + " " + arg("--prompt")[:5], "fallback_phrase": "man", "instances": "one"}]}
            (out / "subjects.json").write_text(json.dumps(subjects))
            (out / "subjects.proposal.json").write_text(json.dumps({"sceneDescription": "A man walks through ruins.",
                                                                    "subjectRef": "him"}))
            return 0, ""
        if kind == "run_pipeline_sam3.py":
            if self.hard_failure:
                return 1, "ValueError: something else broke"
            if self.oom_failures:
                self.oom_failures -= 1
                return 1, "torch.OutOfMemoryError: CUDA out of memory. Tried to allocate"
            config = json.loads(Path(arg("--config")).read_text())
            run = Path(config["output_dir"])
            (run / "scene").mkdir(parents=True, exist_ok=True)
            (run / "frontend").mkdir(exist_ok=True)
            (run / "segmentation").mkdir(exist_ok=True)
            (run / "scene" / "scene.environment.json").write_text("{}")
            (run / "scene" / "scene.tracking.json").write_text(
                json.dumps(tes.tracking(tes.track(top=0.13, bottom=0.03), status=self.tracking_status)))
            (run / "frontend" / "frontend.npz").write_bytes(b"x")
            packed, frames, ids = tes.masks()
            np.savez(run / "segmentation" / "masks.npz", masks_packed=packed, frame_indices=frames, subject_ids=ids)
            return 0, ""
        if kind == "video:register":
            scene = self.repo / "video" / arg("--scene")
            scene.mkdir(parents=True, exist_ok=True)
            (scene / "scene.json").write_text(json.dumps({"sceneId": arg("--scene"),
                                                          "metersPerTrackerUnitApplied": float(arg("--meters-per-unit")),
                                                          "description": arg("--description")}))
            return 0, ""
        raise AssertionError(f"unexpected command {command}")


class BuildSceneTest(unittest.TestCase):
    def setUp(self):
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmp_ctx.name)
        self.addCleanup(self.tmp_ctx.cleanup)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.old_repo, bs.REPO = bs.REPO, self.repo
        self.addCleanup(setattr, bs, "REPO", self.old_repo)
        os.environ.pop("NET2_CMD", None)
        if not make_clip(self.tmp / "film.mp4"):
            self.skipTest("no ffmpeg")
        self.machine = self.tmp / "machine.json"
        self.machine.write_text(json.dumps(dict({k: v for k, v in MACHINE_CONFIG.items() if k in bs.MACHINE_FROM_CONFIG},
                                                 handoff=str(self.tmp / "handoff"), work_root=str(self.tmp / "work"))))
        self.world = FakeWorld(self.repo)

    def build(self, *extra, world=None, scene="my-clip"):
        world = world or self.world
        before = len(world.calls)
        code = bs.main(["--scene", scene, "--video", str(self.tmp / "film.mp4"), "--prompt", "orbit the man",
                        "--machine", str(self.machine), *extra], services=world.services())
        return code, world.kinds()[before:]

    def scene_json(self, scene="my-clip"):
        return json.loads((self.repo / "video" / scene / "scene.json").read_text())

    def test_full_run_registers_scene_and_second_run_does_nothing(self):
        code, kinds = self.build()
        self.assertEqual(code, 0)
        self.assertEqual(kinds, ["ffmpeg", "propose_subjects.py", "run_pipeline_sam3.py", "video:register"])
        doc = self.scene_json()
        self.assertAlmostEqual(doc["metersPerTrackerUnitApplied"], 13.4615, places=3)
        self.assertEqual(doc["subjectRef"], "him")
        self.assertEqual(doc["scale"]["method"], "head-top-above-floor")
        self.assertEqual(doc["description"], "A man walks through ruins.")
        self.assertTrue(doc["pipelineRun"].endswith("run-1"))
        config = json.loads((self.tmp / "work" / "my-clip" / "config-run-1.json").read_text())
        self.assertEqual((config["sam_device"], config["slug"]), ("cuda", "my-clip"))
        self.assertNotIn("handoff", config)
        code, kinds = self.build()                         # nothing changed
        self.assertEqual((code, kinds), (0, []))

    def test_from_step_redoes_that_step_and_a_new_pipeline_run_keeps_the_old_one(self):
        self.build()
        code, kinds = self.build("--from", "scale")
        self.assertEqual((code, kinds), (0, ["video:register"]))      # scale runs in-process; the forced register step calls npm
        code, kinds = self.build("--from", "pipeline")
        self.assertEqual(kinds[0], "run_pipeline_sam3.py")
        work = self.tmp / "work" / "my-clip"
        self.assertTrue((work / "run-1").is_dir() and (work / "run-2").is_dir())
        self.assertTrue(self.scene_json()["pipelineRun"].endswith("run-2"))

    def test_changed_prompt_changes_subjects_and_starts_a_new_run(self):
        self.build()
        code, kinds = bs.main(["--scene", "my-clip", "--video", str(self.tmp / "film.mp4"), "--prompt", "dolly out slowly",
                               "--machine", str(self.machine)], services=self.world.services()), self.world.kinds()[4:]
        self.assertEqual(code, 0)
        self.assertEqual(kinds[:2], ["propose_subjects.py", "run_pipeline_sam3.py"])
        self.assertTrue((self.tmp / "work" / "my-clip" / "run-2").is_dir())
        self.assertTrue((self.tmp / "work" / "my-clip" / "run-1").is_dir())

    def test_out_of_memory_waits_and_resumes_but_other_failures_stop(self):
        self.world.oom_failures = 1
        code, kinds = self.build()
        self.assertEqual(code, 0)
        pipeline_calls = [c for c in self.world.calls if self.world.kind(c) == "run_pipeline_sam3.py"]
        self.assertEqual(len(pipeline_calls), 2)
        self.assertNotIn("--resume", pipeline_calls[0])
        broken = FakeWorld(self.repo)
        broken.hard_failure = True
        code, _ = self.build(world=broken, scene="other")
        self.assertEqual(code, 1)
        self.assertEqual(len([c for c in broken.calls if broken.kind(c) == "run_pipeline_sam3.py"]), 1)

    def test_waits_for_gpu_memory_before_the_pipeline(self):
        self.world.free_mib = [1000, 2000, 10**6]
        code, _ = self.build()
        self.assertEqual(code, 0)
        self.assertGreaterEqual(self.world.sleeps, 2)

    def test_no_floor_gives_exit_4_and_manual_factor_overrides(self):
        world = FakeWorld(self.repo, tracking_status="ground-unknown-first-camera-up-used")
        code, _ = self.build(world=world)
        self.assertEqual(code, 4)
        code, kinds = self.build("--meters-per-unit", "12.5", world=world)
        self.assertEqual(code, 0)
        self.assertEqual(kinds, ["video:register"])                  # earlier steps were kept
        self.assertEqual(self.scene_json()["metersPerTrackerUnitApplied"], 12.5)
        self.assertEqual(self.scene_json()["scale"]["method"], "manual")

    def test_review_stops_after_subjects(self):
        code, kinds = self.build("--review")
        self.assertEqual(code, 3)
        self.assertEqual(kinds, ["ffmpeg", "propose_subjects.py"])
        code, kinds = self.build()                                    # continues; subjects are not asked again
        self.assertEqual(code, 0)
        self.assertEqual(kinds, ["run_pipeline_sam3.py", "video:register"])

    def test_network_session_policy(self):
        code, _ = self.build()
        self.assertEqual((code, self.world.net2_calls), (0, []))     # gateway answered: net2 never touched
        os.environ["NET2_CMD"] = "/x/net2"
        self.addCleanup(os.environ.pop, "NET2_CMD", None)
        down = FakeWorld(self.repo)
        down.gateway_up = False
        code, _ = self.build(world=down, scene="second")
        self.assertEqual(code, 0)
        self.assertEqual(down.net2_calls, ["/x/net2 login", "/x/net2 logout"])
        os.environ.pop("NET2_CMD")
        offline = FakeWorld(self.repo)
        offline.gateway_up = False
        code, _ = self.build(world=offline, scene="third")
        self.assertEqual(code, 1)

    def test_input_errors_and_dry_run(self):
        for scene in ("Bad Name", "x_y", "a" * 80):
            self.assertEqual(bs.main(["--scene", scene, "--video", "v.mp4", "--machine", str(self.machine)]), 2)
        self.assertEqual(bs.main(["--scene", "ok", "--video", str(self.tmp / "missing.mp4"), "--machine", str(self.machine)],
                                 services=self.world.services()), 2)
        self.assertEqual(bs.main(["--scene", "ok", "--video", "v.mp4", "--machine", str(self.tmp / "nope.json")]), 2)
        self.assertEqual(bs.main(["--scene", "ok", "--video", "v.mp4", "--machine", str(self.machine), "--seconds", "0"]), 2)
        self.assertEqual(bs.main(["--scene", "ok", "--video", "v.mp4", "--machine", str(self.machine), "--dry-run"]), 0)
        self.assertFalse((self.tmp / "work" / "ok").exists())

    def test_exact_frame_cut(self):
        """--frames N gives exactly N frames (the test film: 2 s at 10 fps); too few frames left is refused."""
        code, kinds = self.build("--frames", "7", scene="cut")
        self.assertEqual(code, 0)
        ffmpeg = [c for c in self.world.calls if self.world.kind(c) == "ffmpeg"][-1]
        self.assertEqual(ffmpeg[ffmpeg.index("-frames:v") + 1], "7")
        self.assertNotIn("-t", ffmpeg)
        clip = self.tmp / "work" / "cut" / "clip.mp4"
        self.assertEqual(bs.Scene.count_frames(SimpleNamespace(clip=clip)), 7)
        code, kinds = self.build("--frames", "7", scene="cut")
        self.assertEqual((code, kinds), (0, []))                      # unchanged: nothing reruns
        code, _ = self.build("--frames", "40", "--start", "1", scene="short")
        self.assertEqual(code, 2)                                     # only 10 frames after 1 s
        self.assertEqual(bs.main(["--scene", "ok", "--video", "v.mp4", "--machine", str(self.machine),
                                  "--frames", "49", "--seconds", "2"]), 2)

    def test_init_machine_copies_only_machine_settings(self):
        config = self.tmp / "config.json"
        config.write_text(json.dumps(MACHINE_CONFIG))
        out = self.tmp / "m2.json"
        self.assertEqual(bs.main(["--init-machine-from", str(config), "--machine", str(out),
                                  "--handoff", str(self.tmp / "h"), "--work-root", str(self.tmp / "w")]), 0)
        machine = json.loads(out.read_text())
        for key in ("video", "subjects", "output_dir", "slug", "sam_device"):
            self.assertNotIn(key, machine)
        self.assertEqual(machine["sam3_version"], "sam3")
        self.assertEqual(machine["handoff"], str((self.tmp / "h").resolve()))
        self.assertEqual(bs.main(["--init-machine-from", str(config), "--machine", str(out)]), 2)   # needs --handoff etc.


if __name__ == "__main__":
    unittest.main()
