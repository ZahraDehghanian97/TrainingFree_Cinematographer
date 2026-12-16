#!/usr/bin/env python3
"""A camera prompt -> a 10 s Vista4D long video, through Morteza's long-video pipeline with OUR camera.

    source $VISTA4D_ROOT/env.sh
    "$VISTA4D_ROOT/venv/bin/python" scripts/vista4d/run_long_shot.py --scene pianist-long --shot orbit-a \\
        --prompt "Slowly orbit 90 degrees to his right over the whole shot."          # stops after the renders
    ... then, after checking the renders:  the same command with --resume --generate

The scene comes from `new_clip.py --long` (our scene built from the long run's own input_240.mp4, and a
`vista4dLong` block in video/<scene>/scene.json naming the raw run, its tools and runtime). Steps, each skipped when
its output exists (--resume):

  reference   Morteza's prepare_stable_longvideo.py unchanged (CPU): the global reconstruction (seven per-window Pi3X
              reconstructions in one world) our camera is converted against. new_clip.py --long already made it for the
              scene (and built our scene from it); otherwise it is made here, in <run>/reference
  trajectory  npm run video:prompt, ONE plan for the whole 240 frames from t = 0 (no window shift), lens held
  camera      trajectory_to_vista4d.py --recon <run>/reference/global_reconstruction --source-frames 0-239
  prepare     long_camera.py: the same prepare script with make_orbit replaced by our camera -> <run>/preprocessed;
              when the reference is OUR corrected reconstruction (merge_windows.py / global_align.py), use_reference.py
              instead: that reconstruction and its map as they are, our camera as the target (no re-alignment)
  render      render_stable_longvideo.py for windows 0..6 (GPU, waits for --render-min-free-gib)
  -- stops here unless --generate: check <run>/preprocessed/windows/window_*/render_384p/video_pc.mp4 --
  generate    longvideo_runner.py run (latent continuation across windows; ~2 h per window on a shared GPU)
  qa          longvideo_qa.py; the video is copied to video/<scene>/shots/<shot>/long/<shot>.mp4

Everything is written under --run-root (default /media/external20/arian_fathi/work/longvideo/runs/<scene>_<shot>);
Morteza's folders are only read. Internet: only the trajectory step (launch with the lab proxy).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "ttm"))
from run_video_shot import Runner, StepFailed, now, read_json, sha256, write_json  # noqa: E402
from run_vista4d_shot import shot_timing  # noqa: E402
from use_reference import is_ours  # noqa: E402

DEFAULT_ROOT = "/media/external20/morteza_abolghasemi/vista4d"
DEFAULT_RUN_ROOT = "/media/external20/arian_fathi/work/longvideo/runs"
WINDOWS = 7


def long_block(scene_dir: Path) -> dict:
    block = (read_json(scene_dir / "scene.json", {}) or {}).get("vista4dLong")
    if not block:
        raise StepFailed("preflight", f"{scene_dir / 'scene.json'} has no vista4dLong block: build the scene with "
                                      f"new_clip.py --long")
    return block


def tools_env(root: Path, runtime: Path, *, gpu: str | None = "") -> dict:
    """The environment Morteza's supervisor gives his tools: offline, the patched runtime first on the path."""
    env = dict(os.environ)
    env.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_DATASETS_OFFLINE="1", DIFFSYNTH_SKIP_DOWNLOAD="true",
               PIP_NO_INDEX="1", PYTHONUNBUFFERED="1", VISTA4D_ROOT=str(root), VISTA4D_RUNTIME_REPO=str(runtime),
               PYTHONPATH=str(runtime), PYTORCH_ALLOC_CONF=env.get("PYTORCH_ALLOC_CONF", "expandable_segments:True"))
    if gpu is None:
        env.pop("CUDA_VISIBLE_DEVICES", None)
    else:
        env["CUDA_VISIBLE_DEVICES"] = gpu          # "" = CPU only
    return env


def select_gpu(min_free_mib: int):
    """The GPU with the most free memory if it has at least min_free_mib (None otherwise); never touches processes."""
    out = subprocess.check_output(["nvidia-smi", "--query-gpu=uuid,memory.free", "--format=csv,noheader,nounits"],
                                  text=True)
    best = None
    for line in out.strip().splitlines():
        uuid, free = (part.strip() for part in line.split(","))
        if int(free) >= min_free_mib and (best is None or int(free) > best[1]):
            best = (uuid, int(free))
    return best


