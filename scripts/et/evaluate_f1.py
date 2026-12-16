#!/usr/bin/env python3
"""E.T.'s motion-tag F1, computed with DIRECTOR's own metric code (not re-implemented).

DIRECTOR (src/metrics/modules/caption.py, CaptionMetrics) labels every frame step
of a trajectory with one of 27 translation patterns (in the camera's own axes,
25 fps, its thresholds and smoothing), and compares them frame by frame with the
dataset's cam_segments, as a weighted precision / recall / F1.

    $PY_ET scripts/et/evaluate_f1.py --et .../et-data --director .../DIRECTOR \
        --list <root>/lists/pure_n200_s0.txt --pred gt                # sanity: ~1.0
    $PY_ET scripts/et/evaluate_f1.py ... --pred .../preds/ours-pinned-caption/pure

--pred gt evaluates E.T.'s own trajectories; their labels came from the same code,
so the result must be close to 1.0, which checks the whole format chain.
"""

import argparse
import json
import sys
from pathlib import Path

import numpy as np


def read_poses(path):
    rows = np.loadtxt(path, ndmin=2).reshape(-1, 3, 4)
    c2w = np.tile(np.eye(4), (len(rows), 1, 1))
    c2w[:, :3, :4] = rows
    return c2w


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--et", type=Path, required=True)
    p.add_argument("--director", type=Path, required=True, help="a clone of github.com/robincourant/DIRECTOR")
    p.add_argument("--list", type=Path, required=True)
    p.add_argument("--pred", required=True, help="'gt' or a folder of <id>.txt trajectories")
    p.add_argument("--out", type=Path, default=None, help="JSON file for the result")
    args = p.parse_args()

    import torch
    sys.path.insert(0, str(args.director))
    from src.metrics.modules.caption import CaptionMetrics

    metric = CaptionMetrics(num_classes=27)
    used, skipped = 0, []
    for sample_id in args.list.read_text().split():
        pred_path = (args.et / "traj" if args.pred == "gt" else Path(args.pred)) / f"{sample_id}.txt"
        if not pred_path.exists():
            skipped.append(sample_id)
            continue
        poses = read_poses(pred_path)
        labels = np.load(args.et / "cam_segments" / f"{sample_id}.npy").astype(int)
        if len(poses) != len(labels) + 1:
            skipped.append(sample_id)
            continue
        # CaptionMetrics.update drops the last label after masking, so pad one.
        raw = torch.tensor(np.r_[labels, labels[-1]])[None]
        mask = torch.ones(1, len(poses))
        metric.update(torch.tensor(poses, dtype=torch.float32)[None], raw, mask)
        used += 1
    precision, recall, f1 = (float(v) for v in metric.compute())
    result = {"pred": args.pred, "list": str(args.list), "samples": used, "skipped": len(skipped),
              "precision": precision, "recall": recall, "f1": f1}
    print(json.dumps(result, indent=2))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps({**result, "skippedIds": skipped}, indent=2))


if __name__ == "__main__":
    main()
