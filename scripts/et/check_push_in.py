#!/usr/bin/env python3
"""Why does E.T.'s push-in come out as something else in our plan? Read-only check.

For every sample where E.T. labels frames push_in and our planned path does not, this measures,
on exactly those frames:

  world    our camera's own velocity along its lens axis (+ = push in, as E.T. labels it)
  relative the same, measured against the character (camera velocity minus hip velocity):
           what our dolly loss measures when the move names a subject (objective.ts relativeStep)
  subject  the character's own velocity along our lens axis (+ = walking toward the camera)
  lateral, vertical  our camera's sideways and up/down speed
  aim      E.T.'s first camera: degrees between its lens axis and the character
  draft    each dolly action of the director's draft, with the subjects it names

A soft verdict per sample:
  relative-frame  world speed is not a push-in, but the speed relative to the walking character is:
                  the loss was satisfied in the subject's frame, the world camera did not push in
  no-move         neither world nor relative speed is a push-in (the move did not happen there)
  sideways        the camera moved, but mostly sideways or vertically
  other           anything else

It also lists the samples that failed with "Could not bind subject ref" (a subject the caption never named).

    $E/venv/bin/python scripts/et/check_push_in.py --et .../et-data --director $E/DIRECTOR \
        --scenes $E/scenes-fit --list $E/scenes/lists/pure_n200_s0.txt \
        --pred $E/preds/ours-pinned-caption_cam-v13-luna/pure --caption caption_cam \
        --model openai/gpt-6-luna --version v13 [--report <find_suspects out>/report.json] --out <dir>

With --report, a copy of find_suspects.py's report.json gets a "pushIn" record per checked sample
(report_pushin.json in --out), which make_viz_bundle.py --report shows under each caption.
"""

import argparse
import json
import re
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import et_lib as el  # noqa: E402
from analyze_f1 import read_poses  # noqa: E402

PUSH = "push_in"
SPEED_EPS = 0.05   # m/s: below this a speed counts as "no motion" in the soft verdict


def local_velocities(c2w, fps=el.FPS):
    """Per-frame velocity in each frame's own camera axes (x right, y down, z lens), m/s."""
    v_world = np.gradient(c2w[:, :3, 3], axis=0) * fps
    return np.einsum("nji,nj->ni", c2w[:, :3, :3], v_world), v_world


def in_camera_axes(c2w, v_world):
    """World vectors expressed in each frame's camera axes (R^T v)."""
    return np.einsum("nji,nj->ni", c2w[:, :3, :3], v_world)


def aim_degrees(c2w0, hip0):
    to_hip = hip0 - c2w0[:3, 3]
    lens = c2w0[:3, 2]
    cos = float(np.dot(lens, to_hip) / (np.linalg.norm(lens) * np.linalg.norm(to_hip) + 1e-9))
    return float(np.degrees(np.arccos(np.clip(cos, -1.0, 1.0))))


def draft_moves(doc):
    """Every action with a movement in a cached director draft: act, the subjects it names, trigger type."""
    found = []

    def walk(node):
        if isinstance(node, dict):
            mv = node.get("movement")
            if isinstance(mv, dict) and "act" in mv:
                targets = mv.get("targets") or []
                refs = [t.get("ref") or t.get("id") or t.get("description") or json.dumps(t)[:40]
                        if isinstance(t, dict) else str(t) for t in targets]
                trig = node.get("trigger") or {}
                ttype = trig.get("type") or (f"{trig.get('operator')}-compound" if "triggers" in trig else "?")
                found.append({"id": node.get("id"), "act": mv["act"], "targets": refs, "trigger": ttype,
                              "distance": (mv.get("parameters") or {}).get("distance")})
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(doc.get("result", doc))
    return found


