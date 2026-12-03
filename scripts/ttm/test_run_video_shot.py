"""python3 -m unittest discover -s scripts/ttm -p "test_*.py"   (from the repo root)

Exercises the driver's control flow with stub TTM tools: no GPU, no video, no network.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

DRIVER = Path(__file__).resolve().parent / "run_video_shot.py"

CONVERTER = '''
import argparse, json, os, sys
from pathlib import Path
p = argparse.ArgumentParser()
for name in ("--video", "--frontend", "--sidecar", "--trajectory", "--scene-registry", "--prompt-file", "--output",
             "--start", "--frames", "--fps", "--min-coverage"):
    p.add_argument(name)
p.add_argument("--strict-coverage", action="store_true")
a = p.parse_args()
if os.environ.get("STUB_CONVERTER_FAIL"):
    sys.exit("stub converter failure")
out = Path(a.output); out.mkdir(parents=True)
for f in ("first_frame.png", "motion_signal.mp4", "mask.mp4", "source_reference.mp4"):
    (out / f).write_bytes(b"x")
(out / "prompt.txt").write_text(Path(a.prompt_file).read_text())
import hashlib
(out / "manifest.json").write_text(json.dumps({"trajectory_sha256": hashlib.sha256(Path(a.trajectory).read_bytes()).hexdigest(), "valid_fraction_min": 0.2, "valid_fraction_mean": 0.6,
    "valid_fraction_final": 0.2, "warnings": ["low observed-pixel support: min 0.200"]}))
'''

RUNNER = '''
import argparse, os, sys
from pathlib import Path
p = argparse.ArgumentParser()
for name in ("--case", "--output-name", "--comparison-label", "--wait-free-mib", "--wait-timeout-hours"):
    p.add_argument(name)
a = p.parse_args()
case = Path(a.case)
(case / a.output_name).write_bytes(b"video")
(case / "comparison.mp4").write_bytes(b"cmp")
(case / "result.json").write_text("{\\"ok\\": true}")
if os.environ.get("STUB_RUNNER_FAIL_EARLY"):
    (case / "run.failure").write_text("boom"); sys.exit(1)
sys.exit(1)  # mimics the harmless PermissionError in the final grant_access step
'''


def build(root: Path, with_sources=True):
    repo, ttm = root / "repo", root / "ttm"
    scene = repo / "video" / "s1"
    (scene / "source").mkdir(parents=True)
    (scene / "environment").mkdir()
    shot = scene / "shots" / "x"
    shot.mkdir(parents=True)
    media = root / "media"
    media.mkdir()
    for name in ("clip.mp4", "frontend.npz"):
        (media / name).write_bytes(b"x")
    registry = {"sceneId": "s1", "metersPerTrackerUnitApplied": 10.0}
    if with_sources:
        registry["sources"] = {"video": str(media / "clip.mp4"), "frontend": str(media / "frontend.npz")}
    (scene / "scene.json").write_text(json.dumps(registry))
    (scene / "source" / "scene.tracking.json").write_text("{}")
    (scene / "environment" / "s1.json").write_text(json.dumps(
        {"entities": [{"id": "subject_1", "label": "Main man in brown coat"}]}))
    (shot / "csl.json").write_text(json.dumps({"sections": [{"actions": [
        {"id": "a", "movement": {"act": "arcRight", "targets": [{"id": "subject_1"}], "parameters": {"arcAngle": 20}}}]}]}))
    (shot / "trajectory.json").write_text("{}")
    (shot / "metadata.json").write_text(json.dumps({"warnings": ["lens drifts"], "options": {"autoLens": False}}))
    (shot / "llm.json").write_text(json.dumps({"models": {"director": "m"}}))
    tools = ttm / "tools"
    tools.mkdir(parents=True)
    (tools / "prepare_optimizer_view.py").write_text(CONVERTER)
    (tools / "run_pianist_experiment.py").write_text(RUNNER)
    (ttm / "venv" / "bin").mkdir(parents=True)
    (ttm / "venv" / "bin" / "python").symlink_to(sys.executable)
    (ttm / "experiments").mkdir()
    return repo, ttm, shot


def drive(repo, ttm, *extra, env=None):
    environment = dict(os.environ, **(env or {}))
    return subprocess.run([sys.executable, str(DRIVER), "--scene", "s1", "--shot", "x", "--repo", str(repo),
                           "--ttm-root", str(ttm), *extra], capture_output=True, text=True, env=environment)


class DriverTest(unittest.TestCase):
    def test_success_tolerates_grant_access_failure_and_records_everything(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, ttm, shot = build(Path(tmp))
            result = drive(repo, ttm)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            record = json.loads((shot / "run.json").read_text())
            self.assertEqual(record["status"], "ok")
            self.assertTrue(any("grant_access" in n for n in record["notes"]))
            self.assertIn("moves around the subject to the right", record["ttmPrompt"])
            self.assertEqual(record["llm"]["models"]["director"], "m")
            self.assertIn("lens drifts", record["warnings"])
            self.assertIn("converter: low observed-pixel support: min 0.200", record["warnings"])
            self.assertEqual([s["step"] for s in record["steps"]], ["ttm-prompt", "ttm-inputs", "ttm-generate"])
            self.assertTrue((ttm / "experiments" / "s1-x" / "ttm_s1-x.mp4").is_file())
            self.assertIn("trajectory.json", record["fileSha256"])

    def test_converter_failure_stops_before_ttm_and_is_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, ttm, shot = build(Path(tmp))
            result = drive(repo, ttm, env={"STUB_CONVERTER_FAIL": "1"})
            self.assertEqual(result.returncode, 1)
            record = json.loads((shot / "run.json").read_text())
            self.assertEqual((record["status"], record["failedStep"]), ("failed", "ttm-inputs"))
            self.assertNotIn("ttm-generate", [s["step"] for s in record["steps"]])

    def test_a_runner_that_fails_before_finishing_is_a_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, ttm, shot = build(Path(tmp))
            result = drive(repo, ttm, env={"STUB_RUNNER_FAIL_EARLY": "1"})
            self.assertEqual(result.returncode, 1)
            self.assertEqual(json.loads((shot / "run.json").read_text())["failedStep"], "ttm-generate")

    def test_preflight_requires_registered_sources_and_never_touches_ttm(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, ttm, shot = build(Path(tmp), with_sources=False)
            result = drive(repo, ttm)
            self.assertEqual(result.returncode, 1)
            self.assertIn("video:register", result.stderr)
            self.assertEqual(list((ttm / "experiments").iterdir()), [])

    def test_existing_case_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, ttm, shot = build(Path(tmp))
            (ttm / "experiments" / "s1-x").mkdir()
            (ttm / "experiments" / "s1-x" / "keep.txt").write_text("precious")
            result = drive(repo, ttm)
            self.assertEqual(result.returncode, 1)
            self.assertIn("already exists", result.stderr)
            self.assertEqual((ttm / "experiments" / "s1-x" / "keep.txt").read_text(), "precious")

    def test_resume_after_skip_ttm_reuses_inputs_and_rejects_a_changed_trajectory(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, ttm, shot = build(Path(tmp))
            self.assertEqual(drive(repo, ttm, "--skip-ttm").returncode, 0)
            inputs = ttm / "experiments" / "s1-x" / "input"
            marker = inputs.stat().st_mtime_ns
            self.assertEqual(drive(repo, ttm).returncode, 1)              # without --resume: refuses
            result = drive(repo, ttm, "--resume", env={"STUB_CONVERTER_FAIL": "1"})  # converter must not run again
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            record = json.loads((shot / "run.json").read_text())
            self.assertTrue(any("reused" in n for n in record["notes"]))
            self.assertIn("ttm-generate", [s["step"] for s in record["steps"]])
            self.assertNotIn("ttm-inputs", [s["step"] for s in record["steps"]])
            self.assertEqual(inputs.stat().st_mtime_ns, marker)
            (shot / "trajectory.json").write_text('{"changed": true}')
            result = drive(repo, ttm, "--resume")
            self.assertEqual(result.returncode, 1)
            self.assertIn("different trajectory", result.stderr)

    def test_resume_rejects_a_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, ttm, shot = build(Path(tmp))
            result = drive(repo, ttm, "--resume", "--prompt", "again")
            self.assertEqual(result.returncode, 1)
            self.assertIn("--resume reuses the existing shot", result.stderr)

    def test_proxy_environment_makes_node_use_it_for_the_llm_step(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, ttm, shot = build(Path(tmp))
            seen = Path(tmp) / "seen.txt"
            npm = Path(tmp) / "npm_stub.py"
            npm.write_text("import os, sys\nopen(%r, 'w').write(os.environ.get('NODE_USE_ENV_PROXY', 'unset'))\n" % str(seen))
            wrapper = Path(tmp) / "npm"
            wrapper.write_text("#!/bin/sh\nexec %s %s \"$@\"\n" % (sys.executable, npm))
            wrapper.chmod(0o755)
            env = {k: v for k, v in os.environ.items() if k != "NODE_USE_ENV_PROXY"}
            env["https_proxy"] = "http://proxy.invalid:3128"
            result = subprocess.run([sys.executable, str(DRIVER), "--scene", "s1", "--shot", "x", "--repo", str(repo),
                                     "--ttm-root", str(ttm), "--npm", str(wrapper), "--prompt", "p", "--skip-ttm"],
                                    capture_output=True, text=True, env=env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(seen.read_text(), "1")
            for key in ("https_proxy", "HTTPS_PROXY"):
                env.pop(key, None)
            seen.unlink()
            subprocess.run([sys.executable, str(DRIVER), "--scene", "s1", "--shot", "y", "--repo", str(repo),
                            "--ttm-root", str(ttm), "--npm", str(wrapper), "--prompt", "p", "--skip-ttm"],
                           capture_output=True, text=True, env=env)
            self.assertEqual(seen.read_text(), "unset")  # no proxy configured: the variable is left alone

    def test_skip_ttm_and_dry_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, ttm, shot = build(Path(tmp))
            result = drive(repo, ttm, "--skip-ttm")
            self.assertEqual(result.returncode, 0, result.stderr)
            record = json.loads((shot / "run.json").read_text())
            self.assertNotIn("ttm-generate", [s["step"] for s in record["steps"]])
        with tempfile.TemporaryDirectory() as tmp:
            repo, ttm, shot = build(Path(tmp))
            result = drive(repo, ttm, "--dry-run")
            self.assertEqual(result.returncode, 0)
            self.assertIn("prepare_optimizer_view.py", result.stdout)
            self.assertFalse((shot / "run.json").exists())


if __name__ == "__main__":
    unittest.main()
