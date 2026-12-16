"""python3 -m unittest discover -s scripts/scene -p "test_*.py"   (from the repo root)"""
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_setup as cs  # noqa: E402


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class FileCheckTest(unittest.TestCase):
    def run_check(self, files: dict, manifest: dict, package: dict | None = None):
        with tempfile.TemporaryDirectory() as t:
            repo = Path(t)
            for name, text in files.items():
                (repo / name).parent.mkdir(parents=True, exist_ok=True)
                (repo / name).write_text(text)
            (repo / "package.json").write_text(json.dumps(package if package is not None else
                                                          {"scripts": {k: "x" for k in cs.REQUIRED_NPM_SCRIPTS}}))
            (repo / "m.json").write_text(json.dumps({"files": {k: digest(v) for k, v in manifest.items()}}))
            report = cs.Report()
            cs.check_files(report, repo, repo / "m.json")
            return report

    def test_identical_files_pass(self):
        self.assertEqual(self.run_check({"a.py": "1", "b/c.py": "2"}, {"a.py": "1", "b/c.py": "2"}).failed, 0)

    def test_missing_and_different_files_fail(self):
        self.assertEqual(self.run_check({"a.py": "1"}, {"a.py": "1", "gone.py": "2"}).failed, 1)
        self.assertEqual(self.run_check({"a.py": "edited"}, {"a.py": "1"}).failed, 1)

    def test_a_ttm_file_only_warns_when_ttm_is_not_checked(self):
        with tempfile.TemporaryDirectory() as t:
            repo = Path(t)
            (repo / "scripts" / "ttm").mkdir(parents=True)
            (repo / "scripts" / "ttm" / "shot.sh").write_text("edited")
            (repo / "package.json").write_text(json.dumps({"scripts": {k: "x" for k in cs.REQUIRED_NPM_SCRIPTS}}))
            (repo / "m.json").write_text(json.dumps({"files": {"scripts/ttm/shot.sh": digest("original")}}))
            report = cs.Report()
            cs.check_files(report, repo, repo / "m.json", paths=("vista4d", "long"))
            self.assertEqual((report.failed, report.warned), (0, 1))
            report = cs.Report()
            cs.check_files(report, repo, repo / "m.json", paths=("ttm",))
            self.assertEqual(report.failed, 1)

    def test_package_json_must_have_the_npm_scripts(self):
        self.assertEqual(self.run_check({}, {}, package={"scripts": {"test:node": "x"}}).failed, 1)

    def test_dotenv_parsing_never_needs_the_value_printed(self):
        with tempfile.TemporaryDirectory() as t:
            (Path(t) / ".env").write_text("export AI_GATEWAY_API_KEY='secret'\n# c\nNET2_CMD=/x/net2\n")
            self.assertEqual(cs.read_dotenv(Path(t)), {"AI_GATEWAY_API_KEY": "secret", "NET2_CMD": "/x/net2"})


class PathTest(unittest.TestCase):
    def capture(self, fn):
        import contextlib, io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            fn()
        return out.getvalue()

    def test_pi3_paths_need_only_work_root(self):
        with tempfile.TemporaryDirectory() as t:
            work = Path(t) / "work"
            work.mkdir()
            machine = Path(t) / "machine.json"
            machine.write_text(json.dumps({"work_root": str(work)}))       # no SpaTracker paths at all
            report = cs.Report()
            self.capture(lambda: cs.check_machine(report, machine, keys=("work_root",)))
            self.assertEqual(report.failed, 0)
            report = cs.Report()
            self.capture(lambda: cs.check_machine(report, machine))      # TTM needs them all
            self.assertGreater(report.failed, 0)

    def test_vista4d_and_long_checks(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            for rel in ("env.sh", "tools/run_pianist.py", "longvideo/tools/stable_v3/preprocess_driver.py",
                        "longvideo/tools/stable_v3/preprocess/prepare_stable_longvideo.py",
                        "longvideo/tools/stable_v3/preprocess/render_stable_longvideo.py",
                        "longvideo/tools/stable_v3/runner/longvideo_runner.py",
                        "longvideo/tools/stable_v3/runner/longvideo_qa.py"):
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text("")
            (root / "models" / "Pi3X").mkdir(parents=True)
            (root / "longvideo" / "runtime" / "repo").mkdir(parents=True)
            (root / "venv" / "bin").mkdir(parents=True)
            (root / "venv" / "bin" / "python").symlink_to(sys.executable)
            report = cs.Report()
            text = self.capture(lambda: cs.check_vista4d(report, root))
            # The fake venv's python is a link to this one; outside its own venv it may not see that venv's packages
            # (numpy included), so count whatever it reports missing: those must be the only failures.
            missing = [m for m in ("numpy", "cv2", "scipy", "OpenEXR") if "has " + m + " (missing)" in text]
            self.assertEqual(report.failed, len(missing))
            report = cs.Report()
            text = self.capture(lambda: cs.check_long(report, root))
            self.assertEqual(report.failed, 0)
            self.assertIn("is not writable", text) if report.warned else self.assertIn("is writable", text)
            (root / "longvideo" / "runtime" / "repo").rmdir()
            report = cs.Report()
            self.capture(lambda: cs.check_long(report, root))
            self.assertEqual(report.failed, 1)

    def test_temp_inside_someone_elses_folder_warns(self):
        import os
        old = os.environ.get("TMPDIR")
        try:
            os.environ["TMPDIR"] = "/media/external20/morteza_abolghasemi/vista4d/tmp"
            report = cs.Report()
            self.capture(lambda: cs.check_temp(report, user="arian_fathi"))
            self.assertEqual(report.warned, 1)
            os.environ["TMPDIR"] = "/media/external20/arian_fathi/work/tmp"
            report = cs.Report()
            self.capture(lambda: cs.check_temp(report, user="arian_fathi"))
            self.assertEqual(report.warned, 0)
        finally:
            if old is None:
                os.environ.pop("TMPDIR", None)
            else:
                os.environ["TMPDIR"] = old


if __name__ == "__main__":
    unittest.main()
