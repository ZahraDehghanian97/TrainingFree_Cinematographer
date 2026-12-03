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

    def test_package_json_must_have_the_npm_scripts(self):
        self.assertEqual(self.run_check({}, {}, package={"scripts": {"test:node": "x"}}).failed, 1)

    def test_dotenv_parsing_never_needs_the_value_printed(self):
        with tempfile.TemporaryDirectory() as t:
            (Path(t) / ".env").write_text("export AI_GATEWAY_API_KEY='secret'\n# c\nNET2_CMD=/x/net2\n")
            self.assertEqual(cs.read_dotenv(Path(t)), {"AI_GATEWAY_API_KEY": "secret", "NET2_CMD": "/x/net2"})


if __name__ == "__main__":
    unittest.main()