def build_commands(args, *, root: Path, block: dict, scene_dir: Path, shot_dir: Path, run: Path,
                   start: float, seconds: float, frames: int) -> dict[str, list[str]]:
    python = str(root / "venv" / "bin" / "python")
    tools = Path(block["toolsDir"])
    raw = block["rawManifest"]
    prepare_args = ["--raw-manifest", raw, "--frames", str(frames), "--fps", f"{block.get('fps', 24):g}",
                    "--overlap", str(block.get("overlap", 17))]
    out = shot_dir / "long"
    reference = reference_dir(block, run)
    commands = {
        "reference": [python, str(tools / "preprocess" / "prepare_stable_longvideo.py"), *prepare_args,
                      "--output-dir", str(reference)],
    }
    if not args.skip_llm:
        prompt = [args.npm, "run", "video:prompt", "--", "--scene", args.scene, "--shot", args.shot,
                  "--start", f"{start:.9f}", "--shot-seconds", str(seconds), "--prompt", args.prompt, "--auto-lens"]
        if not args.net2:
            prompt.append("--no-net2")
        commands["trajectory"] = prompt
    camera = [python, str(HERE / "trajectory_to_vista4d.py"), "--scene-dir", str(scene_dir),
              "--trajectory", str(shot_dir / "trajectory.json"), "--recon", str(reference / "global_reconstruction"),
              "--source-frames", f"0-{frames - 1}", "--output", str(out / "cameras_global.npz"),
              "--preview", str(out / "align.png")]
    if args.lock_lens:
        camera.append("--lock-lens")
    if args.allow_zoom:
        camera.append("--allow-zoom")
    commands["camera"] = camera
    if is_ours(reference):
        # our corrected reconstruction: used as is (his prepare would redo HIS alignment and drop ours)
        commands["prepare"] = [python, str(HERE / "use_reference.py"), "--reference", str(reference),
                               "--camera", str(out / "cameras_global.npz"), "--output-dir", str(run / "preprocessed")]
    else:
        commands["prepare"] = [python, str(HERE / "long_camera.py"), "--camera", str(out / "cameras_global.npz"),
                               "--reference", str(reference / "global_reconstruction" / "cameras.npz"),
                               "--tools-dir", str(tools), "--", *prepare_args, "--output-dir", str(run / "preprocessed")]
    manifest = run / "preprocessed" / "manifest.json"
    for index in range(WINDOWS):
        commands[f"render-{index}"] = [python, str(tools / "preprocess" / "render_stable_longvideo.py"),
                                       "--manifest", str(manifest), "--window-index", str(index), "--device", "cuda"]
    generate = [python, str(tools / "runner" / "longvideo_runner.py"), "run", "--root", str(root),
                "--runtime-repo", block["runtimeRepo"], "--manifest", str(manifest),
                "--output-dir", str(run / "inference"), "--prompt", args.scene_prompt, "--seed", str(args.seed),
                "--gpu", "auto", "--admission-free-gib", f"{args.min_free_gib:g}"]
    if args.max_vram_gib and args.max_vram_gib > 0:
        generate += ["--adaptive-max-gib", f"{args.max_vram_gib:g}"]
    commands["generate"] = generate
    qa = [python, str(tools / "runner" / "longvideo_qa.py"), "--video", str(run / "inference" / "video.mp4"),
          "--manifest", str(manifest), "--output", str(run / "qa.json"), "--source", block["input240"]]
    for index in range(WINDOWS):
        qa += ["--render", str(run / "preprocessed" / "windows" / f"window_{index:03d}" / "render_384p" / "video_pc.mp4")]
    commands["qa"] = qa
    return commands


def reference_dir(block: dict, run: Path) -> Path:
    """The scene's reference prepare (new_clip.py --long makes it once per scene), else one inside this run."""
    return Path(block["reference"]) if block.get("reference") else run / "reference"


