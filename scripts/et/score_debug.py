#!/usr/bin/env python3
"""Score runs on the debug set, per group: did a fix help its group and leave the others alone?

For each run (a folder of E.T.-format trajectories from tfc_to_et.py; its parent folder name is the
shot, used to find error.txt) and each group of the debug set (make_debug_set.py):
  planned / n, frame accuracy (mean over planned samples), F1 on planned samples,
  F1 with failures counted as all frames wrong (as analyze_f1.py), failure reasons.
F1 and labels come from DIRECTOR's own segmentation, as the official metric.

    $E/venv/bin/python scripts/et/score_debug.py --et .../et-data --director $E/DIRECTOR --scenes $E/scenes \
        --set $E/scenes/lists/debug_v1.json --run v11=$E/preds/ours-pinned-caption-v11/debug_v1 [--run v12=...]
"""

import argparse
import collections
import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from analyze_f1 import read_poses, weighted_f1  # noqa: E402

GROUPS = ("all", "trigger", "grounding", "pullout", "boom", "free_worst", "clean")


def reason(scenes, sample_id, shot):
    err = scenes / "video" / f"et_{sample_id}" / "shots" / shot / "error.txt"
    if not err.exists():
        return "not run"
    line = err.read_text().splitlines()[0]
    return ("trigger never reached" if "trigger was never reached" in line
            else "grounding schema" if "environment_subject_bindings_v1" in line
            else "LLM timeout / no output" if "timed out" in line or "No output generated" in line or "could not repair" in line
            else line[:70])


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--et", type=Path, required=True)
    p.add_argument("--director", type=Path, required=True)
    p.add_argument("--scenes", type=Path, required=True)
    p.add_argument("--set", type=Path, required=True, help="debug set .json from make_debug_set.py")
    p.add_argument("--run", action="append", required=True,
                   help="name=<folder of <id>.txt>[@<scene root>:<shot>]; the part after @ says where error.txt is "
                        "(default: --scenes and the folder's parent name)")
    p.add_argument("--out", type=Path, default=None)
    args = p.parse_args()

    import torch
    sys.path.insert(0, str(args.director))
    from src.metrics.modules.caption import CaptionMetrics
    segmenter = CaptionMetrics(num_classes=27)

    members = json.loads(args.set.read_text())
    runs, where = {}, {}
    for spec in args.run:
        name, rest = spec.split("=", 1)
        folder, _, origin = rest.partition("@")
        runs[name] = folder
        root, _, shot = origin.partition(":") if origin else ("", "", "")
        where[name] = (Path(root) if root else args.scenes, shot or Path(folder).parent.name)
    gt = {i: np.load(args.et / "cam_segments" / f"{i}.npy").astype(int) for i in members}
    pred = {name: {} for name in runs}
    for name, folder in runs.items():
        for i in members:
            f = Path(folder) / f"{i}.txt"
            if f.exists():
                pred[name][i] = np.asarray(segmenter.segment_camera_trajectories(
                    torch.tensor(read_poses(f), dtype=torch.float32)), int)[: len(gt[i])]

    report = {}
    print(f"{'group':11s} {'run':14s} {'planned':>8s} {'frame acc':>9s} {'F1 planned':>10s} {'F1 fail=wrong':>13s}  failures")
    for group in GROUPS:
        ids = [i for i in members if group == "all" or group in members[i]["groups"]]
        if not ids:
            continue
        for name, folder in runs.items():
            own = [i for i in ids if i in pred[name]]
            acc = np.mean([(pred[name][i] == gt[i]).mean() for i in own]) if own else float("nan")
            f1 = weighted_f1([pred[name][i] for i in own], [gt[i] for i in own]) if own else float("nan")
            f1w = weighted_f1([pred[name].get(i, (gt[i] + 1) % 27) for i in ids], [gt[i] for i in ids])
            fails = collections.Counter(reason(where[name][0], i, where[name][1]) for i in ids if i not in pred[name])
            report.setdefault(group, {})[name] = {"n": len(ids), "planned": len(own), "frameAccuracy": float(acc),
                                                  "f1Planned": float(f1), "f1FailWrong": float(f1w), "failures": dict(fails)}
            print(f"{group:11s} {name:14s} {len(own):3d}/{len(ids):<4d} {acc:9.3f} {f1:10.3f} {f1w:13.3f}  "
                  + ", ".join(f"{n} {k}" for k, n in fails.most_common()))
        print()
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()
