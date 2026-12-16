#!/usr/bin/env python3
"""Place LAMP's E.T. runs on their samples, as shots tfc_to_et.py converts like ours.

Uses the pianist adapter's functions (scripts/competitors/lamp_to_tfc.py), so the
placement is identical to the pianist comparison:
  time   LAMP's 81 frames spread over the sample's duration, resampled at 25 fps
  turn   LAMP's first camera gets E.T.'s first camera orientation
  scale  first camera-to-character distance = E.T.'s
  modes  subject: LAMP's offset from its subject, applied to E.T.'s real character track
         world:   LAMP's camera motion played from E.T.'s first camera, ignoring the character
  lens   the sample's own (from intrinsics)
The start comes from the scene's tracking file (E.T.'s camera at frame 0), so this
does not depend on any of our runs.

    $PY scripts/et/lamp_et_place.py --scenes /media/external20/arian_fathi/work/et/scenes \
        --list <list> --lamp-runs $W/runs/lamp_et/caption --shot-prefix lamp-caption
writes shots lamp-caption-subject and lamp-caption-world in each scene.
"""

import argparse
import json
import sys
from pathlib import Path

import numpy as np
from scipy.spatial.transform import Rotation

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "competitors"))
import lamp_to_tfc as lt  # noqa: E402


def scene_inputs(scene_dir):
    env_path = next(q for q in sorted((scene_dir / "environment").glob("*.json")) if q.name != "manifest.json")
    env = json.loads(env_path.read_text())
    subject = next(e for e in env["entities"] if e.get("layout", {}).get("role") == "subject")
    tracking = json.loads((scene_dir / "source" / "scene.tracking.json").read_text())
    first = tracking["cameraTrajectory"]["samples"][0]
    meta = json.loads((scene_dir / "scene.json").read_text())["et"]
    return {"env": env, "man": lt.track_sampler(subject),
            "startPosition": np.array(first["position"], float),
            "startRotation": Rotation.from_quat(first["rotation"]).as_matrix(),
            "fov": float(meta["fovYDegrees"]), "frames": int(meta["frames"]), "fps": float(meta["fps"])}


def place_one(scene_dir, run_dir, mode, shot):
    sc = scene_inputs(scene_dir)
    duration = (sc["frames"] - 1) / sc["fps"]
    times = np.arange(sc["frames"]) / sc["fps"]
    p, R, o = lt.load_lamp(run_dir / "lamp_path.npz")
    p, R, o = lt.resample(p, R, o, times, duration)
    pos, rot, info = lt.place(p, R, o, sc["startPosition"], sc["startRotation"], sc["man"], times, mode)
    out = scene_dir / "shots" / shot
    out.mkdir(parents=True, exist_ok=True)
    doc = lt.trajectory_document(sc["env"]["id"], duration, sc["fov"], times, pos, rot, "lamp")
    (out / "trajectory.json").write_text(json.dumps(doc))
    record = json.loads((run_dir / "run.json").read_text())
    (out / "metadata.json").write_text(json.dumps({
        "origin": "competitor-lamp", "placement": mode, "lampRun": str(run_dir),
        "cameraChain": record.get("cameraChain"), "prompt": record.get("prompt"),
        "scaleMetresPerLampUnit": info["scale"], "startShiftMetres": float(np.linalg.norm(info["startShift"])),
        "checks": lt.path_checks(pos, rot, sc["man"](times)),
    }, indent=2))


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--scenes", type=Path, required=True)
    p.add_argument("--list", type=Path, required=True)
    p.add_argument("--lamp-runs", type=Path, required=True)
    p.add_argument("--shot-prefix", default="lamp-caption")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--modes", nargs="+", default=["subject", "world"], choices=["subject", "world"])
    args = p.parse_args()
    done, missing, failed = 0, [], []
    for sample_id in args.list.read_text().split():
        run = args.lamp_runs / sample_id / f"seed{args.seed}"
        if not (run / "lamp_path.npz").exists():
            missing.append(sample_id)
            continue
        for mode in args.modes:
            try:
                place_one(args.scenes / "video" / f"et_{sample_id}", run, mode, f"{args.shot_prefix}-{mode}")
                done += 1
            except Exception as e:   # e.g. LAMP's first camera on its subject: no scale can be set
                failed.append({"id": sample_id, "mode": mode, "error": str(e)})
    print(f"{done} shots placed, {len(missing)} samples without a LAMP run, {len(failed)} failed")
    if failed:
        out = args.lamp_runs / f"place-failed-{args.list.stem}.json"
        out.write_text(json.dumps(failed, indent=1))
        print(f"  failures -> {out}")


if __name__ == "__main__":
    main()
