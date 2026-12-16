#!/usr/bin/env python3
"""Turn E.T. samples into scene folders our prompt pipeline runs on unchanged.

Each sample becomes <root>/video/et_<id>/ with the files scripts/video-prompt.ts
(generateShot) reads, so planning a sample is exactly a normal shot of a scene:

  environment/manifest.json, environment/et_<id>.json   the scene: floor + one human box
  scene.json                                             registry (metres per unit = 1) + an "et" block
  source/scene.tracking.json                             E.T.'s camera per frame (start pin, lens)
  caption.txt, caption_cam.txt                           the two E.T. captions

The scene JSON is built from a template scene of ours (default: the pianist
scene), so every field our loader expects is present; only the clock, the
subject's track and size, the floor position and labels are replaced.

    $PY scripts/et/et_to_scene.py --et /media/external20/morteza_abolghasemi/et-data \
        --split pure --count 200 --seed 0 --root /media/external20/arian_fathi/work/et/scenes

writes the chosen ids to <root>/lists/<split>_n<count>_s<seed>.txt (the same list
is used for our planner and LAMP).

--subject-box fit (for the pinned start) sizes the subject from E.T.'s opening frame:
the largest head-anchored box of et_lib.SUBJECT_TIERS (full, waist-up, head-shoulders,
head) that the first camera shows whole. When not even the head box is in frame, the
full box is kept, the scene is marked et.subjectInFirstFrame = false, and the id goes
to <root>/lists/<list>_unframed.txt. Write these scenes to their own root, and pass
--copy-drafts-from <old root> to reuse the director drafts already paid for:

    $PY scripts/et/et_to_scene.py --et ... --ids <old root>/lists/pure_n200_s0.txt --split pure \
        --root .../scenes-fit --subject-box fit --copy-drafts-from .../scenes
"""

import argparse
import copy
import hashlib
import json
import shutil
import sys
from pathlib import Path

import numpy as np
from scipy.spatial.transform import Rotation

sys.path.insert(0, str(Path(__file__).resolve().parent))
import et_lib as el  # noqa: E402

DEFAULT_TEMPLATE = "video/pianist-long-aligned"


def choose_ids(et_dir, split, count, seed):
    ids = sorted((Path(et_dir) / f"{split}_test_split.txt").read_text().split())
    if count and count < len(ids):
        rng = np.random.default_rng(seed)
        ids = sorted(rng.choice(ids, size=count, replace=False).tolist())
    return ids


def scene_name(sample_id):
    return f"et_{sample_id}"


def subject_box(sample, mode):
    """(tier, size, drop, in_first_frame) for this sample's subject box."""
    if mode == "full":
        return "full", el.BOX_SIZE, el.BOX_DROP, None
    chosen = el.choose_subject_box(sample["traj"][0], sample["char"][0], sample["intrinsics"])
    if chosen is None:
        return "full", el.BOX_SIZE, el.BOX_DROP, False
    tier, size, drop = chosen
    return tier, size, drop, True


