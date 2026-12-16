#!/usr/bin/env python3
"""Look inside E.T.'s F1: same-sample comparison, failures, confusions, and the start pose.

Uses DIRECTOR's own labelling (CaptionMetrics.segment_camera_trajectories), so every
label here is the one the official F1 uses.

    $PY_ET scripts/et/analyze_f1.py --et .../et-data --director .../DIRECTOR --scenes <scene root> \
        --list <list> --method pinned=<pred dir> --method free=<pred dir> [--method lamp=<pred dir>]

Reports
  1. F1 on the samples every method planned (fair), and F1 with failures counted as wrong
  2. failure reasons, from each shot's error.txt
  3. per-sample frame accuracy: which method wins on the same sample
  4. how E.T.'s first camera is aimed (angle between its view axis and the character)
     against the pinned run's accuracy: a pinned start inherits that aim
  5. the most frequent (ground truth -> predicted) label confusions per method
"""

import argparse
import collections
import json
import sys
from pathlib import Path

import numpy as np


def read_poses(path):
    rows = np.loadtxt(path, ndmin=2).reshape(-1, 3, 4)
    c2w = np.tile(np.eye(4), (len(rows), 1, 1))
    c2w[:, :3, :4] = rows
    return c2w


def weighted_f1(preds, targets, num_classes=27):
    import torch
    from torchmetrics.functional import f1_score
    p = torch.tensor(np.concatenate(preds))
    t = torch.tensor(np.concatenate(targets))
    return float(f1_score(p, t, task="multiclass", num_classes=num_classes, average="weighted"))