def verdict(world, relative, lateral, vertical):
    if world > SPEED_EPS:
        return "other"   # a world push-in that E.T. still labels otherwise (e.g. a stronger second axis)
    if relative > SPEED_EPS:
        return "relative-frame"
    if max(lateral, vertical) > SPEED_EPS:
        return "sideways"
    return "no-move"


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--et", type=Path, required=True)
    p.add_argument("--director", type=Path, required=True)
    p.add_argument("--scenes", type=Path, required=True, help="scene root the shot was planned on")
    p.add_argument("--list", type=Path, required=True)
    p.add_argument("--pred", type=Path, required=True, help="E.T.-format predictions (tfc_to_et.py); parent = shot")
    p.add_argument("--caption", default="caption_cam")
    p.add_argument("--model", default="openai/gpt-6-luna")
    p.add_argument("--version", default="v13")
    p.add_argument("--min-frames", type=int, default=10, help="wrong push-in frames for a sample to count")
    p.add_argument("--report", type=Path, default=None, help="find_suspects.py report.json to annotate")
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()

    import torch
    sys.path.insert(0, str(args.director))
    from src.metrics.modules.caption import CAM_INDEX_TO_PATTERN, CaptionMetrics
    seg = CaptionMetrics(num_classes=27)
    names = {i: "+".join(v) if isinstance(v, (list, tuple)) else str(v) for i, v in CAM_INDEX_TO_PATTERN.items()}
    is_push = np.array([PUSH in names[i] for i in range(len(names))])

    shot = args.pred.parent.name
    model_tag = re.sub(r"[^A-Za-z0-9._-]+", "_", args.model)
    ids = args.list.read_text().split()
    rows, scene_ref = {}, []
    for i in ids:
        err = args.scenes / "video" / f"et_{i}" / "shots" / shot / "error.txt"
        pred_file = args.pred / f"{i}.txt"
        if not pred_file.exists():
            if err.exists() and "Could not bind subject ref" in err.read_text():
                scene_ref.append((i, err.read_text().splitlines()[0][:160]))
            continue
        gt = np.load(args.et / "cam_segments" / f"{i}.npy").astype(int)
        pred = read_poses(pred_file)
        lab = np.asarray(seg.segment_camera_trajectories(torch.tensor(pred, dtype=torch.float32)), int)[: len(gt)]
        wrong = np.where(is_push[gt] & ~is_push[lab])[0]
        if len(wrong) < args.min_frames:
            continue
        gt_poses = read_poses(args.et / "traj" / f"{i}.txt")
        hip = np.load(args.et / "char" / f"{i}.npy").astype(float)
        n = min(len(pred), len(hip), len(gt_poses))
        wrong = wrong[wrong < n]
        # E.T.'s own push-in frames fix the sign of "push in" along the lens axis (+z or -z).
        gt_local, _ = local_velocities(gt_poses[:n])
        gt_push_frames = np.where(is_push[gt[:n]])[0]
        sign = 1.0 if gt_local[gt_push_frames, 2].mean() >= 0 else -1.0
        cam_local, cam_world = local_velocities(pred[:n])
        hip_world = np.gradient(hip[:n], axis=0) * el.FPS
        rel_local = in_camera_axes(pred[:n], cam_world - hip_world)
        subj_local = in_camera_axes(pred[:n], -hip_world)   # + = character approaching along the lens axis
        w = wrong
        confused = {}
        for k in lab[w]:
            confused[names[k]] = confused.get(names[k], 0) + 1
        draft_file = args.scenes / "video" / f"et_{i}" / f"director-cache-{args.caption}-{model_tag}-{args.version}.json"
        moves = draft_moves(json.loads(draft_file.read_text())) if draft_file.exists() else None
        world = float(sign * cam_local[w, 2].mean())
        relative = float(sign * rel_local[w, 2].mean())
        lateral = float(np.abs(cam_local[w, 0]).mean())
        vertical = float(np.abs(cam_local[w, 1]).mean())
        rows[i] = {
            "wrongFrames": int(len(w)), "pushFrames": int(is_push[gt].sum()), "frames": int(len(gt)),
            "predictedAs": dict(sorted(confused.items(), key=lambda kv: -kv[1])),
            "world": world, "relative": relative,
            "subjectApproach": float(sign * subj_local[w, 2].mean()),
            "subjectSpeed": float(np.linalg.norm(hip_world[w][:, [0, 2]], axis=1).mean()),
            "lateral": lateral, "vertical": vertical,
            "aim": aim_degrees(gt_poses[0], hip[0]),
            "verdict": verdict(world, relative, lateral, vertical),
            "dollyMoves": None if moves is None else [m for m in moves if "olly" in m["act"]],
            "allMoves": moves,
        }

    args.out.mkdir(parents=True, exist_ok=True)
    order = sorted(rows, key=lambda i: -rows[i]["wrongFrames"])
    print(f"{len(order)} samples with >= {args.min_frames} push-in frames labelled otherwise "
          f"({sum(rows[i]['wrongFrames'] for i in order)} frames)\n")
    print(f"{'id':14s} {'wrong':>5s} {'aim':>5s} {'world':>6s} {'rel':>6s} {'subj':>6s} {'lat':>5s} {'vert':>5s} "
          f"verdict         predicted as / dolly in draft (subjects)")
    for i in order:
        r = rows[i]
        top = ", ".join(f"{k} {v}" for k, v in list(r["predictedAs"].items())[:2])
        dolly = ("no draft" if r["dollyMoves"] is None else
                 "; ".join(f"{m['act']}[{','.join(m['targets']) or 'no subject'}]" for m in r["dollyMoves"])
                 or "no dolly in draft")
        print(f"{i:14s} {r['wrongFrames']:5d} {r['aim']:5.0f} {r['world']:6.2f} {r['relative']:6.2f} "
              f"{r['subjectApproach']:6.2f} {r['lateral']:5.2f} {r['vertical']:5.2f} {r['verdict']:15s} {top} | {dolly}")

    print("\nverdicts (samples, wrong frames):")
    for v in ("relative-frame", "no-move", "sideways", "other"):
        ks = [i for i in order if rows[i]["verdict"] == v]
        print(f"   {v:15s} {len(ks):3d}  {sum(rows[i]['wrongFrames'] for i in ks):5d}")
    with_subject = [i for i in order if rows[i]["dollyMoves"] and any(m["targets"] for m in rows[i]["dollyMoves"])]
    no_dolly = [i for i in order if rows[i]["dollyMoves"] == []]
    print(f"\ndrafts: dolly names a subject in {len(with_subject)}/{len(order)}; no dolly at all in {len(no_dolly)}")
    aims = np.array([rows[i]["aim"] for i in order]) if order else np.array([])
    print(f"aim of these samples: {np.mean(aims >= 30) * 100 if len(aims) else 0:.0f}% are 30 deg or more off the character")

    print(f"\n{len(scene_ref)} failed with a subject the caption never named:")
    for i, line in scene_ref:
        print(f"   {i}  {line}")

    (args.out / "push_in_wrong.txt").write_text("\n".join(order) + ("\n" if order else ""))
    (args.out / "scene_ref_failed.txt").write_text("\n".join(i for i, _ in scene_ref) + ("\n" if scene_ref else ""))
    (args.out / "push_in.json").write_text(json.dumps({"rows": rows, "sceneRefFailed": dict(scene_ref)}, indent=1))
    if args.report:
        report = json.loads(args.report.read_text())
        for i, r in rows.items():
            if i in report:
                report[i]["pushIn"] = {k: r[k] for k in ("wrongFrames", "predictedAs", "world", "relative",
                                                         "subjectApproach", "aim", "verdict", "dollyMoves")}
                report[i].setdefault("why", []).append(f"push-in wrong ({r['verdict']})")
        for i, _ in scene_ref:
            if i in report:
                report[i].setdefault("why", []).append("unnamed subject ref")
        (args.out / "report_pushin.json").write_text(json.dumps(report, indent=1))
    print(f"\n-> {args.out}/push_in_wrong.txt, scene_ref_failed.txt, push_in.json"
          + (", report_pushin.json" if args.report else ""))


if __name__ == "__main__":
    main()