def build_environment(template, name, sample, c, box=("full", el.BOX_SIZE, el.BOX_DROP, None)):
    env = copy.deepcopy(template)
    frames = len(sample["char"])
    duration = (frames - 1) / el.FPS
    times = np.arange(frames) / el.FPS
    tier, size, drop, _ = box
    centres = el.subject_box_centres(sample["char"], c, drop)
    env["id"] = env["promptExampleId"] = name
    env["prompt"] = f"E.T. sample {sample['id']}: one character (hip track as a human-sized box) on a floor"
    env["clock"] = {"durationSeconds": duration, "timeDomain": "playback", "fpsHint": el.FPS}
    subjects = [e for e in env["entities"] if e.get("layout", {}).get("role") == "subject"]
    if len(subjects) != 1:
        raise ValueError("the template scene must have exactly one subject entity")
    subject = subjects[0]
    subject["label"] = "Main character"
    subject["transform"]["position"] = {"interpolation": "linear", "extrapolation": "hold",
                                        "keyframes": [{"t": float(t), "value": p.tolist()} for t, p in zip(times, centres)]}
    subject["transform"]["rotation"] = [0, 0, 0, 1]
    subject["transform"]["scale"] = {"interpolation": "step", "extrapolation": "hold",
                                     "keyframes": [{"t": 0, "value": list(size)}]}
    subject.setdefault("layout", {})["purpose"] = (
        f"E.T. hip point as a {tier} box {size[0]} x {size[1]} x {size[2]} m hanging from the head top "
        f"{el.HEAD_TOP_ABOVE_HIP:.2f} m above the hip (centre {drop:+.3f} m below the hip); "
        f"floor {el.HIP_HEIGHT} m below the median hip")
    x0, z0 = float(centres[0, 0]), float(centres[0, 2])
    for entity in env["entities"]:
        if entity is subject:
            continue
        position = entity.get("transform", {}).get("position")
        if isinstance(position, dict) and "keyframes" in position:
            for key in position["keyframes"]:
                key["value"] = [x0, key["value"][1], z0]
        elif isinstance(position, list) and len(position) == 3:
            entity["transform"]["position"] = [x0, position[1], z0]
    env["world"]["ground"]["y"] = 0
    env["world"]["overviewCamera"] = {"position": [x0 + 4.0, 3.0, z0 + 6.0], "target": [x0, 1.0, z0]}
    for anchor in env.get("semanticAnchors", []):
        if anchor.get("entityId") == subject["id"]:
            anchor["label"] = "Main character"
    return env


def build_tracking(name, sample, c):
    frames = len(sample["traj"])
    R = el.rotations_et_to_scene(sample["traj"][:, :3, :3])
    p = el.points_et_to_scene(sample["traj"][:, :3, 3], c)
    q = Rotation.from_matrix(R).as_quat()
    fx, fy, cx, cy = (float(v) for v in sample["intrinsics"])
    intr = {"fx": fx, "fy": fy, "cx": cx, "cy": cy, "imageSize": [2 * cx, 2 * cy]}
    return {
        "schemaVersion": "1.0", "kind": "et-sample-tracking", "environmentId": name,
        "source": {"frames": frames, "fps": el.FPS, "dataset": "E.T.", "sampleId": sample["id"]},
        "cameraTrajectory": {
            "id": "et-ground-truth-camera", "poseConvention": "cameraToWorld",
            "samples": [{"t": i / el.FPS, "position": p[i].tolist(), "rotation": q[i].tolist(), "intrinsics": intr}
                        for i in range(frames)],
        },
    }


