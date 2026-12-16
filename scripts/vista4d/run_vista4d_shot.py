#!/usr/bin/env python3
"""One command from a camera prompt to a Vista4D video, for a registered video scene (the TTM runner's twin).

    prompt --video:prompt--> trajectory --trajectory_to_vista4d--> cameras_tfc.npz
           --run_pianist.py --camera-path (reuses the clip's Pi3X reconstruction)--> video   + run.json

Run on dmla100 from the repo root after `source $VISTA4D_ROOT/env.sh` (long: use nohup, see README):

    "$VISTA4D_ROOT/venv/bin/python" scripts/vista4d/run_vista4d_shot.py --scene the-pianist --shot arc-a \\
        --prompt "Slowly arc to his right while keeping him in frame." \\
        --scene-prompt "A man in a tan jacket walks toward the camera through a ruined, deserted city street."

The shot covers exactly the 49 frames Vista4D reconstructed: the centre 49 of --input (run_pianist.py slices the clip
like that), i.e. source frames clip_first + (n-49)//2 ... +48. The plan is pinned to the source camera at the first of
them (run_pianist.py requires it) and holds the source lens (--auto-lens), unless --allow-zoom: then the optimizer may
change the lens, the converter scales the focal length, and run_pianist_zoom.py launches the same runner with only its
"intrinsics identical" check relaxed.

Internet: the LLM step needs it, and the script does not log in (video:prompt runs with --no-net2): log in in your own
session before launching, and log out once the log shows the camera step. --net2 restores video:prompt's own
login/logout.

Other clips: scripts/vista4d/new_clip.py builds a scene from a 49-frame cut and its reconstruction, and writes a
`vista4d` block into video/<scene>/scene.json; this runner then takes the clip, the reconstruction run and the first
frame from that block (flags still override it).

Lens: by default a lens drift of the plan up to 2% image size is held at the source lens (warning) and a bigger one
is refused; --lock-lens always holds it, --allow-zoom keeps the zoom (see trajectory_to_vista4d.py, --lens-tolerance).

GPU memory (the card is shared): inference may use free VRAM up to --max-vram-gib (default 16; 0 = no adaptive cache,
a fixed 6 GiB), starts only on a card with --min-free-gib free (default 20), and PyTorch's expandable segments are on.

Variants: --skip-llm (reuse shots/<shot>/trajectory.json, no --prompt), --skip-vista (stop after the camera file and
align.png to inspect them), --resume (continue an interrupted run of this shot: same Vista4D run, same camera file,
finished stages and saved denoising steps kept; then the copy and comparison.mp4), --dry-run (print every command).
Outputs: video/<scene>/shots/<shot>/{trajectory.json, ..., vista4d/{cameras_tfc.npz, cameras_tfc.json, align.png,
<shot>.mp4, comparison.mp4}, run.json}; Vista4D's own run folder: $VISTA4D_ROOT/runs/<run name>/.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE.parent / "ttm"))
from run_video_shot import Runner, StepFailed, now, read_json, sha256, write_json  # noqa: E402

FRAMES = 49
DEFAULT_ROOT = "/media/external20/morteza_abolghasemi/vista4d"
DEFAULT_INPUT = "/media/external20/arian_fathi/work/pianist_s3/clip.mp4"
DEFAULT_RECON_RUN = "pianist_lateral_384p49"


def count_frames(video: Path) -> int:
    import cv2
    capture = cv2.VideoCapture(str(video))
    count = 0
    while capture.grab():
        count += 1
    capture.release()
    return count


def window(clip_first: int, clip_frames: int) -> list[int]:
    """Source frames of the 49 frames Vista4D keeps: the centre of the clip (diffsynth apply_num_frames)."""
    if clip_frames < FRAMES:
        raise StepFailed("preflight", f"the clip has {clip_frames} frames; Vista4D needs at least {FRAMES}")
    start = clip_first + (clip_frames - FRAMES) // 2
    return list(range(start, start + FRAMES))


def shot_timing(tracking: dict, frames: list[int]) -> tuple[float, float]:
    """Scene time of the first frame and a shot length covering the last one (plus one frame of margin)."""
    samples = {s.get("sourceFrame", s.get("sourceFrameIndex")): s["t"] for s in tracking["cameraTrajectory"]["samples"]}
    missing = [f for f in (frames[0], frames[-1]) if f not in samples]
    if missing:
        raise StepFailed("preflight", f"source frames {missing} have no camera sample in scene.tracking.json "
                         f"(check --clip-first-source-frame)")
    start, end = samples[frames[0]], samples[frames[-1]]
    return start, round(end - start + (end - start) / (len(frames) - 1), 4)


def comparison(paths: list[Path], labels: list[str], output: Path) -> None:
    """Side by side: source | point cloud | result (first 49 frames of each)."""
    import cv2
    import numpy as np
    captures = [cv2.VideoCapture(str(p)) for p in paths]
    fps = captures[0].get(cv2.CAP_PROP_FPS) or 24
    writer = None
    while True:
        frames = []
        for capture in captures:
            ok, frame = capture.read()
            if not ok:
                break
            frames.append(frame)
        if len(frames) != len(captures):
            break
        height = min(f.shape[0] for f in frames)
        frames = [cv2.resize(f, (int(f.shape[1] * height / f.shape[0]), height)) for f in frames]
        for frame, label in zip(frames, labels):
            cv2.putText(frame, label, (10, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 255, 255), 2)
        row = np.hstack(frames)
        if writer is None:
            writer = cv2.VideoWriter(str(output), cv2.VideoWriter_fourcc(*"mp4v"), fps, (row.shape[1], row.shape[0]))
        writer.write(row)
    if writer is not None:
        writer.release()


def build_commands(args, *, root: Path, scene_dir: Path, shot_dir: Path, frames: list[int], start: float,
                   seconds: float, run_name: str) -> dict[str, list[str]]:
    out = shot_dir / "vista4d"
    commands = {}
    if not args.skip_llm:
        prompt = [args.npm, "run", "video:prompt", "--", "--scene", args.scene, "--shot", args.shot,
                  "--start", f"{start:.9f}", "--shot-seconds", str(seconds), "--prompt", args.prompt]
        if not args.allow_zoom:
            prompt.append("--auto-lens")   # holds the source lens; run_pianist.py needs unchanged intrinsics
        if not args.net2:
            prompt.append("--no-net2")     # the internet login is done by hand in the user's own session
        commands["trajectory"] = prompt
    convert = [sys.executable, str(HERE / "trajectory_to_vista4d.py"), "--scene-dir", str(scene_dir),
               "--trajectory", str(shot_dir / "trajectory.json"),
               "--recon", str(root / "runs" / args.recon_run / "recon_and_seg"),
               "--source-frames", f"{frames[0]}-{frames[-1]}", "--output", str(out / "cameras_tfc.npz"),
               "--preview", str(out / "align.png")]
    if args.allow_zoom:
        convert.append("--allow-zoom")
    if getattr(args, "lock_lens", False):
        convert.append("--lock-lens")      # the plan's lens changes are dropped; the runner then sees unchanged intrinsics
    if args.scale:
        convert += ["--scale", args.scale]
    commands["camera"] = convert
    if getattr(args, "lens_tolerance", None) is not None:
        convert += ["--lens-tolerance", str(args.lens_tolerance)]
    launcher = [str(HERE / "run_pianist_zoom.py")] if args.allow_zoom else [str(root / "tools" / "run_pianist.py")]
    vista = [str(root / "venv" / "bin" / "python"), *launcher,
             "--input", str(args.input), "--run-name", run_name, "--reuse-recon-from", args.recon_run,
             "--camera-path", str(out / "cameras_tfc.npz"), "--prompt", args.scene_prompt,
             "--seed", str(args.seed), "--gpu", args.gpu, "--wait-for-gpu"]
    # shared GPUs: cap the adaptive weight cache (it grew to 36 GiB and was crowded out) and wait for real headroom.
    # These go to the runner's environment/admission only, not into the inference command, so a resume keeps its
    # stage signature and its saved denoising steps.
    max_vram = getattr(args, "max_vram_gib", 16)
    if max_vram and max_vram > 0:
        vista += ["--adaptive-vram", "--adaptive-max-gib", f"{max_vram:g}"]
    vista += ["--inference-min-free-gib", f"{getattr(args, 'min_free_gib', 20):g}"]
    commands["vista4d"] = vista
    return commands


RESUMED_SETTINGS = (("scene_prompt", "scenePrompt"), ("seed", "seed"), ("allow_zoom", "allowZoom"), ("lock_lens", "lockLens"))


def resume_settings(args, previous: dict | None) -> list[str]:
    """--resume: take the generation settings of the run being resumed, so the inference command is the same and
    run_pianist.py continues it instead of starting over. A setting given now that differs is refused."""
    if not previous:
        raise StepFailed("preflight", "--resume but no run.json of an earlier attempt in this shot folder")
    notes = []
    for name, key in RESUMED_SETTINGS:
        before, now_value = previous.get(key), getattr(args, name)
        if before is None:
            continue
        if now_value in (None, False):
            setattr(args, name, before)
        elif now_value != before:
            raise StepFailed("preflight", f"--resume: {name.replace('_', '-')} {now_value!r} differs from the resumed "
                                          f"run's {before!r}; generation would start over (use a new --shot instead)")
    notes.append("resumed: scene prompt, seed and lens mode taken from the earlier run.json")
    return notes


def resolve_clip(args, scene_dir: Path) -> dict:
    """--input / --recon-run / --clip-first-source-frame: the flag if given, else the scene's `vista4d` block (written by
    new_clip.py), else the pianist defaults. Returns the block ({} if none)."""
    block = (read_json(scene_dir / "scene.json", {}) or {}).get("vista4d") or {}
    if args.input is None:
        args.input = Path(block.get("clip", DEFAULT_INPUT))
    if args.recon_run is None:
        args.recon_run = block.get("reconRun", DEFAULT_RECON_RUN)
    if args.clip_first_source_frame is None:
        args.clip_first_source_frame = int(block.get("clipFirstSourceFrame", 0))
    return block


def scene_prompt_default(scene_dir: Path) -> str | None:
    registry = read_json(scene_dir / "scene.json", {}) or {}
    return registry.get("vista4dPrompt") or registry.get("description")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scene", required=True)
    ap.add_argument("--shot", required=True)
    ap.add_argument("--prompt", help="camera prompt for the optimizer (omit with --skip-llm)")
    ap.add_argument("--scene-prompt", help="what the video shows, for Vista4D's video model "
                                           "(default: scene.json vista4dPrompt / description)")
    ap.add_argument("--allow-zoom", action="store_true", help="let the optimizer change the lens (zoom)")
    ap.add_argument("--input", type=Path, help="the clip Vista4D reconstructed (default: scene.json vista4d.clip, "
                                                 "else the pianist clip)")
    ap.add_argument("--clip-first-source-frame", type=int,
                    help="source-video frame of the clip's first frame (default: scene.json vista4d, else 0; "
                         "pianist_s3/clip.mp4 = frames 0-131)")
    ap.add_argument("--recon-run", help="run whose reconstruction is reused (default: scene.json vista4d.reconRun, "
                                        "else pianist_lateral_384p49)")
    ap.add_argument("--vista4d-root", type=Path, default=Path(os.environ.get("VISTA4D_ROOT", DEFAULT_ROOT)))
    ap.add_argument("--scale", help="converter --scale (auto | depth | path | number)")
    ap.add_argument("--seed", type=int, help="generation seed (default 10027)")
    ap.add_argument("--gpu", default="auto")
    ap.add_argument("--npm", default="npm")
    ap.add_argument("--lock-lens", action="store_true",
                    help="ignore the optimizer's lens changes and hold the source lens (camera position/rotation only); "
                         "needs no relaxed check, the stock run_pianist.py runs")
    ap.add_argument("--lens-tolerance", type=float,
                    help="largest planned lens drift (image-size fraction) held at the source lens (default 0.02)")
    ap.add_argument("--max-vram-gib", type=float, default=16,
                    help="cap of inference's adaptive VRAM cache (default 16; 0 = no adaptive cache, fixed 6 GiB)")
    ap.add_argument("--min-free-gib", type=float, default=20,
                    help="start inference only on a GPU with this much free memory (default 20)")
    ap.add_argument("--resume", action="store_true",
                    help="continue this shot's interrupted Vista4D run (implies --skip-llm; keeps the camera file)")
    ap.add_argument("--net2", action="store_true",
                    help="let video:prompt run NET2_CMD login/logout itself (default: no; log in in your own session)")
    ap.add_argument("--skip-llm", action="store_true")
    ap.add_argument("--skip-vista", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    root = args.vista4d_root
    scene_dir = REPO / "video" / args.scene
    shot_dir = scene_dir / "shots" / args.shot
    run_name = f"tfc_{args.scene}_{args.shot}".replace("/", "_")
    runner = Runner(args.dry_run)
    started, failed, status, notes = now(), None, "ok", []
    record_path = shot_dir / "run.json"
    env = dict(os.environ)
    if (env.get("https_proxy") or env.get("HTTPS_PROXY")) and "NODE_USE_ENV_PROXY" not in env:
        env["NODE_USE_ENV_PROXY"] = "1"
    frames, start, seconds = [], None, None
    vista_env = dict(env)
    vista_env.setdefault("PYTORCH_ALLOC_CONF", "expandable_segments:True")   # less fragmentation on a busy card
    previous = read_json(record_path)
    try:
        # ---- preflight: everything that can fail before the LLM call or the GPU queue
        if args.resume:
            if args.skip_vista:
                raise StepFailed("preflight", "--resume continues the Vista4D run; it cannot be combined with --skip-vista")
            args.skip_llm = True
            notes += resume_settings(args, previous)
        if args.seed is None:
            args.seed = 10027
        block = resolve_clip(args, scene_dir)
        args.scene_prompt = args.scene_prompt or scene_prompt_default(scene_dir)
        if not args.scene_prompt:
            raise StepFailed("preflight", "give --scene-prompt (what the video shows), or add vista4dPrompt to scene.json")
        if args.lock_lens and args.allow_zoom:
            raise StepFailed("preflight", "--lock-lens and --allow-zoom contradict each other: pick one")
        if not args.skip_llm and not args.prompt:
            raise StepFailed("preflight", "give --prompt, or --skip-llm to reuse shots/<shot>/trajectory.json")
        if args.skip_llm and not (shot_dir / "trajectory.json").is_file():
            raise StepFailed("preflight", f"--skip-llm but {shot_dir / 'trajectory.json'} does not exist")
        tracking = read_json(scene_dir / "source" / "scene.tracking.json")
        if tracking is None:
            raise StepFailed("preflight", f"{scene_dir}/source/scene.tracking.json not found")
        recon = root / "runs" / args.recon_run / "recon_and_seg"
        if not args.dry_run:
            for label, path in (("clip", args.input), ("reconstruction", recon / "cameras.npz"),
                                ("Vista4D runner", root / "tools" / "run_pianist.py"),
                                ("Vista4D python", root / "venv" / "bin" / "python")):
                if not path.exists():
                    raise StepFailed("preflight", f"{label} not found: {path}")
            exists = (root / "runs" / run_name).exists()
            if exists and not args.resume:
                raise StepFailed("preflight", f"{root / 'runs' / run_name} exists: choose another --shot name, "
                                              f"or --resume to continue it")
            if args.resume and not exists:
                raise StepFailed("preflight", f"--resume but {root / 'runs' / run_name} does not exist: nothing to resume")
        clip_frames = count_frames(args.input) if args.input.exists() else int(block.get("frames", 132))
        frames = window(args.clip_first_source_frame, clip_frames)
        start, seconds = shot_timing(tracking, frames)
        commands = build_commands(args, root=root, scene_dir=scene_dir, shot_dir=shot_dir, frames=frames,
                                  start=start, seconds=seconds, run_name=run_name)
        print(f"clip {args.input.name}: {clip_frames} frames -> Vista4D window = source frames {frames[0]}-{frames[-1]} "
              f"(t = {start:.3f} s, {seconds} s)", flush=True)

        # ---- 1. prompt -> trajectory, 2. trajectory -> Vista4D cameras
        if "trajectory" in commands:
            runner.run("trajectory", commands["trajectory"], cwd=REPO, log=shot_dir / "driver_llm.log", env=env)
        else:
            notes.append("LLM stage skipped: reused the existing trajectory")
        camera_file = shot_dir / "vista4d" / "cameras_tfc.npz"
        if args.resume and camera_file.is_file():
            # rewriting it would change its file stamp: run_pianist.py would redo camera, render and all of inference
            notes.append("camera step skipped: the resumed run keeps its camera file")
        else:
            runner.run("camera", commands["camera"], cwd=REPO, log=shot_dir / "vista4d" / "camera.log")
        if args.skip_vista:
            notes.append("stopped after the camera file (--skip-vista)")
            status = "camera-only"
        else:
            # ---- 3. render + generate (run_pianist.py waits for a GPU itself)
            runner.run("vista4d", commands["vista4d"], cwd=root, log=shot_dir / "vista4d" / "vista4d.log", env=vista_env)
            if not args.dry_run:
                state = read_json(root / "state" / f"{run_name}.json", {}) or {}
                final = Path(state.get("final_video", "")) if state.get("final_video") else None
                result = root / "runs" / run_name / "vista4d_384p"
                final = final if final and final.is_file() else next(iter(sorted(result.glob("video_seed=*.mp4"))), None)
                if final is None:
                    raise StepFailed("vista4d", f"no video found in {result}")
                out = shot_dir / "vista4d" / f"{args.shot}.mp4"
                shutil.copyfile(final, out)
                pieces = [result / "source.mp4", result / "point_cloud.mp4", out]
                if all(p.is_file() for p in pieces):
                    comparison(pieces, ["source", "point cloud (our camera)", "Vista4D"],
                               shot_dir / "vista4d" / "comparison.mp4")
                notes.append(f"video: {out}")
    except StepFailed as exc:
        failed, status = exc.step, "failed"
        print(f"\nFAILED at {exc}", file=sys.stderr)
    if not args.dry_run:
        camera_report = read_json(shot_dir / "vista4d" / "cameras_tfc.json", {}) or {}
        write_json(record_path, {
            "kind": "vista4dShotRun", "scene": args.scene, "shot": args.shot, "status": status, "failedStep": failed,
            "startedUtc": started, "finishedUtc": now(), "cameraPrompt": args.prompt, "scenePrompt": args.scene_prompt,
            "allowZoom": args.allow_zoom, "lockLens": args.lock_lens, "seed": args.seed, "resumed": args.resume,
            "maxVramGib": args.max_vram_gib, "minFreeGib": args.min_free_gib, "vista4dRun": run_name, "reconRun": args.recon_run, "clip": str(args.input),
            "sourceFrames": [frames[0], frames[-1]] if frames else None, "startSeconds": start, "shotSeconds": seconds,
            "trajectorySha256": sha256(shot_dir / "trajectory.json") if (shot_dir / "trajectory.json").is_file() else None,
            "camera": {k: camera_report.get(k) for k in ("alignment", "consistency", "lens", "warnings")},
            "steps": runner.steps, "notes": notes,
            "earlierAttempts": ((previous or {}).get("earlierAttempts") or [])
                               + ([{k: previous.get(k) for k in ("startedUtc", "finishedUtc", "status", "failedStep")}]
                                  if previous else []),
        })
        print(f"\nrun record: {record_path}")
    return 0 if status != "failed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