def done(step: str, run: Path, shot_dir: Path, block: dict | None = None) -> bool:
    """Whether a step's output exists (resume skips it)."""
    checks = {
        "reference": reference_dir(block or {}, run) / "manifest.json",
        "trajectory": shot_dir / "trajectory.json",
        "camera": shot_dir / "long" / "cameras_global.npz",
        "prepare": run / "preprocessed" / "manifest.json",
        "generate": run / "inference" / "video.mp4",
        "qa": run / "qa.json",
    }
    if step.startswith("render-"):
        index = int(step.split("-")[1])
        return (run / "preprocessed" / "windows" / f"window_{index:03d}" / "render_384p" / "render_receipt.json").is_file()
    return checks[step].is_file()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scene", required=True, help="a scene from new_clip.py --long")
    ap.add_argument("--shot", required=True)
    ap.add_argument("--prompt", help="camera prompt for the whole video (omit with --skip-llm)")
    ap.add_argument("--scene-prompt", help="what the video shows (default: scene.json vista4dPrompt / description)")
    ap.add_argument("--vista4d-root", type=Path, default=Path(os.environ.get("VISTA4D_ROOT", DEFAULT_ROOT)))
    ap.add_argument("--run-root", type=Path, default=Path(DEFAULT_RUN_ROOT))
    ap.add_argument("--lock-lens", action="store_true", help="hold the source lens whatever the plan does")
    ap.add_argument("--allow-zoom", action="store_true", help="keep the plan's zoom")
    ap.add_argument("--render-min-free-gib", type=float, default=3, help="free GPU memory a window render waits for")
    ap.add_argument("--min-free-gib", type=float, default=20, help="free GPU memory generation waits for")
    ap.add_argument("--max-vram-gib", type=float, default=16, help="cap of generation's adaptive cache (0: none)")
    ap.add_argument("--seed", type=int, default=10027)
    ap.add_argument("--generate", action="store_true", help="continue past the renders into generation and QA")
    ap.add_argument("--resume", action="store_true", help="continue an existing run; finished steps are skipped")
    ap.add_argument("--skip-llm", action="store_true", help="reuse shots/<shot>/trajectory.json")
    ap.add_argument("--npm", default="npm")
    ap.add_argument("--net2", action="store_true")
    ap.add_argument("--allow-reference-mismatch", action="store_true",
                    help="run even if the scene was built from another reconstruction than its reference (the camera "
                         "alignment is then estimated, not exact)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    root = args.vista4d_root
    scene_dir = REPO / "video" / args.scene
    shot_dir = scene_dir / "shots" / args.shot
    run = args.run_root / f"{args.scene}_{args.shot}"
    runner = Runner(args.dry_run)
    started, failed, status, notes = now(), None, "ok", []
    env = dict(os.environ)
    if (env.get("https_proxy") or env.get("HTTPS_PROXY")) and "NODE_USE_ENV_PROXY" not in env:
        env["NODE_USE_ENV_PROXY"] = "1"
    block, frames, start, seconds = {}, 0, None, None
    try:
        block = long_block(scene_dir)
        args.scene_prompt = args.scene_prompt or (read_json(scene_dir / "scene.json", {}) or {}).get("vista4dPrompt") \
            or (read_json(scene_dir / "scene.json", {}) or {}).get("description")
        if not args.scene_prompt:
            raise StepFailed("preflight", "give --scene-prompt (what the video shows)")
        if args.lock_lens and args.allow_zoom:
            raise StepFailed("preflight", "--lock-lens and --allow-zoom contradict each other: pick one")
        if args.resume:
            args.skip_llm = args.skip_llm or (shot_dir / "trajectory.json").is_file()
        if not args.skip_llm and not args.prompt:
            raise StepFailed("preflight", "give --prompt, or --skip-llm to reuse shots/<shot>/trajectory.json")
        if not args.dry_run:
            if run.exists() and not args.resume:
                raise StepFailed("preflight", f"{run} exists: --resume to continue it, or another --shot")
            if not run.resolve().is_relative_to(Path("/media/external20")):
                raise StepFailed("preflight", "--run-root must be under /media/external20 (the runner requires it)")
            for label, path in (("raw manifest", Path(block["rawManifest"])), ("tools", Path(block["toolsDir"])),
                                ("runtime", Path(block["runtimeRepo"])), ("Vista4D python", root / "venv" / "bin" / "python")):
                if not path.exists():
                    raise StepFailed("preflight", f"{label} not found: {path}")
        tracking = read_json(scene_dir / "source" / "scene.tracking.json")
        if tracking is None:
            raise StepFailed("preflight", f"{scene_dir}/source/scene.tracking.json not found")
        # The scene's camera track must come from the reference's own reconstruction: then the camera step uses the
        # exact scale and alignment. A scene built from another reconstruction (e.g. before a merge was redone) would
        # silently fall back to estimating them, and the planned camera would sit slightly off the rendered world.
        wanted = (tracking.get("provenance") or {}).get("reconCamerasSha256")
        cameras = reference_dir(block, run) / "global_reconstruction" / "cameras.npz"
        if wanted and cameras.is_file() and sha256(cameras) != wanted and not args.allow_reference_mismatch:
            raise StepFailed("preflight", f"the scene was built from a different reconstruction than its reference "
                             f"{cameras.parent.parent}: rebuild it (new_clip.py --long --reference "
                             f"{cameras.parent.parent}) or pass --allow-reference-mismatch to estimate the alignment")
        frames = int(block.get("frames", 240))
        start, seconds = shot_timing(tracking, list(range(frames)))
        commands = build_commands(args, root=root, block=block, scene_dir=scene_dir, shot_dir=shot_dir, run=run,
                                  start=start, seconds=seconds, frames=frames)
        print(f"long shot: {frames} frames (t = {start:.3f} s, {seconds} s) -> {run}", flush=True)
        if not args.dry_run:
            run.mkdir(parents=True, exist_ok=True)
        runtime = Path(block["runtimeRepo"])

        def step(name, cwd, step_env, log):
            if not args.dry_run and done(name, run, shot_dir, block):
                notes.append(f"{name}: done earlier, skipped")
                print(f"\n=== {name}: done earlier, skipped", flush=True)
                return
            runner.run(name, commands[name], cwd=cwd, env=step_env, log=log)

        step("reference", root, tools_env(root, runtime), run / "logs" / "reference.log")
        if "trajectory" in commands:
            step("trajectory", REPO, env, shot_dir / "driver_llm.log")
        step("camera", REPO, tools_env(root, runtime), shot_dir / "long" / "camera.log")
        step("prepare", root, tools_env(root, runtime), run / "logs" / "prepare.log")
        for index in range(WINDOWS):
            name = f"render-{index}"
            if args.dry_run or not done(name, run, shot_dir, block):
                gpu = "<chosen GPU>"
                while not args.dry_run:
                    choice = select_gpu(int(args.render_min_free_gib * 1024))
                    if choice:
                        gpu = choice[0]
                        break
                    print(f"waiting for a GPU with {args.render_min_free_gib:g} GiB free ...", flush=True)
                    time.sleep(15)
                step(name, root, tools_env(root, runtime, gpu=gpu), run / "logs" / f"{name}.log")
            else:
                step(name, root, None, None)
        if not args.generate:
            status = "rendered"
            notes.append("stopped after the renders: check "
                         f"{run / 'preprocessed' / 'windows'}/window_*/render_384p/video_pc.mp4, then rerun with "
                         "--resume --generate")
        else:
            step("generate", root, tools_env(root, runtime, gpu=None), run / "logs" / "generate.log")
            step("qa", root, tools_env(root, runtime), run / "logs" / "qa.log")
            if not args.dry_run:
                out = shot_dir / "long" / f"{args.shot}.mp4"
                shutil.copyfile(run / "inference" / "video.mp4", out)
                notes.append(f"video: {out}")
    except StepFailed as exc:
        failed, status = exc.step, "failed"
        print(f"\nFAILED at {exc}", file=sys.stderr)
    except subprocess.CalledProcessError as exc:
        failed, status = "gpu", "failed"
        print(f"\nFAILED: nvidia-smi: {exc}", file=sys.stderr)
    if not args.dry_run:
        record = shot_dir / "long" / "run.json"
        previous = read_json(record) or {}
        report = read_json(shot_dir / "long" / "cameras_global.json", {}) or {}
        write_json(record, {
            "kind": "vista4dLongShotRun", "scene": args.scene, "shot": args.shot, "status": status, "failedStep": failed,
            "startedUtc": started, "finishedUtc": now(), "cameraPrompt": args.prompt, "scenePrompt": args.scene_prompt,
            "run": str(run), "rawManifest": block.get("rawManifest"), "frames": frames, "startSeconds": start,
            "shotSeconds": seconds, "lockLens": args.lock_lens, "allowZoom": args.allow_zoom, "seed": args.seed,
            "trajectorySha256": sha256(shot_dir / "trajectory.json") if (shot_dir / "trajectory.json").is_file() else None,
            "camera": {k: report.get(k) for k in ("alignment", "consistency", "lens", "warnings")},
            "steps": runner.steps, "notes": notes,
            "earlierAttempts": (previous.get("earlierAttempts") or [])
                               + ([{k: previous.get(k) for k in ("startedUtc", "finishedUtc", "status", "failedStep")}]
                                  if previous else []),
        })
        print(f"\nrun record: {record}")
    return 0 if status != "failed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