def write_scene(root, template_env, template_manifest, sample, split, box_mode="full", drafts_from=None):
    name = scene_name(sample["id"])
    base = Path(root) / "video" / name
    c = el.floor_offset(sample["char"])
    box = subject_box(sample, box_mode)
    env = build_environment(template_env, name, sample, c, box)
    (base / "environment").mkdir(parents=True, exist_ok=True)
    (base / "source").mkdir(parents=True, exist_ok=True)
    env_path = base / "environment" / f"{name}.json"
    env_path.write_text(json.dumps(env, indent=1))
    manifest = copy.deepcopy(template_manifest)
    entry = manifest["environments"][0]
    entry.update({"id": name, "promptExampleId": name, "title": f"E.T. {sample['id']}",
                  "prompt": env["prompt"], "durationSeconds": env["clock"]["durationSeconds"],
                  "url": f"/environments/{name}.json",
                  "optimizedTrajectoryUrl": f"/trajectories/optimized/{name}-camera.json",
                  "optimizedTrajectoryStale": True})
    manifest["environments"] = [entry]
    (base / "environment" / "manifest.json").write_text(json.dumps(manifest, indent=1))
    (base / "source" / "scene.tracking.json").write_text(json.dumps(build_tracking(name, sample, c)))
    (base / "caption.txt").write_text(sample["caption"] + "\n", encoding="utf-8")
    (base / "caption_cam.txt").write_text(sample["caption_cam"] + "\n", encoding="utf-8")
    registry = {
        "schemaVersion": "1.0", "kind": "videoScene", "sceneId": name, "sourceEnvironmentId": name,
        "sourceEnvironmentSha256": hashlib.sha256(env_path.read_bytes()).hexdigest(),
        "metersPerTrackerUnitApplied": 1.0, "description": sample["caption"],
        "et": {"sampleId": sample["id"], "split": split, "frames": len(sample["traj"]), "fps": el.FPS,
               "floorOffsetEt": c, "mapping": "p_scene = diag(1,-1,-1) p_et + (0, floorOffsetEt, 0); "
                                              "R_scene = F R_et F",
               "fovYDegrees": el.fov_y_degrees(sample["intrinsics"]),
               "box": {"mode": box_mode, "tier": box[0], "size": list(box[1]), "dropBelowHip": box[2],
                       "hipHeight": el.HIP_HEIGHT, "headTopAboveHip": el.HEAD_TOP_ABOVE_HIP},
               "subjectInFirstFrame": box[3]},
    }
    (base / "scene.json").write_text(json.dumps(registry, indent=2))
    if drafts_from:   # the director sees only the caption, so its drafts do not depend on the box
        for cache in (Path(drafts_from) / "video" / name).glob("director-cache-*.json"):
            if not (base / cache.name).exists():
                shutil.copy2(cache, base / cache.name)
    return name


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--et", type=Path, required=True, help="the et-data folder")
    p.add_argument("--split", choices=["pure", "mixed", "full"], required=True)
    p.add_argument("--count", type=int, default=200, help="0 = the whole test split")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--ids", type=Path, default=None, help="use this list of ids instead of sampling")
    p.add_argument("--root", type=Path, required=True, help="output root (gets video/ and lists/)")
    p.add_argument("--template", type=Path, default=Path(DEFAULT_TEMPLATE),
                   help="a scene folder of ours to copy the scene layout from")
    p.add_argument("--subject-box", choices=["full", "fit"], default="full",
                   help="full: the 1.75 m person (default); fit: the largest box E.T.'s first frame shows whole")
    p.add_argument("--copy-drafts-from", type=Path, default=None,
                   help="another scene root: copy its director-cache-*.json files into the new scenes")
    args = p.parse_args()

    tpl_env_path = next(q for q in sorted((args.template / "environment").glob("*.json")) if q.name != "manifest.json")
    template_env = json.loads(tpl_env_path.read_text())
    template_manifest = json.loads((args.template / "environment" / "manifest.json").read_text())

    ids = args.ids.read_text().split() if args.ids else choose_ids(args.et, args.split, args.count, args.seed)
    (args.root / "lists").mkdir(parents=True, exist_ok=True)
    list_name = args.ids.stem if args.ids else f"{args.split}_n{args.count or len(ids)}_s{args.seed}"
    made, failed, unframed, tiers = [], [], [], {}
    for sample_id in ids:
        try:
            sample = el.load_sample(args.et, sample_id)
            if len(sample["traj"]) < 2:
                raise ValueError("fewer than 2 frames")
            write_scene(args.root, template_env, template_manifest, sample, args.split,
                        args.subject_box, args.copy_drafts_from)
            box = subject_box(sample, args.subject_box)   # deterministic: the same box write_scene used
            made.append(sample_id)
            tiers[box[0]] = tiers.get(box[0], 0) + 1
            if box[3] is False:
                unframed.append(sample_id)
        except Exception as e:   # one broken sample must not stop the batch
            failed.append({"id": sample_id, "error": str(e)})
    (args.root / "lists" / f"{list_name}.txt").write_text("\n".join(made) + "\n")
    (args.root / "lists" / f"{list_name}.failed.json").write_text(json.dumps(failed, indent=1))
    if args.subject_box == "fit":
        (args.root / "lists" / f"{list_name}_unframed.txt").write_text("\n".join(unframed) + ("\n" if unframed else ""))
        print("subject boxes: " + ", ".join(f"{k} {n}" for k, n in tiers.items())
              + f"   ({len(unframed)} with nothing in the first frame: lists/{list_name}_unframed.txt)")
    print(f"{len(made)} scenes -> {args.root}/video/et_*   list: {args.root}/lists/{list_name}.txt"
          + (f"   ({len(failed)} failed, see .failed.json)" if failed else ""))


if __name__ == "__main__":
    main()
