#!/usr/bin/env python3
"""Pick the E.T. samples worth looking at: wrong trajectories and suspicious samples.

For every sample of a list it records
  - E.T.'s opening frame: which head-anchored subject box fits (et_lib.choose_subject_box),
    whether the hip / the head (estimated 0.70 m above the hip) are in frame, camera-hip distance
  - the character track: how far the hip rises and falls (a walking hip bobs ~5 cm; a much larger
    range means sitting / standing / jumping, or a broken reconstruction where depth turned into
    height), how far it travels on the floor, and how far the camera rises and falls
  - E.T.'s motion labels as time ranges, e.g. "0.0-2.4s push_in, 2.4-6.0s static"
  - per method: frame accuracy, false pull-out share, its own labels as time ranges,
    or the first line of error.txt when it failed
and writes id lists for the visualizer (scripts/et/make_viz_bundle.py --ids-file ... --report ...):

  <out>/unframed.txt              the opening camera shows neither the head centre nor the hip (likely E.T. errors)
  <out>/floating.txt              the hip rises and falls more than --float-threshold (box leaves the floor)
  <out>/<method>.false-pullout.txt  most false pull-out frames first (share >= --pull-threshold)
  <out>/<method>.worst.txt        lowest frame accuracy first (--top of them)
  <out>/<method>.failed.txt       no trajectory (error.txt)
  <out>/<method>.wrong.txt        frame accuracy below --wrong-threshold, lowest first
  <out>/review.txt                every sample that is wrong or failed for any method (for a full review bundle)
  <out>/picks.txt                 up to --per-category of each list above, for one visualizer bundle
  <out>/report.json               everything per sample

    $PY_ET scripts/et/find_suspects.py --et .../et-data --director .../DIRECTOR --scenes <scene root> \
        --list <list> --method pinned=<pred dir> --method free=<pred dir> --out <dir>
"""

import argparse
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