def first_camera_aim(et, sample_id):
    """Degrees between E.T.'s first camera view axis (OpenCV +z) and the direction to the character."""
    c2w = read_poses(et / "traj" / f"{sample_id}.txt")[0]
    hip = np.load(et / "char" / f"{sample_id}.npy")[0]
    to_hip = hip - c2w[:3, 3]
    forward = c2w[:3, 2]
    return float(np.degrees(np.arccos(np.clip(forward @ to_hip / np.linalg.norm(to_hip), -1, 1))))


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--et", type=Path, required=True)
    p.add_argument("--director", type=Path, required=True)
    p.add_argument("--scenes", type=Path, required=True)
    p.add_argument("--list", type=Path, required=True)
    p.add_argument("--method", action="append", required=True, help="name=<pred dir>; the shot name is the dir's parent name")
    p.add_argument("--exclude", type=Path, default=None,
                   help="ids to leave out, e.g. <list>_unframed.txt from et_to_scene.py --subject-box fit")
    p.add_argument("--out", type=Path, default=None)
    args = p.parse_args()

    import torch
    sys.path.insert(0, str(args.director))
    from src.metrics.modules.caption import CAM_INDEX_TO_PATTERN, CaptionMetrics
    segmenter = CaptionMetrics(num_classes=27)
    names = {i: "+".join(v) if isinstance(v, (list, tuple)) else str(v) for i, v in CAM_INDEX_TO_PATTERN.items()}

    methods = dict(m.split("=", 1) for m in args.method)
    ids = args.list.read_text().split()
    if args.exclude:
        drop = set(args.exclude.read_text().split())
        print(f"(leaving out {len(drop & set(ids))} ids listed in {args.exclude.name})")
        ids = [i for i in ids if i not in drop]
    gt = {i: np.load(args.et / "cam_segments" / f"{i}.npy").astype(int) for i in ids}
    pred = {m: {} for m in methods}
    for m, folder in methods.items():
        for i in ids:
            f = Path(folder) / f"{i}.txt"
            if f.exists():
                traj = torch.tensor(read_poses(f), dtype=torch.float32)
                pred[m][i] = np.asarray(segmenter.segment_camera_trajectories(traj), int)[: len(gt[i])]
    report = {"samples": len(ids), "methods": {}}

    common = [i for i in ids if all(i in pred[m] for m in methods)]
    print(f"== 1. F1   ({len(ids)} samples in the list, {len(common)} planned by every method)")
    print(f"   {'method':10s} {'planned':>8s} {'F1 own set':>11s} {'F1 common':>10s} {'F1 fail=wrong':>14s}")
    for m in methods:
        own = [i for i in ids if i in pred[m]]
        allp = [pred[m][i] if i in pred[m] else (gt[i] + 1) % 27 for i in ids]   # a failure gets every frame wrong
        row = {"planned": len(own),
               "f1Own": weighted_f1([pred[m][i] for i in own], [gt[i] for i in own]) if own else None,
               "f1Common": weighted_f1([pred[m][i] for i in common], [gt[i] for i in common]) if common else None,
               "f1FailWrong": weighted_f1(allp, [gt[i] for i in ids])}
        report["methods"][m] = row
        print(f"   {m:10s} {row['planned']:8d} {row['f1Own']:11.3f} {row['f1Common']:10.3f} {row['f1FailWrong']:14.3f}")

    print("\n== 2. failure reasons (first line of error.txt)")
    for m, folder in methods.items():
        shot = Path(folder).parent.name
        reasons = collections.Counter()
        for i in ids:
            err = args.scenes / "video" / f"et_{i}" / "shots" / shot / "error.txt"
            if i not in pred[m] and err.exists():
                line = err.read_text().splitlines()[0]
                key = ("event trigger never reached" if "trigger was never reached" in line
                       else "LLM timeout" if "timed out" in line else line[:90])
                reasons[key] += 1
            elif i not in pred[m]:
                reasons["no shot and no error.txt (not run?)"] += 1
        report["methods"][m]["failures"] = dict(reasons)
        print(f"   {m}: " + ("; ".join(f"{n} x {k}" for k, n in reasons.most_common()) or "none"))

    acc = {m: {i: float((pred[m][i] == gt[i]).mean()) for i in common} for m in methods}
    names_m = list(methods)
    if len(names_m) >= 2:
        a, b = names_m[0], names_m[1]
        d = np.array([acc[b][i] - acc[a][i] for i in common])
        print(f"\n== 3. same samples, frame accuracy: {b} - {a}")
        print(f"   {b} better on {(d > 0.05).sum()}, {a} better on {(d < -0.05).sum()}, within 5% on {(abs(d) <= 0.05).sum()}"
              f"   (mean {d.mean():+.3f})")

    aims = {i: first_camera_aim(args.et, i) for i in common}
    print("\n== 4. E.T.'s first camera aim (deg off the character) vs frame accuracy")
    bins = [(0, 5), (5, 15), (15, 30), (30, 180)]
    print("   aim      n   " + "   ".join(f"{m:>8s}" for m in methods))
    for lo, hi in bins:
        sel = [i for i in common if lo <= aims[i] < hi]
        if sel:
            print(f"   {lo:>2d}-{hi:<3d} {len(sel):4d}   " + "   ".join(f"{np.mean([acc[m][i] for i in sel]):8.3f}" for m in methods))
    report["aimBins"] = {f"{lo}-{hi}": {m: float(np.mean([acc[m][i] for i in common if lo <= aims[i] < hi]))
                                        for m in methods} for lo, hi in bins if any(lo <= aims[i] < hi for i in common)}

    print("\n== 5. most frequent confusions (ground truth -> predicted, share of frames)")
    for m in methods:
        pairs = collections.Counter()
        total = 0
        for i in common:
            for g, q in zip(gt[i], pred[m][i]):
                total += 1
                if g != q:
                    pairs[(names.get(int(g), str(g)), names.get(int(q), str(q)))] += 1
        top = pairs.most_common(6)
        report["methods"][m]["confusions"] = [[g, q, n / total] for (g, q), n in top]
        print(f"   {m}: " + "; ".join(f"{g} -> {q} {100 * n / total:.1f}%" for (g, q), n in top))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
