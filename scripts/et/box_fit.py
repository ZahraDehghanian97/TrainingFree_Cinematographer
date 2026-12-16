#!/usr/bin/env python3
"""Does our human box fit E.T.'s first frame, and does a misfit explain the pinned run's pull-outs?

For each sample, the box our scenes use (et_lib.BOX_SIZE, centre et_lib.BOX_DROP below the hip)
is projected into E.T.'s first camera with the sample's own intrinsics:
  fits         all 8 corners in front of the camera and inside the image
  top cut      only the top edge is outside (head out of frame: a medium or close shot)
  bottom cut   only the bottom edge is outside (feet out)
  top+bottom   both (a close-up: the box is taller than the frame)
  side cut     cut left/right only
  behind       a corner is behind the camera
Then, per category: the pinned run's frame accuracy, and how often it predicts a pull-out
where E.T.'s camera does not pull out (labels from DIRECTOR's own segmentation).

    $PY_ET scripts/et/box_fit.py --et .../et-data --director .../DIRECTOR --list <list> \
        --pred pinned=<pred dir> [--pred free=<pred dir>]
"""

import argparse
import collections
import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import et_lib as el  # noqa: E402


def read_poses(path):
    rows = np.loadtxt(path, ndmin=2).reshape(-1, 3, 4)
    c2w = np.tile(np.eye(4), (len(rows), 1, 1))
    c2w[:, :3, :4] = rows
    return c2w


def box_corners_et(hip):
    """Our scene box around one hip point, in E.T. coordinates (y points down)."""
    centre = np.asarray(hip, float) + np.array([0.0, el.BOX_DROP, 0.0])
    half = np.array(el.BOX_SIZE) / 2
    signs = np.array([[sx, sy, sz] for sx in (-1, 1) for sy in (-1, 1) for sz in (-1, 1)], float)
    return centre + signs * half


def classify(c2w, hip, intr):
    fx, fy, cx, cy = (float(v) for v in intr)
    w, h = 2 * cx, 2 * cy
    pts = box_corners_et(hip)
    cam = (c2w[:3, :3].T @ (pts - c2w[:3, 3]).T).T
    if (cam[:, 2] <= 0.05).any():
        return "behind", None
    u = fx * cam[:, 0] / cam[:, 2] + cx
    v = fy * cam[:, 1] / cam[:, 2] + cy
    top_out, bottom_out = v.min() < 0, v.max() > h          # image v grows downward; top of the box = smallest v
    side_out = u.min() < 0 or u.max() > w
    height_ratio = float((v.max() - v.min()) / h)
    if top_out and bottom_out:
        kind = "top+bottom"
    elif top_out:
        kind = "top cut"
    elif bottom_out:
        kind = "bottom cut"
    elif side_out:
        kind = "side cut"
    else:
        kind = "fits"
    return kind, height_ratio


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--et", type=Path, required=True)
    p.add_argument("--director", type=Path, required=True)
    p.add_argument("--list", type=Path, required=True)
    p.add_argument("--pred", action="append", default=[], help="name=<pred dir>")
    p.add_argument("--out", type=Path, default=None)
    args = p.parse_args()

    import torch
    sys.path.insert(0, str(args.director))
    from src.metrics.modules.caption import CAM_INDEX_TO_PATTERN, CaptionMetrics
    seg = CaptionMetrics(num_classes=27)
    pull = {i for i, name in CAM_INDEX_TO_PATTERN.items() if "pull_out" in str(name)}

    ids = args.list.read_text().split()
    kind, ratio = {}, {}
    for i in ids:
        c2w = read_poses(args.et / "traj" / f"{i}.txt")[0]
        hip = np.load(args.et / "char" / f"{i}.npy")[0]
        intr = np.load(args.et / "intrinsics" / f"{i}.npy")
        kind[i], ratio[i] = classify(c2w, hip, intr)
    counts = collections.Counter(kind.values())
    order = ["fits", "side cut", "bottom cut", "top cut", "top+bottom", "behind"]
    print(f"== box in E.T.'s first frame ({len(ids)} samples)")
    for k in order:
        if counts[k]:
            r = [ratio[i] for i in ids if kind[i] == k and ratio[i] is not None]
            print(f"   {k:11s} {counts[k]:4d}  ({100 * counts[k] / len(ids):4.1f}%)"
                  + (f"   box height / image height: median {np.median(r):.2f}" if r else ""))
    report = {"counts": dict(counts), "methods": {}}

    for spec in args.pred:
        name, folder = spec.split("=", 1)
        rows = collections.defaultdict(lambda: {"n": 0, "acc": [], "falsePull": [], "gtPull": []})
        for i in ids:
            f = Path(folder) / f"{i}.txt"
            if not f.exists():
                continue
            gt = np.load(args.et / "cam_segments" / f"{i}.npy").astype(int)
            pr = np.asarray(seg.segment_camera_trajectories(torch.tensor(read_poses(f), dtype=torch.float32)), int)[: len(gt)]
            gt_pull = np.isin(gt, list(pull))
            r = rows[kind[i]]
            r["n"] += 1
            r["acc"].append(float((pr == gt).mean()))
            r["falsePull"].append(float((np.isin(pr, list(pull)) & ~gt_pull).mean()))
            r["gtPull"].append(float(gt_pull.mean()))
        print(f"\n== {name}: by box fit")
        print(f"   {'fit':11s} {'n':>4s} {'frame acc':>10s} {'false pull-out':>15s} {'E.T. pull-out':>14s}")
        report["methods"][name] = {}
        for k in order:
            r = rows.get(k)
            if not r or not r["n"]:
                continue
            row = {"n": r["n"], "frameAccuracy": float(np.mean(r["acc"])),
                   "falsePullOutShare": float(np.mean(r["falsePull"])), "etPullOutShare": float(np.mean(r["gtPull"]))}
            report["methods"][name][k] = row
            print(f"   {k:11s} {row['n']:4d} {row['frameAccuracy']:10.3f} {row['falsePullOutShare']:15.3f} {row['etPullOutShare']:14.3f}")
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps({**report, "perSample": {i: [kind[i], ratio[i]] for i in ids}}, indent=2))


if __name__ == "__main__":
    main()
