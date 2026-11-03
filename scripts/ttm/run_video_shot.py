#!/usr/bin/env python3
"""One command from a text prompt to a TTM video for a registered video scene.

    prompt --video:prompt--> trajectory --make_ttm_prompt--> text prompt --prepare_optimizer_view--> TTM inputs
           --run_pianist_experiment (queued on a free GPU)--> video      + run.json (everything needed to reproduce it)

Run from the repo root, on the machine that has the TTM checkout and a GPU:

    python3 scripts/ttm/run_video_shot.py --scene the-pianist --shot arc-a --auto-lens \\
        --prompt "Slowly orbit the pianist to his right, then settle on a close frame."

Typical variants
  --skip-llm   (omit --prompt)  reuse an existing video/<scene>/shots/<shot>/ made elsewhere, e.g. on a machine with
               internet (copy the folder over first). The LLM stage is the only part that needs the network.
  --skip-ttm   stop after the TTM inputs are built, to inspect contact_sheet.png and manifest.json first.
  --resume     continue a shot whose case folder already exists (e.g. after --skip-ttm): the TTM inputs are reused when
               their manifest belongs to the current trajectory, otherwise the run stops; then TTM generation runs.
  --dry-run    print every command without running anything.

Needs: scene registered with `--video` and `--frontend` (npm run video:register ...), TTM_ROOT (or --ttm-root).
The supervisor's runner renders exactly 81 frames at 16 fps (5.0 s), so the shot length is fixed to 5.0 s.
Outputs: <ttm-root>/experiments/<scene>-<shot>/{input/, <scene>-<shot>.mp4, comparison.mp4, ...} and
video/<scene>/shots/<shot>/run.json.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

FRAMES, FPS, SHOT_SECONDS = 81, 16, 5.0
DEFAULT_TTM_ROOT = "/media/external20/morteza_abolghasemi/TTM"
HERE = Path(__file__).resolve().parent


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_json(path: Path, default=None):
    if not path.is_file():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


class StepFailed(Exception):
    def __init__(self, step: str, message: str):
        super().__init__(f"{step}: {message}")
        self.step = step


class Runner:
    """Runs commands, streams their output to the console and to a log file, records timings."""

    def __init__(self, dry_run: bool):
        self.dry_run = dry_run
        self.steps: list[dict] = []

    def run(self, step: str, command: list[str], *, cwd: Path, log: Path | None = None, env=None,
            tolerate=None) -> int:
        printable = " ".join(shlex.quote(part) for part in command)
        print(f"\n=== {step}: {printable}", flush=True)
        record = {"step": step, "command": printable, "started_utc": now()}
        self.steps.append(record)
        if self.dry_run:
            record["dry_run"] = True
            return 0
        started = time.monotonic()
        log_file = None
        if log is not None:
            log.parent.mkdir(parents=True, exist_ok=True)
            log_file = log.open("a", encoding="utf-8")
        try:
            process = subprocess.Popen(command, cwd=str(cwd), env=env, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, text=True, errors="replace")
            assert process.stdout is not None
            for line in process.stdout:
                sys.stdout.write(line)
                if log_file:
                    log_file.write(line)
            code = process.wait()
        finally:
            if log_file:
                log_file.close()
        record.update(seconds=round(time.monotonic() - started, 1), returncode=code)
        if code != 0 and not (tolerate and tolerate(code)):
            raise StepFailed(step, f"exit status {code} (see the log above)")
        return code


def ttm_result_ok(case: Path, output_name: str) -> bool:
    """The runner's final `grant_access` step fails for non-owners of the TTM root; the video is already done by then."""
    return ((case / "result.json").is_file() and (case / output_name).is_file()
            and (case / "comparison.mp4").is_file() and not (case / "run.failure").exists())


def collect_warnings(shot_dir: Path, manifest: dict | None) -> list[str]:
    warnings = list((read_json(shot_dir / "metadata.json", {}) or {}).get("warnings", []))
    warnings += [f"converter: {w}" for w in (manifest or {}).get("warnings", [])]
    return warnings


