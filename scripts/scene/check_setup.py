#!/usr/bin/env python3
"""Is this machine ready to build scenes and make shots?  Read-only: it changes nothing and runs no model.

    python3 scripts/scene/check_setup.py [--path vista4d|long|ttm|all] [--machine machine.json] [--run-tests]

The pipelines need different things, and --path checks only what the chosen ones use (default: all):

  path      what it is                                           needs
  vista4d   single shots: new_clip.py (Pi3X scene), run_vista4d_shot.py
                                                                 Vista4D install (its venv with cv2, scipy, OpenEXR;
                                                                 tools/run_pianist.py; the Pi3X model), machine.json
                                                                 work_root only
  long      10 s shots: new_clip.py --long, merge_windows.py, run_long_shot.py
                                                                 everything of vista4d + Morteza's long-video tools
                                                                 (preprocess/, runner/, preprocess_driver.py), his
                                                                 runtime repo; write access to longvideo/runs/ for NEW
                                                                 clips (a warning: existing runs work without it)
  ttm       TTM shots: scripts/ttm (SpaTracker + SAM 3 scene builder, VLM)
                                                                 every machine.json path (SpaTracker/SAM weights and
                                                                 sources, handoff, work_root), the TTM root and its Wan
                                                                 model. Only TTM still uses SpaTracker, the separate
                                                                 SAM 3 run and the VLM: Vista4D shots do not.

Always checked: repo files (every delivered file present and byte-identical, from install_manifest.json; package.json
for the npm scripts), node/npm/ts-node, ffmpeg, the AI Gateway key in .env (never printed), NET2_CMD, nvidia-smi, and
that the temp folder is not inside someone else's folder (Morteza's env.sh points TMPDIR at his).
Each line is [ OK ] / [WARN] / [FAIL]. --run-tests also runs the unit tests of the chosen paths (with the Vista4D
python for vista4d/long). Exit code 0 when nothing FAILED (warnings are allowed), 1 otherwise.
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
PATHS = ("vista4d", "long", "ttm")
DEFAULT_VISTA4D_ROOT = "/media/external20/morteza_abolghasemi/vista4d"
PERSONAL_ROOT = "/media/external20"          # each user has a folder under it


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


def check_files(report: Report, repo: Path, manifest_path: Path, paths=PATHS) -> None:
    """A file of a pipeline that is not being checked (scripts/ttm/ when TTM is not chosen) only warns."""
    print("\n-- repo files")
    manifest = json.loads(manifest_path.read_text())["files"]
    bad = 0
    for relative, expected in sorted(manifest.items()):
        path = repo / relative
        flag = report.fail if "ttm" in paths or not relative.startswith("scripts/ttm/") else report.warn
        if not path.is_file():
            flag(f"MISSING    {relative}")
            bad += 1
        elif sha256(path) != expected:
            flag(f"DIFFERENT  {relative}  (have {sha256(path)[:10]}, delivered {expected[:10]})")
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


def check_machine(report: Report, machine_path: Path, keys=MACHINE_PATHS) -> None:
    print(f"\n-- machine settings ({machine_path})")
    try:
        machine = json.loads(machine_path.read_text())
    except (OSError, ValueError) as error:
        return report.fail(f"cannot read {machine_path}: {error}")
    for key in keys:
        value = machine.get(key)
        if value is None:
            (report.warn if key == "extra_site_packages" else report.fail)(f"{key} is not set")
        elif not Path(value).exists():
            report.fail(f"{key}: {value} does not exist")
        else:
            report.ok(f"{key}: {value}")
    handoff = Path(machine.get("handoff", ""))
    if "handoff" in keys and handoff.is_dir():
        (report.ok if (handoff / "run_pipeline.py").is_file() else report.fail)("handoff contains run_pipeline.py")
    work = Path(machine.get("work_root", ""))
    if work.is_dir():
        (report.ok if os.access(work, os.W_OK) else report.fail)(f"work_root is writable")


def check_temp(report: Report, user: str | None = None) -> None:
    """The temp folder must not be inside another user's folder (Morteza's env.sh sets TMPDIR to his)."""
    import tempfile
    temp = Path(os.environ.get("TMPDIR") or tempfile.gettempdir()).resolve()
    user = user or os.environ.get("USER", "")
    parts = temp.parts
    root = Path(PERSONAL_ROOT).parts
    if parts[:len(root)] == root and len(parts) > len(root) and parts[len(root)] != user:
        report.warn(f"temp folder {temp} is inside {parts[len(root)]}'s folder: export TMPDIR=<your folder>/tmp "
                    "after sourcing env.sh")
    else:
        report.ok(f"temp folder {temp}")


def vista4d_root() -> Path:
    return Path(os.environ.get("VISTA4D_ROOT", DEFAULT_VISTA4D_ROOT))


def check_vista4d(report: Report, root: Path) -> None:
    print(f"\n-- Vista4D ({root}): single shots, Pi3X scenes")
    python = root / "venv" / "bin" / "python"
    for label, path in (("venv python", python), ("env.sh", root / "env.sh"),
                        ("tools/run_pianist.py", root / "tools" / "run_pianist.py"), ("Pi3X model", root / "models" / "Pi3X")):
        (report.ok if path.exists() else report.fail)(f"{label}" + ("" if path.exists() else f" missing: {path}"))
    if python.exists():
        for module in ("numpy", "cv2", "scipy", "OpenEXR"):
            found = subprocess.run([str(python), "-c", f"import {module}"], capture_output=True).returncode == 0
            (report.ok if found else report.fail)(f"Vista4D python has {module}" + ("" if found else " (missing)"))


def check_long(report: Report, root: Path) -> None:
    tools = root / "longvideo" / "tools" / "stable_v3"
    print(f"\n-- long video ({tools})")
    for relative in ("preprocess_driver.py", "preprocess/prepare_stable_longvideo.py",
                     "preprocess/render_stable_longvideo.py", "runner/longvideo_runner.py", "runner/longvideo_qa.py"):
        path = tools / relative
        (report.ok if path.is_file() else report.fail)(relative + ("" if path.is_file() else " is missing"))
    runtime = root / "longvideo" / "runtime" / "repo"
    (report.ok if runtime.is_dir() else report.fail)(f"runtime repo {runtime}" + ("" if runtime.is_dir() else " is missing"))
    runs = root / "longvideo" / "runs"
    writable = runs.is_dir() and os.access(runs, os.W_OK)
    (report.ok if writable else report.warn)(f"{runs} " + ("is writable" if writable else
                                             "is not writable: existing raw runs work, NEW long clips need it"))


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


def run_tests(report: Report, repo: Path, machine_path: Path, paths=PATHS) -> None:
    print("\n-- tests")
    env = dict(os.environ)
    try:
        env["HANDOFF"] = json.loads(machine_path.read_text())["handoff"]
    except (OSError, ValueError, KeyError):
        pass
    vpython = vista4d_root() / "venv" / "bin" / "python"
    vpython = str(vpython) if vpython.exists() else sys.executable
    commands = [([sys.executable, "-m", "unittest", "discover", "-s", "scripts/scene", "-p", "test_*.py"], "scene tests"),
                (["npm", "run", "test:node"], "node tests")]
    if "ttm" in paths:
        commands.append(([sys.executable, "-m", "unittest", "discover", "-s", "scripts/ttm", "-p", "test_*.py"], "ttm tests"))
    if "vista4d" in paths or "long" in paths:
        commands.append(([vpython, "-m", "unittest", "discover", "-s", "scripts/vista4d", "-p", "test_*.py"], "vista4d tests"))
    if "long" in paths:
        commands.append(([vpython, "-m", "unittest", "discover", "-s", "scripts/longvideo", "-p", "test_*.py"], "long-video tests"))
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
    ap.add_argument("--path", choices=(*PATHS, "all"), default="all",
                    help="check only what this pipeline needs (default all)")
    args = ap.parse_args(argv)
    paths = PATHS if args.path == "all" else (("vista4d", "long") if args.path == "long" else (args.path,))
    report = Report()
    print(f"checking: {', '.join(paths)}")
    check_files(report, args.repo, args.manifest, paths)
    check_tools(report, args.repo)
    check_temp(report)
    if "ttm" in paths:
        check_machine(report, args.machine)                       # TTM needs every machine path
    else:
        check_machine(report, args.machine, keys=("work_root",))  # the Pi3X paths need only work_root
    if "vista4d" in paths:
        check_vista4d(report, vista4d_root())
    if "long" in paths:
        check_long(report, vista4d_root())
    if "ttm" in paths:
        check_ttm(report, args.repo)
    if args.run_tests:
        run_tests(report, args.repo, args.machine, paths)
    print(f"\n{'ALL GOOD' if not report.failed else str(report.failed) + ' problem(s)'}"
          f"{f', {report.warned} warning(s)' if report.warned else ''}")
    return 0 if not report.failed else 1


if __name__ == "__main__":
    sys.exit(main())
