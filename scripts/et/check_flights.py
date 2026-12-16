#!/usr/bin/env python3
"""Classify every fast camera path ("flight") by its likely cause. Read-only.

A sample is fast when our camera's peak speed exceeds --speed (default 2 m/s). For each one this reads what we
learned to check by hand and gives one verdict, in this order (the first that applies wins):

  below-floor       our pinned start is under the scene floor (y < 0): the camera escapes upward
                    (scene building: the floor is estimated from the character's hip height)
  start-in-box      our pinned start lies inside the character's box (often an unframed start with the full box)
  matches-E.T.      E.T.'s own camera is about as fast or travels about as far: not a flight
  squeezed-window   the biggest step falls in a movement window shorter than --window s (an event that fires
                    almost at once leaves the moves before it no time)
  collision-escape  the shot ends with a safety violation: the camera was escaping a collision
  jump-after-pin    the biggest step is within the first 3 steps and at most 3 steps are fast
  one-frame         at most 2 steps are fast (a blip, not a flight)
  unexplained       none of the above: open these with explain-objective.ts and the seed dump

    $PY scripts/et/check_flights.py --et .../et-data --scenes $E/scenes-fit --shot ours-pinned-caption-v16d \
        --pred $E/preds/ours-pinned-caption-v16d/debug_v1 --out $E/suspects/flights-v16d [--list ...]

Writes report.json (all signals per sample) and <verdict>.txt id lists in --out.
"""

import argparse
import glob
import json
import math
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from analyze_f1 import read_poses  # noqa: E402

FPS = 25
VERDICTS = ["below-floor", "start-in-box", "matches-E.T.", "squeezed-window", "collision-escape",
            "jump-after-pin", "one-frame", "unexplained"]


def motion(poses):
    """Per-step distances (m) of an E.T.-format pose array."""
    p = poses[:, :3, 3]
    return np.linalg.norm(np.diff(p, axis=0), axis=1)


def subject_box(scene_dir):
    """Axis-aligned box (min, max) of the subject entity at t = 0 in scene coordinates, or None."""
    files = sorted(glob.glob(str(scene_dir / "environment" / "*.json")))
    if not files:
        return None
    env = json.loads(Path(files[0]).read_text())
    subject = next((e for e in env.get("entities", []) if (e.get("layout") or {}).get("role") == "subject"), None)
    if not subject:
        return None
    t = subject.get("transform", {})
    pos = t.get("position", {})
    pos = pos["keyframes"][0]["value"] if isinstance(pos, dict) and pos.get("keyframes") else pos
    scale = t.get("scale", [1, 1, 1])
    scale = scale["keyframes"][0]["value"] if isinstance(scale, dict) and scale.get("keyframes") else scale
    bounds = subject.get("bounds") or {"min": [-0.5, -0.5, -0.5], "max": [0.5, 0.5, 0.5]}
    lo = np.array(pos, float) + np.array(bounds["min"], float) * np.array(scale, float)
    hi = np.array(pos, float) + np.array(bounds["max"], float) * np.array(scale, float)
    return lo, hi


def movement_windows(shot_dir):
    """(start, end) of every movement constraint in the shot's timeline (static holds excluded)."""
    f = shot_dir / "timeline.json"
    if not f.exists():
        return []
    out = []
    for section in json.loads(f.read_text()).get("sections", []):
        for c in section.get("constraints", []):
            kind = (c.get("lossFunction") or {}).get("type", "")
            if kind.endswith("Movement") and kind.lower() != "staticmovement" and "startTime" in c and "endTime" in c:
                out.append((float(c["startTime"]), float(c["endTime"])))
    return out


