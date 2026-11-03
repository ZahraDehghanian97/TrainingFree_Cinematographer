#!/usr/bin/env python3
"""Is this machine ready to build scenes and make shots?  Read-only: it changes nothing and runs no model.

    python3 scripts/scene/check_setup.py [--machine machine.json] [--run-tests]

Four groups of checks, each line is  [ OK ] / [WARN] / [FAIL]:
  1. repo files   every file we delivered is present and byte-identical to the delivered version (sha256 from
                  scripts/scene/install_manifest.json). "DIFFERENT" means an older copy, an edited copy, or a copy damaged
                  in transfer - re-copy it from the delivery. package.json is checked for the npm scripts instead (you edit it).
  2. tools        python numpy, ffmpeg/ffprobe, node/npm, ts-node, nvidia-smi, the AI Gateway key in .env (never printed), NET2_CMD.
  3. machine      every path in machine.json exists (python, weights, sam3 source + checkpoint, handoff folder, work folder).
  4. TTM          the TTM root, its python, the two tool scripts and the Wan model folder.
--run-tests also runs the python unit tests of scripts/scene and scripts/ttm and `npm run test:node`.
Exit code 0 when nothing FAILED (warnings are allowed), 1 otherwise.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
REQUIRED_NPM_SCRIPTS = ("video:register", "video:prompt", "test:node")
MACHINE_PATHS = ("python", "frontend_weights", "tracker_weights", "sam2_source", "sam2_checkpoint", "sam3_source",
                 "sam3_checkpoint", "extra_site_packages", "handoff", "work_root")


class Report:
    def __init__(self):
        self.failed = 0
        self.warned = 0

    def ok(self, text):
        print(f"[ OK ] {text}")

    def warn(self, text):
        self.warned += 1
        print(f"[WARN] {text}")

    def fail(self, text):
        self.failed += 1
        print(f"[FAIL] {text}")


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def check_files(report: Report, repo: Path, manifest_path: Path) -> None:
    print("\n-- repo files")
    manifest = json.loads(manifest_path.read_text())["files"]
    bad = 0
    for relative, expected in sorted(manifest.items()):
        path = repo / relative
        if not path.is_file():
            report.fail(f"MISSING    {relative}")
            bad += 1
        elif sha256(path) != expected:
            report.fail(f"DIFFERENT  {relative}  (have {sha256(path)[:10]}, delivered {expected[:10]})")
            bad += 1
    if not bad:
        report.ok(f"all {len(manifest)} delivered files are present and identical")
    package = repo / "package.json"
    try:
        scripts = json.loads(package.read_text()).get("scripts", {})
        missing = [name for name in REQUIRED_NPM_SCRIPTS if name not in scripts]
        (report.fail if missing else report.ok)(
            f"package.json lacks the npm scripts: {', '.join(missing)}" if missing else "package.json has the required npm scripts")
    except (OSError, ValueError):
        report.fail("package.json cannot be read")


def read_dotenv(repo: Path) -> dict:
    values = {}
    path = repo / ".env"
    if path.is_file():
        for line in path.read_text().splitlines():
            match = re.match(r"^\s*(?:export\s+)?([A-Z_][A-Z0-9_]*)=(.*)$", line)
            if match:
                values[match.group(1)] = match.group(2).strip().strip("'\"")
    return values


def check_tools(report: Report, repo: Path) -> None:
    print("\n-- tools")
    report.ok(f"python {sys.version.split()[0]}")
    (report.ok if importlib.util.find_spec("numpy") else report.fail)("python module numpy")
    for tool in ("ffmpeg", "ffprobe", "node", "npm"):
        found = shutil.which(tool)
        (report.ok if found else report.fail)(f"{tool}: {found or 'not found on PATH'}")
    if shutil.which("node"):
        version = subprocess.run(["node", "-v"], capture_output=True, text=True).stdout.strip()
        major = int(re.sub(r"\D.*", "", version.lstrip("v")) or 0)
        (report.ok if major >= 22 else report.warn)(f"node {version}" + ("" if major >= 22 else " (22+ expected)"))
    tsnode = repo / "node_modules" / ".bin" / "ts-node"
    (report.ok if tsnode.exists() else report.fail)("node_modules/.bin/ts-node" + ("" if tsnode.exists() else " (run npm install)"))
    (report.ok if shutil.which("nvidia-smi") else report.warn)("nvidia-smi" + ("" if shutil.which("nvidia-smi") else " not found (no GPU wait)"))
    env = read_dotenv(repo)
    key = env.get("AI_GATEWAY_API_KEY") or os.environ.get("AI_GATEWAY_API_KEY")
    (report.ok if key else report.fail)("AI_GATEWAY_API_KEY is " + ("set" if key else "missing in .env and the environment"))
    net2 = env.get("NET2_CMD") or os.environ.get("NET2_CMD")
    if net2:
        (report.ok if os.access(net2, os.X_OK) else report.fail)(f"NET2_CMD {net2}" + ("" if os.access(net2, os.X_OK) else " is not executable"))
    else:
        report.warn("NET2_CMD is not set (fine on a machine with open internet)")


def check_machine(report: Report, machine_path: Path) -> None:
    print(f"\n-- machine settings ({machine_path})")
    try:
        machine = json.loads(machine_path.read_text())
    except (OSError, ValueError) as error:
        return report.fail(f"cannot read {machine_path}: {error}")
    for key in MACHINE_PATHS:
        value = machine.get(key)
        if value is None:
            (report.warn if key == "extra_site_packages" else report.fail)(f"{key} is not set")
        elif not Path(value).exists():
            report.fail(f"{key}: {value} does not exist")
        else:
            report.ok(f"{key}: {value}")
    handoff = Path(machine.get("handoff", ""))
    if handoff.is_dir():
        (report.ok if (handoff / "run_pipeline.py").is_file() else report.fail)("handoff contains run_pipeline.py")
    work = Path(machine.get("work_root", ""))
    if work.is_dir():
        (report.ok if os.access(work, os.W_OK) else report.fail)(f"work_root is writable")


def ttm_root(repo: Path) -> Path:
    if os.environ.get("TTM_ROOT"):
        return Path(os.environ["TTM_ROOT"])
    match = re.search(r'DEFAULT_TTM_ROOT\s*=\s*"([^"]+)"', (repo / "scripts/ttm/run_video_shot.py").read_text())
    return Path(match.group(1)) if match else Path("TTM")


def check_ttm(report: Report, repo: Path) -> None:
    root = ttm_root(repo)
    print(f"\n-- TTM ({root})")
    for relative in ("venv/bin/python", "tools/prepare_optimizer_view.py", "tools/run_pianist_experiment.py",
                     "models/Wan2.2-I2V-A14B-Diffusers"):
        (report.ok if (root / relative).exists() else report.fail)(relative + ("" if (root / relative).exists() else " is missing"))


def run_tests(report: Report, repo: Path, machine_path: Path) -> None:
    print("\n-- tests")
    env = dict(os.environ)
    try:
        env["HANDOFF"] = json.loads(machine_path.read_text())["handoff"]
    except (OSError, ValueError, KeyError):
        pass
    commands = [([sys.executable, "-m", "unittest", "discover", "-s", "scripts/scene", "-p", "test_*.py"], "scene tests"),
                ([sys.executable, "-m", "unittest", "discover", "-s", "scripts/ttm", "-p", "test_*.py"], "ttm tests"),
                (["npm", "run", "test:node"], "node tests")]
    for command, label in commands:
        result = subprocess.run(command, cwd=repo, env=env, capture_output=True, text=True)
        tail = (result.stderr or result.stdout).strip().splitlines()[-1:] or [""]
        (report.ok if result.returncode == 0 else report.fail)(f"{label}: {tail[0]}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--machine", type=Path, default=Path(os.environ.get("SCENE_MACHINE", REPO / "machine.json")))
    ap.add_argument("--manifest", type=Path, default=HERE / "install_manifest.json")
    ap.add_argument("--repo", type=Path, default=REPO)
    ap.add_argument("--run-tests", action="store_true")
    args = ap.parse_args(argv)
    report = Report()
    check_files(report, args.repo, args.manifest)
    check_tools(report, args.repo)
    check_machine(report, args.machine)
    check_ttm(report, args.repo)
    if args.run_tests:
        run_tests(report, args.repo, args.machine)
    print(f"\n{'ALL GOOD' if not report.failed else str(report.failed) + ' problem(s)'}"
          f"{f', {report.warned} warning(s)' if report.warned else ''}")
    return 0 if not report.failed else 1


if __name__ == "__main__":
    sys.exit(main())
