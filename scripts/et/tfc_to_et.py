#!/usr/bin/env python3
"""Write planned shots of E.T. scenes back in E.T.'s own trajectory format.

For each id in a list, reads <root>/video/et_<id>/shots/<shot>/trajectory.json
(our scene frame), samples it at every E.T. frame (25 fps, the sample's own
frame count), converts it to E.T.'s world and writes <out>/<id>.txt as KITTI
camera-to-world lines, the same layout as et-data/traj/<id>.txt.

    $PY scripts/et/tfc_to_et.py --root /media/external20/arian_fathi/work/et/scenes \
        --list <root>/lists/pure_n200_s0.txt --shot ours-pinned-caption \
        --out /media/external20/arian_fathi/work/et/preds/ours-pinned-caption/pure
"""

import argparse
import json
import sys
from pathlib import Path

import numpy as np
from scipy.spatial.transform import Rotation, Slerp

sys.path.insert(0, str(Path(__file__).resolve().parent))
import et_lib as el  # noqa: E402


def sample_trajectory(doc, frames):
    s = doc["samples"]
    t = np.array([float(x["t"]) for x in s])
    p = np.array([x["position"] for x in s], float)
    q = np.array([x["rotation"] for x in s], float)
    times = np.clip(np.arange(frames) / el.FPS, t[0], t[-1])
    pos = np.stack([np.interp(times, t, p[:, j]) for j in range(3)], axis=1)
    rot = Slerp(t, Rotation.from_quat(q))(times).as_matrix()
    return pos, rot


def to_et(pos_scene, rot_scene, c):
    c2w = np.tile(np.eye(4), (len(pos_scene), 1, 1))
    c2w[:, :3, :3] = el.rotations_scene_to_et(rot_scene)
    c2w[:, :3, 3] = el.points_scene_to_et(pos_scene, c)
    return c2w


GROUND_TRUTH = "@ground-truth"


def convert(root, sample_id, shot):
    """--shot @ground-truth reads E.T.'s own camera from the scene (round-trip check)."""
    base = Path(root) / "video" / f"et_{sample_id}"
    meta = json.loads((base / "scene.json").read_text())["et"]
    if shot == GROUND_TRUTH:
        doc = json.loads((base / "source" / "scene.tracking.json").read_text())["cameraTrajectory"]
    else:
        doc = json.loads((base / "shots" / shot / "trajectory.json").read_text())
    pos, rot = sample_trajectory(doc, meta["frames"])
    return to_et(pos, rot, meta["floorOffsetEt"])


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--list", type=Path, required=True)
    p.add_argument("--shot", required=True)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    done, missing = 0, []
    for sample_id in args.list.read_text().split():
        try:
            (args.out / f"{sample_id}.txt").write_text(el.kitti_lines(convert(args.root, sample_id, args.shot)))
            done += 1
        except FileNotFoundError:
            missing.append(sample_id)
    (args.out / "missing.txt").write_text("\n".join(missing) + ("\n" if missing else ""))
    print(f"{done} trajectories -> {args.out}" + (f"   ({len(missing)} without a planned shot, see missing.txt)" if missing else ""))


if __name__ == "__main__":
    main()