def build_run_record(*, scene: str, shot: str, status: str, failed_step: str | None, args: dict, shot_dir: Path,
                     case: Path, runner_steps: list[dict], started: str, notes: list[str], repo: Path) -> dict:
    metadata = read_json(shot_dir / "metadata.json", {}) or {}
    llm = read_json(shot_dir / "llm.json")
    manifest = read_json(case / "input" / "manifest.json")
    files = {name: sha256(shot_dir / name) for name in
             ("prompt.txt", "director-draft.json", "csl.json", "binding.json", "timeline.json", "trajectory.json",
              "keyframes.json", "ttm_prompt.txt") if (shot_dir / name).is_file()}
    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True)
    return {
        "schemaVersion": "1.0", "kind": "videoShotRun", "scene": scene, "shot": shot,
        "status": status, "failedStep": failed_step, "startedUtc": started, "finishedUtc": now(),
        "host": platform.node(), "repoCommit": commit.stdout.strip() or None,
        "arguments": args,
        "prompt": (shot_dir / "prompt.txt").read_text(encoding="utf-8").strip() if (shot_dir / "prompt.txt").is_file() else None,
        "ttmPrompt": (shot_dir / "ttm_prompt.txt").read_text(encoding="utf-8").strip() if (shot_dir / "ttm_prompt.txt").is_file() else None,
        "llm": llm,
        "shotMetadata": {k: metadata.get(k) for k in ("options", "sourceCamera", "lensRangeDegrees", "startPinErrorMeters",
                                                      "lensInjectedActionIds", "metersPerTrackerUnitApplied")},
        "converter": None if manifest is None else {
            k: manifest.get(k) for k in ("valid_fraction_min", "valid_fraction_mean", "valid_fraction_final",
                                         "fov_y_degrees", "start_anchor", "scene_window_seconds")},
        "ttm": {"case": str(case), "settings": read_json(case / "settings.json"), "result": read_json(case / "result.json")},
        "warnings": collect_warnings(shot_dir, manifest),
        "notes": notes,
        "fileSha256": files,
        "steps": runner_steps,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--scene", required=True)
    parser.add_argument("--shot", required=True)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--prompt")
    group.add_argument("--prompt-file", type=Path)
    parser.add_argument("--auto-lens", action="store_true", help="hold the source lens (see npm run video:prompt)")
    parser.add_argument("--start", type=float, default=0.0, help="start time inside the source clip (seconds)")
    parser.add_argument("--prompt-style", choices=["soft", "numeric", "none"], default="soft",
                        help="TTM text prompt camera wording: soft (default), numeric (angles), none (no camera sentence)")
    parser.add_argument("--extra-prompt", default="", help="extra sentence appended to the TTM text prompt")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="repo root (default: current directory)")
    parser.add_argument("--ttm-root", type=Path, default=Path(os.environ.get("TTM_ROOT", DEFAULT_TTM_ROOT)))
    parser.add_argument("--ttm-python", type=Path, help="default: <ttm-root>/venv/bin/python")
    parser.add_argument("--npm", default="npm")
    parser.add_argument("--min-coverage", type=float, default=0.25)
    parser.add_argument("--strict-coverage", action="store_true")
    parser.add_argument("--gpu-wait-mib", type=int, default=40960, help="queue until a GPU has this much free memory")
    parser.add_argument("--wait-timeout-hours", type=float, default=24)
    parser.add_argument("--skip-ttm", action="store_true", help="stop after building the TTM inputs")
    parser.add_argument("--resume", action="store_true", help="reuse an existing case folder / TTM inputs of this shot")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    repo = args.repo.resolve()
    scene_dir = repo / "video" / args.scene
    shot_dir = scene_dir / "shots" / args.shot
    ttm_root = args.ttm_root.resolve()
    ttm_python = args.ttm_python or ttm_root / "venv" / "bin" / "python"
    case_name = f"{args.scene}-{args.shot}"
    case = ttm_root / "experiments" / case_name
    output_name = f"ttm_{case_name}.mp4"
    started = now()
    runner = Runner(args.dry_run)
    notes: list[str] = []
    env = dict(os.environ)
    if (env.get("https_proxy") or env.get("HTTPS_PROXY")) and "NODE_USE_ENV_PROXY" not in env:
        # Node's fetch (used by the AI SDK) ignores http(s)_proxy unless told otherwise; curl and npm honour it.
        env["NODE_USE_ENV_PROXY"] = "1"
        notes.append("NODE_USE_ENV_PROXY=1 set for the LLM step (a proxy is configured)")

    registry = read_json(scene_dir / "scene.json")
    failed_step = None
    try:
        # ---- preflight: fail early, before any LLM money or GPU queue time is spent
        if registry is None:
            raise StepFailed("preflight", f"{scene_dir / 'scene.json'} not found (run npm run video:register)")
        sources = registry.get("sources") or {}
        video, frontend = sources.get("video"), sources.get("frontend")
        if not video or not frontend:
            raise StepFailed("preflight", "scene.json has no sources; run: npm run video:register -- --scene "
                             f"{args.scene} --video <mp4> --frontend <frontend.npz>")
        sidecar = scene_dir / "source" / "scene.tracking.json"
        for label, path in (("video", Path(video)), ("frontend.npz", Path(frontend)), ("tracking sidecar", sidecar),
                            ("TTM runner", ttm_root / "tools" / "run_pianist_experiment.py"),
                            ("TTM converter", ttm_root / "tools" / "prepare_optimizer_view.py")):
            if not args.dry_run and not os.access(path, os.R_OK):
                raise StepFailed("preflight", f"{label} not readable: {path}")
        if not args.dry_run and not os.access(ttm_python, os.X_OK):
            raise StepFailed("preflight", f"TTM python not executable: {ttm_python}")
        if case.exists() and any(case.iterdir()) and not args.dry_run and not args.resume:
            raise StepFailed("preflight", f"{case} already exists; choose another --shot name, or pass --resume to "
                             "continue this shot (nothing is overwritten)")
        if args.resume and (args.prompt or args.prompt_file):
            raise StepFailed("preflight", "--resume reuses the existing shot; do not pass --prompt")
        if not (args.prompt or args.prompt_file) and not (shot_dir / "trajectory.json").is_file():
            raise StepFailed("preflight", f"no --prompt and no existing {shot_dir / 'trajectory.json'}")

        # ---- 1. prompt -> trajectory (the only step that needs the network)
        if args.prompt or args.prompt_file:
            command = [args.npm, "run", "video:prompt", "--", "--scene", args.scene, "--shot", args.shot,
                       "--start", str(args.start), "--shot-seconds", str(SHOT_SECONDS)]
            command += ["--prompt", args.prompt] if args.prompt else ["--prompt-file", str(args.prompt_file)]
            if args.auto_lens:
                command.append("--auto-lens")
            runner.run("llm-trajectory", command, cwd=repo, log=shot_dir / "driver_llm.log", env=env)
        else:
            notes.append("LLM stage skipped: reused the existing shot folder")

        # ---- 2. TTM text prompt from the scene + CSL
        command = [sys.executable, str(HERE / "make_ttm_prompt.py"), "--scene-dir", str(scene_dir), "--shot", args.shot,
                   "--style", args.prompt_style]
        if args.extra_prompt:
            command += ["--extra", args.extra_prompt]
        runner.run("ttm-prompt", command, cwd=repo)

        # ---- 3. optimizer trajectory -> TTM conditioning
        inputs = case / "input"
        command = [str(ttm_python), str(ttm_root / "tools" / "prepare_optimizer_view.py"),
                   "--video", video, "--frontend", frontend, "--sidecar", str(sidecar),
                   "--trajectory", str(shot_dir / "trajectory.json"), "--scene-registry", str(scene_dir / "scene.json"),
                   "--prompt-file", str(shot_dir / "ttm_prompt.txt"), "--output", str(inputs),
                   "--start", str(args.start), "--frames", str(FRAMES), "--fps", str(FPS),
                   "--min-coverage", str(args.min_coverage)]
        if args.strict_coverage:
            command.append("--strict-coverage")
        manifest = read_json(inputs / "manifest.json")
        if args.resume and manifest is not None:
            if manifest.get("trajectory_sha256") != sha256(shot_dir / "trajectory.json"):
                raise StepFailed("ttm-inputs", f"{inputs / 'manifest.json'} was built from a different trajectory; "
                                 "use another --shot name")
            notes.append("TTM inputs reused (--resume): manifest matches the current trajectory")
            print("\n=== ttm-inputs: reused (manifest matches the current trajectory)", flush=True)
        else:
            runner.run("ttm-inputs", command, cwd=ttm_root, log=case / "driver_inputs.log", env=env)

        # ---- 4. queued TTM generation
        if args.skip_ttm:
            notes.append("TTM generation skipped (--skip-ttm)")
        else:
            command = [str(ttm_python), str(ttm_root / "tools" / "run_pianist_experiment.py"), "--case", str(case),
                       "--output-name", output_name, "--comparison-label", f"4D projection ({case_name})"[:80],
                       "--wait-free-mib", str(args.gpu_wait_mib), "--wait-timeout-hours", str(args.wait_timeout_hours)]
            code = runner.run("ttm-generate", command, cwd=ttm_root, log=case / "driver_ttm.log", env=env,
                              tolerate=lambda c: ttm_result_ok(case, output_name))
            if code != 0:
                notes.append("the TTM runner exited non-zero after finishing (its final grant_access step needs the "
                             "owner of the TTM root); outputs are complete")
        status = "ok"
    except StepFailed as error:
        failed_step, status = error.step, "failed"
        print(f"\nFAILED at {error.step}: {error}", file=sys.stderr)
    except KeyboardInterrupt:
        failed_step, status = "interrupted", "failed"

    if not args.dry_run:
        record = build_run_record(
            scene=args.scene, shot=args.shot, status=status, failed_step=failed_step,
            args={k: (str(v) if isinstance(v, Path) else v) for k, v in vars(args).items()},
            shot_dir=shot_dir, case=case, runner_steps=runner.steps, started=started, notes=notes, repo=repo)
        write_json(shot_dir / "run.json", record)
        print(f"\nrun record: {shot_dir / 'run.json'}")
        for warning in record["warnings"]:
            print(f"WARNING: {warning}")
        if status == "ok" and not args.skip_ttm:
            print(f"video: {case / output_name}\ncomparison: {case / 'comparison.mp4'}")
    return 0 if status == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