def classify(row, speed_threshold, window_threshold):
    if row["startY"] is not None and row["startY"] < 0:
        return "below-floor"
    if row["startInBox"]:
        return "start-in-box"
    if row["etPeak"] >= 0.8 * row["peak"] or row["etPath"] >= 0.7 * row["path"]:
        return "matches-E.T."
    if row["windowAtBiggestStep"] is not None and row["windowAtBiggestStep"] < window_threshold:
        return "squeezed-window"
    if row["safety"] is not None and row["safety"] > 1e-3:
        return "collision-escape"
    if row["biggestStepIndex"] <= 2 and row["fastSteps"] <= 3:
        return "jump-after-pin"
    if row["fastSteps"] <= 2:
        return "one-frame"
    return "unexplained"


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--et", type=Path, required=True)
    p.add_argument("--scenes", type=Path, required=True, help="scene root the shot was planned on")
    p.add_argument("--shot", required=True)
    p.add_argument("--pred", type=Path, required=True, help="E.T.-format predictions of that shot (tfc_to_et.py)")
    p.add_argument("--list", type=Path, default=None, help="ids to check (default: every prediction in --pred)")
    p.add_argument("--speed", type=float, default=2.0, help="peak speed (m/s) above which a path counts as fast")
    p.add_argument("--window", type=float, default=0.3, help="movement window (s) below which it counts as squeezed")
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()

    ids = args.list.read_text().split() if args.list else sorted(f.stem for f in args.pred.glob("[0-9]*.txt"))
    rows = {}
    for i in ids:
        pred = args.pred / f"{i}.txt"
        if not pred.exists():
            continue
        ours = read_poses(pred)
        d = motion(ours)
        if len(d) == 0 or d.max() * FPS <= args.speed:
            continue
        et = read_poses(args.et / "traj" / f"{i}.txt")
        e = motion(et)
        scene_dir = args.scenes / "video" / f"et_{i}"
        shot_dir = scene_dir / "shots" / args.shot
        start_y, start_in_box = None, False
        traj = shot_dir / "trajectory.json"
        if traj.exists():
            first = json.loads(traj.read_text())["samples"][0]["position"]
            start_y = float(first[1])
            box = subject_box(scene_dir)
            if box is not None:
                start_in_box = bool(np.all(np.array(first) >= box[0]) and np.all(np.array(first) <= box[1]))
        safety, final = None, None
        diag = shot_dir / "diagnostics.json"
        if diag.exists():
            dd = json.loads(diag.read_text()).get("diagnostics", {})
            safety, final = dd.get("maximumSafetyViolationMeters"), dd.get("finalLoss")
        k = int(d.argmax())
        t_big = (k + 0.5) / FPS
        windows = [w for w in movement_windows(shot_dir) if w[0] - 1e-6 <= t_big <= w[1] + 1e-6]
        row = {
            "peak": float(d.max() * FPS), "path": float(d.sum()), "fastSteps": int((d * FPS > args.speed).sum()),
            "biggestStepIndex": k, "biggestStepMeters": float(d.max()),
            "etPeak": float(e.max() * FPS) if len(e) else 0.0, "etPath": float(e.sum()),
            "startY": start_y, "startInBox": start_in_box, "safety": safety, "finalLoss": final,
            "windowAtBiggestStep": min((w[1] - w[0] for w in windows), default=None),
        }
        row["verdict"] = classify(row, args.speed, args.window)
        caption = scene_dir / "caption.txt"
        row["caption"] = caption.read_text().strip()[:140] if caption.exists() else ""
        rows[i] = row

    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.json").write_text(json.dumps(rows, indent=1))
    print(f"{len(rows)} fast paths (peak > {args.speed} m/s) of {len(ids)} samples in {args.shot}\n")
    print(f"{'id':30s} {'verdict':17s} {'peak':>6s} {'path':>6s} {'E.T.pk':>6s} {'E.T.pth':>7s} {'fast':>4s} "
          f"{'big@':>4s} {'safety':>6s} {'win':>5s} {'startY':>6s}")
    for i, r in sorted(rows.items(), key=lambda kv: (VERDICTS.index(kv[1]["verdict"]), -kv[1]["peak"])):
        win = "-" if r["windowAtBiggestStep"] is None else f"{r['windowAtBiggestStep']:.2f}"
        sy = "-" if r["startY"] is None else f"{r['startY']:.2f}"
        sf = "-" if r["safety"] is None else f"{r['safety']:.3f}"
        print(f"{i:30s} {r['verdict']:17s} {r['peak']:6.1f} {r['path']:6.1f} {r['etPeak']:6.1f} {r['etPath']:7.2f} "
              f"{r['fastSteps']:4d} {r['biggestStepIndex']:4d} {sf:>6s} {win:>5s} {sy:>6s}")
    print("\nby verdict:")
    for v in VERDICTS:
        ks = [i for i, r in rows.items() if r["verdict"] == v]
        if ks:
            (args.out / f"{v}.txt").write_text("\n".join(ks) + "\n")
        print(f"   {v:17s} {len(ks):3d}")
    print(f"\n-> {args.out}/report.json, <verdict>.txt")


if __name__ == "__main__":
    main()
