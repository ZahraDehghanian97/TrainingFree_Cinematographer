#!/usr/bin/env python3
"""A new video clip -> a scene that run_vista4d_shot.py (or run_long_shot.py) can shoot, built from Pi3X.

    source $VISTA4D_ROOT/env.sh
    "$VISTA4D_ROOT/venv/bin/python" scripts/vista4d/new_clip.py --scene my-clip --video /path/film.mp4 --start 12.5 \\
        --description "What the scene shows." [--subject-label "the man in a tan jacket"]

Our scene is built FROM Vista4D's own Pi3X reconstruction (scripts/scene/pi3_scene.py), so a camera planned in it
maps onto Vista4D's world exactly (no second reconstruction, no lens or scale disagreement). No SpaTracker, no
separate SAM 3 run, no VLM, no internet. Steps (each resumable: rerunning the same command skips what is finished):

  1. cut       exactly 49 frames from --start into <work_root>/<scene>/clip.mp4 (Vista4D's model takes exactly 49)
  2. recon     scripts/vista4d/recon_only.py on that clip -> $VISTA4D_ROOT/runs/tfc_recon_<scene>/ (Pi3X + SAM 3, about
               10 GiB of GPU; waits for a GPU); only run_pianist.py's reconstruction stage, labelled "reconOnly"
  3. scene     pi3_scene.py on runs/tfc_recon_<scene>/recon_and_seg -> <work_root>/<scene>/pi3_scene/: source camera,
               floor and walls, people, metres (head height above the floor)
  4. register  npm run video:register (environment, tracking, metres, --description); the scale basis is merged into
               video/<scene>/scene.json
  5. link      a `vista4d` block in scene.json (clip, reconstruction run, first frame 0, 49 frames): run_vista4d_shot.py
               takes its defaults from it

Then:  "$VISTA4D_ROOT/venv/bin/python" scripts/vista4d/run_vista4d_shot.py --scene my-clip --shot s1 --prompt "..."

LONG VIDEO (--long): a 10 s scene for Morteza's long-video pipeline (240 frames at 24 fps, seven 49-frame windows):

  1. cut       10.5 s from --start into <work_root>/<scene>/long_input.mp4 (his driver needs >= 10 s of real frames)
  2. raw       his preprocess_driver.py on that cut -> $VISTA4D_ROOT/longvideo/runs/tfc_long_<scene>/ (first 10 s at
               24 fps, 672x384; per-window Pi3X + SAM 3). --raw-run <an existing raw run> skips 1-2.
  3. prepare   his prepare_stable_longvideo.py, unchanged (CPU) -> <work_root>/<scene>/long_prepared/: his alignment
               of the windows (the starting point of the merge, and the masks, video and orbit settings).
               --reference <run>/preprocessed uses an existing prepared folder of his instead, read only
  4. merge     scripts/longvideo/merge_windows.py (CPU, ~20 min) -> <work_root>/<scene>/long_reference/: every raw
               window corrected, then blended; repeated frames fixed; view-averaged static map; diagnostics. This is
               the reference for every shot of the scene. --no-merge keeps his prepared folder as the reference.
               A --reference made by our tools (merge_windows.py / global_align.py) is used as is.
  5. scene     pi3_scene.py on the reference's global_reconstruction (so the scene and the reference are the same
               reconstruction: the camera conversion is exact)
  6. register, link   as above; the `vista4dLong` block names the reference, which run_long_shot.py reuses

--scene-builder spatracker keeps the previous path (scripts/scene/build_scene.py: VLM subjects, SpaTracker + SAM 3)
for comparison; it needs the internet (VLM) and the SpaTracker setup in machine.json. TTM scenes still use it.
Flags: --machine (default $SCENE_MACHINE or ./machine.json; only work_root is used by the Pi3X path), --gpu,
--human-height, --dry-run.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "ttm"))
from run_video_shot import Runner, StepFailed, read_json, sha256, write_json  # noqa: E402

FRAMES = 49
LONG_FRAMES, LONG_FPS, LONG_OVERLAP = 240, 24, 17
DEFAULT_ROOT = "/media/external20/morteza_abolghasemi/vista4d"


def recon_run_name(scene: str) -> str:
    return f"tfc_recon_{scene}"


def work_dir(machine_path: Path, scene: str) -> Path:
    machine = read_json(machine_path)
    if not machine or "work_root" not in machine:
        raise StepFailed("preflight", f"machine settings without work_root: {machine_path} "
                                      f"(see docs/VIDEO_PIPELINE.md, setup)")
    return Path(machine["work_root"]) / scene


def work_clip(machine_path: Path, scene: str) -> Path:
    return work_dir(machine_path, scene) / "clip.mp4"


def video_fps(path: Path, default=None):
    try:
        import cv2
    except ImportError:
        return default
    capture = cv2.VideoCapture(str(path))
    fps = capture.get(cv2.CAP_PROP_FPS) or default
    capture.release()
    return fps


def count_frames(path: Path) -> int:
    from run_vista4d_shot import count_frames as count
    return count(path)


# --------------------------------------------------------------------------- shared steps: Pi3X scene, registration

def scene_command(args, recon: Path, out: Path, *, fps, source_video, first_frame=0) -> list[str]:
    command = [sys.executable, str(REPO / "scripts" / "scene" / "pi3_scene.py"), "--recon", str(recon),
               "--scene-id", args.scene, "--output-dir", str(out), "--source-video", str(source_video),
               "--first-source-frame", str(first_frame), "--human-height", f"{args.human_height:g}"]
    if fps:
        command += ["--fps", f"{fps:.9g}"]
    if args.subject_label:
        command += ["--subject-label", args.subject_label]
    return command


def register_command(args, out: Path, video: Path, meters_per_unit) -> list[str]:
    command = ["npm", "run", "video:register", "--", "--scene", args.scene,
               "--environment", str(out / "scene.environment.json"), "--tracking", str(out / "scene.tracking.json"),
               "--meters-per-unit", str(meters_per_unit), "--video", str(video)]
    if args.description:
        command += ["--description", args.description]
    return command


def merge_scale(scene_dir: Path, out: Path):
    """The scale basis and the builder, next to what video:register wrote (as build_scene.py did)."""
    registry = scene_dir / "scene.json"
    document = read_json(registry)
    scale = read_json(out / "scale.json") or {}
    document["scale"] = {k: scale.get(k) for k in ("metersPerUnit", "method", "assumedAdultHeightMeters", "floor",
                                                    "subjects", "cameraHeightMetersAtStart", "warnings")}
    document["sceneBuilder"] = {"method": "pi3x", "output": str(out)}
    write_json(registry, document)


def build_pi3_scene(args, runner: Runner, *, recon: Path, out: Path, fps, source_video: Path, register_video: Path,
                    scene_dir: Path, first_frame=0) -> None:
    code = runner.run("scene", scene_command(args, recon, out, fps=fps, source_video=source_video,
                                             first_frame=first_frame), cwd=REPO, tolerate=lambda c: c == 4)
    if code == 4:
        raise StepFailed("scene", "no floor or no person in the reconstruction: the scene cannot be scaled to metres "
                                  "(see the message above)")
    meters = "<from scale.json>" if args.dry_run else (read_json(out / "scale.json") or {}).get("metersPerUnit")
    runner.run("register", register_command(args, out, register_video, meters), cwd=REPO)
    if not args.dry_run:
        merge_scale(scene_dir, out)


# --------------------------------------------------------------------------- one Vista4D shot (49 frames)

def cut_command(args, clip: Path) -> list[str]:
    return ["ffmpeg", "-y", "-v", "error", "-ss", str(args.start), "-i", str(args.video), "-frames:v", str(FRAMES),
            "-an", "-c:v", "libx264", "-preset", "slow", "-crf", "12", "-pix_fmt", "yuv420p", str(clip)]


def recon_command(args, root: Path, clip: Path) -> list[str]:
    return [str(root / "venv" / "bin" / "python"), str(HERE / "recon_only.py"), "--root", str(root), "--input", str(clip),
            "--run-name", recon_run_name(args.scene), "--gpu", args.gpu, "--wait-for-gpu"]


def link_block(scene_dir: Path, clip: Path, run_name: str, root: Path) -> dict:
    """Write video/<scene>/scene.json `vista4d` (kept beside what video:register wrote; rewritten on every run)."""
    registry = scene_dir / "scene.json"
    document = read_json(registry)
    if document is None:
        raise StepFailed("link", f"{registry} not found: the scene step did not register the scene")
    document["vista4d"] = {"clip": str(clip), "clipSha256": sha256(clip), "reconRun": run_name,
                           "vista4dRoot": str(root), "clipFirstSourceFrame": 0, "frames": FRAMES,
                           "note": "written by scripts/vista4d/new_clip.py; run_vista4d_shot.py takes its defaults from here"}
    write_json(registry, document)
    return document["vista4d"]


def main_single(args, root: Path, scene_dir: Path, runner: Runner) -> int:
    work = work_dir(args.machine, args.scene)
    clip = work / "clip.mp4"
    cut_record = work / "clip.cut.json"
    cut = {"video": str(args.video), "start": args.start, "frames": FRAMES}
    if args.dry_run or read_json(cut_record) != cut or not clip.is_file():
        if not args.dry_run:
            work.mkdir(parents=True, exist_ok=True)
        runner.run("cut", cut_command(args, clip), cwd=REPO)
        if not args.dry_run:
            frames = count_frames(clip)
            if frames != FRAMES:
                raise StepFailed("cut", f"the clip has {frames} frames, not {FRAMES}: the video ends too early")
            write_json(cut_record, cut)
    else:
        print(f"\n=== cut: {clip} unchanged, skipped", flush=True)
    if not args.dry_run and not (root / "tools" / "run_pianist.py").is_file():
        raise StepFailed("recon", f"{root / 'tools' / 'run_pianist.py'} not found (source $VISTA4D_ROOT/env.sh?)")
    runner.run("recon", recon_command(args, root, clip), cwd=REPO)        # run_pianist.py resumes by itself
    recon = root / "runs" / recon_run_name(args.scene) / "recon_and_seg"
    fps = None if args.dry_run else video_fps(clip)
    build_pi3_scene(args, runner, recon=recon, out=work / "pi3_scene", fps=fps, source_video=args.video,
                    register_video=clip, scene_dir=scene_dir)
    if args.dry_run:
        print(f"\n=== link: write the vista4d block into {scene_dir / 'scene.json'}")
        return 0
    block = link_block(scene_dir, clip, recon_run_name(args.scene), root)
    print(f"\n=== link: {scene_dir / 'scene.json'} vista4d = {json.dumps({k: block[k] for k in ('clip', 'reconRun')})}")
    print(f"\nScene '{args.scene}' is ready for Vista4D shots:\n"
          f'  "$VISTA4D_ROOT/venv/bin/python" scripts/vista4d/run_vista4d_shot.py --scene {args.scene} --shot s1 '
          f'--prompt "<camera request>"')
    return 0


# --------------------------------------------------------------------------- a long video (240 frames)

def is_ours(folder: Path) -> bool:
    from use_reference import is_ours as ours
    return ours(folder)


def long_raw_run(args, root: Path) -> Path:
    return Path(args.raw_run) if args.raw_run else root / "longvideo" / "runs" / f"tfc_long_{args.scene}"


def long_input240(raw_run: Path) -> Path:
    """The normalized 240-frame video of a raw run (from its manifest; the default name before it exists)."""
    manifest = read_json(raw_run / "raw_manifest.json")
    if manifest and manifest.get("source", {}).get("normalized_video"):
        return Path(manifest["source"]["normalized_video"])
    return raw_run / "source" / "input_240.mp4"


def long_tools(args, root: Path) -> tuple[Path, Path]:
    return (Path(args.tools_dir or root / "longvideo" / "tools" / "stable_v3"),
            Path(args.runtime_repo or root / "longvideo" / "runtime" / "repo"))


def build_long_commands(args, *, root: Path, cut: Path, raw_run: Path, prepared: Path,
                        reference: Path) -> dict[str, list[str]]:
    tools, _ = long_tools(args, root)
    python = str(root / "venv" / "bin" / "python")
    return {
        "cut": ["ffmpeg", "-y", "-v", "error", "-ss", str(args.start), "-i", str(args.video), "-t", f"{args.long_seconds:g}",
                "-an", "-c:v", "libx264", "-preset", "slow", "-crf", "12", "-pix_fmt", "yuv420p", str(cut)],
        "raw": [python, str(tools / "preprocess_driver.py"), "--root", str(root), "--input", str(cut),
                "--run-name", raw_run.name],
        "prepare": [python, str(tools / "preprocess" / "prepare_stable_longvideo.py"),
                    "--raw-manifest", str(raw_run / "raw_manifest.json"), "--frames", str(LONG_FRAMES),
                    "--fps", str(LONG_FPS), "--overlap", str(LONG_OVERLAP), "--output-dir", str(prepared)],
        "merge": [python, str(REPO / "scripts" / "longvideo" / "merge_windows.py"), "--prepared", str(prepared),
                  "--output-dir", str(reference), "--tools-dir", str(tools), "--overwrite"],
    }


def merged_from(reference: Path, prepared: Path) -> bool:
    """Whether `reference` is a finished merge of exactly this prepared folder (same manifest bytes)."""
    manifest = read_json(reference / "manifest.json") or {}
    source = (manifest.get("derived_from") or {})
    return ((reference / "merge_report.json").is_file() and (prepared / "manifest.json").is_file()
            and source.get("manifest_sha256") == sha256(prepared / "manifest.json"))


def link_long_block(scene_dir: Path, raw_run: Path, input240: Path, reference: Path, root: Path, tools: Path,
                    runtime: Path, prepared: Path | None = None) -> dict:
    registry = scene_dir / "scene.json"
    document = read_json(registry)
    if document is None:
        raise StepFailed("link", f"{registry} not found: the scene step did not register the scene")
    document["vista4dLong"] = {
        "rawRun": str(raw_run), "rawManifest": str(raw_run / "raw_manifest.json"),
        "input240": str(input240), "input240Sha256": sha256(input240) if input240.is_file() else None,
        "reference": str(reference), "referenceManifest": str(reference / "manifest.json"),
        "prepared": str(prepared or reference), "referenceIsOurs": is_ours(reference),
        "frames": LONG_FRAMES, "fps": LONG_FPS, "overlap": LONG_OVERLAP, "toolsDir": str(tools),
        "runtimeRepo": str(runtime), "vista4dRoot": str(root),
        "note": "written by scripts/vista4d/new_clip.py --long; run_long_shot.py takes its inputs from here",
    }
    write_json(registry, document)
    return document["vista4dLong"]


def main_long(args, root: Path, scene_dir: Path, runner: Runner) -> int:
    from run_long_shot import tools_env
    tools, runtime = long_tools(args, root)
    raw_run = long_raw_run(args, root)
    work = work_dir(args.machine, args.scene)
    cut = work / "long_input.mp4"
    given = Path(args.reference) if args.reference else None
    ours_given = given is not None and is_ours(given)
    prepared = given if given is not None else work / "long_prepared"
    reference = given if ours_given or args.no_merge and given is not None else (
        prepared if args.no_merge else work / "long_reference")
    commands = build_long_commands(args, root=root, cut=cut, raw_run=raw_run, prepared=prepared, reference=reference)
    if args.raw_run:
        print(f"\n=== cut, raw: using the existing raw run {raw_run}", flush=True)
        if not args.dry_run and not (raw_run / "raw_manifest.json").is_file():
            raise StepFailed("raw", f"{raw_run / 'raw_manifest.json'} not found or not readable")
    else:
        if not args.dry_run:
            if not (tools / "preprocess_driver.py").is_file():
                raise StepFailed("raw", f"{tools / 'preprocess_driver.py'} not found (--tools-dir?)")
            work.mkdir(parents=True, exist_ok=True)
        if args.dry_run or not cut.is_file():
            runner.run("cut", commands["cut"], cwd=REPO)
        runner.run("raw", commands["raw"], cwd=root)     # resumable: the driver keeps its own state
    input240 = long_input240(raw_run)
    if given is not None:
        kind = "our corrected reconstruction, used as is" if ours_given else "his prepared run, read only"
        print(f"\n=== prepare: using {given} ({kind})", flush=True)
        if not args.dry_run and not (given / "global_reconstruction" / "cameras.npz").is_file():
            raise StepFailed("prepare", f"{given / 'global_reconstruction' / 'cameras.npz'} not found or not readable")
    elif args.dry_run or not (prepared / "manifest.json").is_file():
        runner.run("prepare", commands["prepare"], cwd=root, env=tools_env(root, runtime),
                   log=None if args.dry_run else work / "long_prepared.log")
    else:
        print(f"\n=== prepare: {prepared} exists, skipped", flush=True)
    if not ours_given and not args.no_merge:
        if not args.dry_run and merged_from(reference, prepared):
            print(f"\n=== merge: {reference} is already the merge of {prepared}, skipped", flush=True)
        else:
            if not args.dry_run:
                work.mkdir(parents=True, exist_ok=True)
            runner.run("merge", commands["merge"], cwd=REPO, env=tools_env(root, runtime),
                       log=None if args.dry_run else work / "long_merge.log")
    elif args.no_merge:
        print(f"\n=== merge: skipped (--no-merge): the reference is his prepared folder {reference}", flush=True)
    build_pi3_scene(args, runner, recon=reference / "global_reconstruction", out=work / "pi3_scene_long",
                    fps=LONG_FPS, source_video=input240, register_video=input240, scene_dir=scene_dir)
    if args.dry_run:
        print(f"\n=== link: write the vista4dLong block into {scene_dir / 'scene.json'}")
        return 0
    block = link_long_block(scene_dir, raw_run, input240, reference, root, tools, runtime, prepared)
    print(f"\n=== link: {scene_dir / 'scene.json'} vista4dLong = {json.dumps({k: block[k] for k in ('rawRun', 'reference')})}")
    print(f"\nScene '{args.scene}' is ready for long shots:\n"
          f'  "$VISTA4D_ROOT/venv/bin/python" scripts/vista4d/run_long_shot.py --scene {args.scene} --shot s1 '
          f'--prompt "<camera request for the whole 10 s>"')
    return 0


# --------------------------------------------------------------------------- the previous path (SpaTracker)

def main_spatracker(args, root: Path, scene_dir: Path, runner: Runner) -> int:
    clip = work_clip(args.machine, args.scene)
    scene = [sys.executable, str(REPO / "scripts" / "scene" / "build_scene.py"), "--scene", args.scene,
             "--video", str(args.video), "--start", str(args.start), "--frames", str(FRAMES), "--prompt", args.prompt,
             "--machine", str(args.machine)]
    if args.description:
        scene += ["--description", args.description]
    code = runner.run("scene", scene, cwd=REPO, tolerate=lambda c: c == 3)
    if code == 3:
        print(f"\nstopped for review: check {clip.parent / 'subjects' / 'subjects.json'}, then rerun without --review")
        return 3
    runner.run("recon", recon_command(args, root, clip), cwd=REPO)
    if not args.dry_run:
        link_block(scene_dir, clip, recon_run_name(args.scene), root)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scene", required=True, help="scene name (lowercase letters, digits, hyphens)")
    ap.add_argument("--video", type=Path, help="the source film (not needed with --long --raw-run)")
    ap.add_argument("--start", type=float, default=0.0, help="seconds into --video of the first frame")
    ap.add_argument("--description", help="what the scene shows: stored in scene.json, Vista4D's default scene prompt")
    ap.add_argument("--subject-label", help="label of the main person (what the director's 'him'/'her' binds to)")
    ap.add_argument("--human-height", type=float, default=1.75, help="assumed stature for the metres (default 1.75)")
    ap.add_argument("--scene-builder", choices=("pi3", "spatracker"), default="pi3")
    ap.add_argument("--prompt", default="", help="--scene-builder spatracker: camera request, hint for what to segment")
    ap.add_argument("--machine", type=Path, default=Path(os.environ.get("SCENE_MACHINE", REPO / "machine.json")))
    ap.add_argument("--vista4d-root", type=Path, default=Path(os.environ.get("VISTA4D_ROOT", DEFAULT_ROOT)))
    ap.add_argument("--gpu", default="auto")
    ap.add_argument("--long", action="store_true", help="a 10 s scene for Morteza's long-video pipeline (see above)")
    ap.add_argument("--long-seconds", type=float, default=10.5, help="--long: length of the cut (>= 10 s needed)")
    ap.add_argument("--raw-run", type=Path, help="--long: use this existing raw run instead of cutting and reconstructing")
    ap.add_argument("--reference", type=Path,
                    help="--long: an existing prepared folder (<run>/preprocessed) to build the scene from, read only, "
                         "instead of running the prepare step (e.g. when the raw run's receipts are not readable)")
    ap.add_argument("--no-merge", action="store_true",
                    help="--long: keep his prepared folder as the reference (skip merge_windows.py)")
    ap.add_argument("--tools-dir", type=Path, help="--long: Morteza's tools (default $VISTA4D_ROOT/longvideo/tools/stable_v3)")
    ap.add_argument("--runtime-repo", type=Path, help="--long: his patched runtime (default $VISTA4D_ROOT/longvideo/runtime/repo)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    if args.video is None and not (args.long and args.raw_run):
        ap.error("--video is required (except with --long --raw-run)")
    if args.long and args.scene_builder == "spatracker":
        ap.error("--long builds its scene from the global reconstruction (Pi3X); --scene-builder spatracker is single-shot only")

    root = args.vista4d_root
    scene_dir = REPO / "video" / args.scene
    runner = Runner(args.dry_run)
    try:
        if args.long:
            return main_long(args, root, scene_dir, runner)
        if args.scene_builder == "spatracker":
            return main_spatracker(args, root, scene_dir, runner)
        return main_single(args, root, scene_dir, runner)
    except StepFailed as exc:
        print(f"\nFAILED at {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