def runs(labels, names, fps=el.FPS):
    """[3,3,3,9,9] -> '0.0-0.1s push_in, 0.1-0.2s static' (one entry per run of equal labels)."""
    out, start = [], 0
    for i in range(1, len(labels) + 1):
        if i == len(labels) or labels[i] != labels[start]:
            out.append(f"{start / fps:.1f}-{i / fps:.1f}s {names.get(int(labels[start]), str(labels[start]))}")
            start = i
    return ", ".join(out)


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--et", type=Path, required=True)
    p.add_argument("--director", type=Path, required=True)
    p.add_argument("--scenes", type=Path, required=True, help="scene root (for error.txt)")
    p.add_argument("--list", type=Path, required=True)
    p.add_argument("--method", action="append", default=[], help="name=<pred dir>; the shot name is the dir's parent name")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--top", type=int, default=20)
    p.add_argument("--pull-threshold", type=float, default=0.2)
    p.add_argument("--per-category", type=int, default=5)
    p.add_argument("--wrong-threshold", type=float, default=0.5, help="frame accuracy below this = a wrong path")
    p.add_argument("--float-threshold", type=float, default=0.25, help="hip vertical range (m) that flags a sample")
    args = p.parse_args()

    import torch
    sys.path.insert(0, str(args.director))
    from src.metrics.modules.caption import CAM_INDEX_TO_PATTERN, CaptionMetrics
    seg = CaptionMetrics(num_classes=27)
    names = {i: "+".join(v) if isinstance(v, (list, tuple)) else str(v) for i, v in CAM_INDEX_TO_PATTERN.items()}
    pull = [i for i, n in names.items() if "pull_out" in n]

    methods = dict(m.split("=", 1) for m in args.method)
    ids = args.list.read_text().split()
    report = {}
    for i in ids:
        poses = read_poses(args.et / "traj" / f"{i}.txt")
        hip = np.load(args.et / "char" / f"{i}.npy").astype(float)
        intr = np.load(args.et / "intrinsics" / f"{i}.npy").astype(float)
        gt = np.load(args.et / "cam_segments" / f"{i}.npy").astype(int)
        chosen = el.choose_subject_box(poses[0], hip[0], intr)
        head_in, hip_in = el.head_and_hip_in_frame(poses[0], hip[0], intr)
        row = {"firstFrame": {"box": chosen[0] if chosen else None,
                              "hipInFrame": hip_in,
                              "headInFrame": head_in,
                              "distance": float(np.linalg.norm(hip[0] - poses[0][:3, 3]))},
               "track": {"hipVerticalRange": float(np.ptp(hip[:, 1])),
                         "hipTravel": float(np.linalg.norm(hip[-1, [0, 2]] - hip[0, [0, 2]])),
                         "hipPath": float(np.linalg.norm(np.diff(hip[:, [0, 2]], axis=0), axis=1).sum()),
                         "cameraVerticalRange": float(np.ptp(poses[:, 1, 3]))},
               "caption": (args.et / "caption" / f"{i}.txt").read_text(encoding="utf-8").strip(),
               "gtLabels": runs(gt, names), "methods": {}}
        for m, folder in methods.items():
            f = Path(folder) / f"{i}.txt"
            if f.exists():
                pr = np.asarray(seg.segment_camera_trajectories(torch.tensor(read_poses(f), dtype=torch.float32)), int)[: len(gt)]
                row["methods"][m] = {"accuracy": float((pr == gt).mean()),
                                     "falsePullOut": float((np.isin(pr, pull) & ~np.isin(gt, pull)).mean()),
                                     "labels": runs(pr, names)}
            else:
                err = args.scenes / "video" / f"et_{i}" / "shots" / Path(folder).parent.name / "error.txt"
                row["methods"][m] = {"error": err.read_text().splitlines()[0][:300] if err.exists() else "not run"}
        report[i] = row

    args.out.mkdir(parents=True, exist_ok=True)
    lists = {"unframed": [i for i in ids if report[i]["firstFrame"]["box"] is None],
             "floating": sorted((i for i in ids if report[i]["track"]["hipVerticalRange"] >= args.float_threshold),
                                key=lambda i: -report[i]["track"]["hipVerticalRange"])}
    for m in methods:
        ok = [i for i in ids if "accuracy" in report[i]["methods"][m]]
        lists[f"{m}.false-pullout"] = sorted((i for i in ok if report[i]["methods"][m]["falsePullOut"] >= args.pull_threshold),
                                             key=lambda i: -report[i]["methods"][m]["falsePullOut"])
        lists[f"{m}.worst"] = sorted(ok, key=lambda i: report[i]["methods"][m]["accuracy"])[: args.top]
        lists[f"{m}.failed"] = [i for i in ids if "error" in report[i]["methods"][m]]
        lists[f"{m}.wrong"] = sorted((i for i in ok if report[i]["methods"][m]["accuracy"] < args.wrong_threshold),
                                     key=lambda i: report[i]["methods"][m]["accuracy"])
    picks = []
    for name, chosen_ids in lists.items():
        (args.out / f"{name}.txt").write_text("\n".join(chosen_ids) + ("\n" if chosen_ids else ""))
        picks += [i for i in chosen_ids[: args.per_category] if i not in picks]
        print(f"{name:28s} {len(chosen_ids):4d}   e.g. {' '.join(chosen_ids[:3])}")
    # Is a failure more likely on a flagged sample? Compare with how common the flag is overall.
    print("\nflags among failures vs overall (a flag explains failures only if it is much more common among them)")
    for flag in ("unframed", "floating"):
        base = set(lists[flag])
        line = f"   {flag:9s} overall {len(base):3d}/{len(ids)} ({100 * len(base) / len(ids):3.0f}%)"
        for m in methods:
            trig = [i for i in lists[f"{m}.failed"] if "trigger was never reached" in report[i]["methods"][m]["error"]]
            if trig:
                k = len(set(trig) & base)
                line += f"   {m} trigger failures {k}/{len(trig)} ({100 * k / len(trig):3.0f}%)"
        print(line)
    for i in ids:
        report[i]["why"] = [name for name, chosen_ids in lists.items() if i in chosen_ids]
    (args.out / "picks.txt").write_text("\n".join(picks) + "\n")
    review = [i for i in ids if any(i in lists[f"{m}.{k}"] for m in methods for k in ("wrong", "failed"))]
    (args.out / "review.txt").write_text("\n".join(review) + "\n")
    print(f"{len(review)} wrong or failed (any method) -> {args.out}/review.txt")
    (args.out / "report.json").write_text(json.dumps(report, indent=1))
    print(f"{len(picks)} picks -> {args.out}/picks.txt   details: {args.out}/report.json")


if __name__ == "__main__":
    main()
