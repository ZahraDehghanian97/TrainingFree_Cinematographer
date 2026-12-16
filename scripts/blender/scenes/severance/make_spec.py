#!/usr/bin/env python3
"""Measure the Severance lobby shot and write the scene spec for scripts/blender/build_scene.py.

    python3 pose_masks.py --video severance.mp4 --output-dir work      # once, in a Python with mediapipe
    python3 make_spec.py  --video severance.mp4 --work work --output spec.json [--report]

No depth or reconstruction model. Each stage caches its result in --work (delete a file there to redo that stage):
  1. repeated frames      the clip is 24 fps material in a 30 fps file; repeats are dropped      (tracking.py)
  2. room lines -> rotation   per-frame Manhattan fit + feature chain, drift-corrected       (lines.py, camera.py)
  3. background tracks -> camera centres (matchmoving with the rotations known)        (tracking.py, matchmove.py)
  4. scale                floor = the lowest triangulated point seen in 6+ frames (nothing may lie below the floor);
                          the camera starts right behind his head, so its height there = his head height (1.72 m)
  5. room                 boxes measured from wall/ceiling edges and point clusters                    (room.py)
  6. him                  offset from the camera by head width / shoulder width                     (subject.py)

Span: source frames 117-195 (3.9-6.5 s): out of the elevator, through the doorway, the start of the swing around him.
After f186 the camera whips around him with heavy motion blur; no background track survives it, so later frames can't
be placed in the same room frame (rotation is still measurable there, position is not).
"""
from __future__ import annotations

import argparse
import json
import math
import pickle
import sys
from pathlib import Path

import cv2
import numpy as np
from scipy.spatial.transform import Rotation

sys.path.insert(0, str(Path(__file__).resolve().parent))
import camera  # noqa: E402
import lines  # noqa: E402
import matchmove  # noqa: E402
import room  # noqa: E402
import subject  # noqa: E402
import tracking  # noqa: E402

FPS = 30.0
TOP, BOTTOM = 92, 628                          # 2.39:1 letterbox inside the 1280x720 file
WIDTH, HEIGHT = 1280, BOTTOM - TOP
CX, CY = WIDTH / 2, HEIGHT / 2
FX = 1065.0                                    # lens, see --report: vanishing points + line agreement
PROCESS = (110, 418)                           # frames measured: the whole lobby part of the take (rotation, lens)
LENS_RANGE = PROCESS
SCENE = (117, 195)                             # frames written to the spec
ORIGIN_FRAME = 150
VISTA4D_END = 184                              # the push through the doorway ends here; window = 49 unique frames
ANCHOR = 230        # rotation anchor: lobby corner, corridor and ceiling edges in view (all three directions)
PAIR = (156, 176)   # matchmove starting pair (as validated with the room overlays); None = pick by parallax
ASSUME = {"subjectHeightM": 1.83, "headHeightM": 1.72, "headWidthM": subject.HEAD_M,
          "shoulderWidthM": subject.SHOULDER_M, "elevatorDoorM": [1.1, 2.2]}


def cached(work: Path, name: str, fn):
    path = work / f"{name}.pkl"
    if path.exists():
        return pickle.loads(path.read_bytes())
    value = fn()
    path.write_bytes(pickle.dumps(value))
    return value


def read_frames(video: Path, first: int, last: int) -> dict:
    capture, frames, index = cv2.VideoCapture(str(video)), {}, 0
    while index <= last:
        ok, frame = capture.read()
        if not ok:
            break
        if index >= first:
            frames[index] = frame[TOP:BOTTOM]
        index += 1
    return frames


def report_lens(video: Path, work: Path) -> None:
    """The lens, measured over the lobby part of the take (here the camera faces the back wall squarely, so few
    frames have two finite vanishing points): lens-free vanishing-point pairs, then line agreement vs focal length."""
    frames = read_frames(video, LENS_RANGE[0] - 1, LENS_RANGE[1])
    repeats = set(tracking.repeated_frames([frames[f] for f in sorted(frames)]))
    order = [f for i, f in enumerate(sorted(frames)) if i not in repeats and f >= LENS_RANGE[0]]
    segs = cached(work, "segments", lambda: None)            # person-masked segments from the main run
    lens = [v for f in order for v in lines.focal_from_vanishing_points(segs[f], CX, CY)]
    lens = np.array([v for v in lens if 600 < v < 1600])
    print(f"lens from vanishing-point pairs (no lens assumed), f{LENS_RANGE[0]}-{LENS_RANGE[1]}: median "
          f"{np.median(lens):.0f} px, IQR {np.percentile(lens, 25):.0f}-{np.percentile(lens, 75):.0f} ({len(lens)} pairs)")
    grid = lines.rotation_grid()
    fits = cached(work, "line_fits", lambda: None)
    strong = [f for f in order if fits[f] and fits[f]["frac"] > 0.45 and sorted(fits[f]["per_axis"])[-2] > 150]
    for fx in (950, 1005, 1040, 1065, 1090, 1150):
        score = []
        for f in strong:
            n, w = lines.normals(segs[f], fx, CX, CY)
            a, t = lines.line_agreement(segs[f], lines.rotation(lines.refine(n, w, fits[f]["params"])), fx, CX, CY)
            score.append(a / max(t, 1))
        print(f"  line agreement at fx {fx}: {np.mean(score):.4f}  ({len(strong)} frames with two strong directions)")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--video", type=Path, required=True)
    ap.add_argument("--work", type=Path, required=True, help="pose.json + masks.npz from pose_masks.py; caches")
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--report", action="store_true", help="print the lens and room measurements")
    args = ap.parse_args(argv)
    work = args.work
    work.mkdir(parents=True, exist_ok=True)

    frames = read_frames(args.video, PROCESS[0] - 1, PROCESS[1])
    repeats = set(tracking.repeated_frames([frames[f] for f in sorted(frames)]))
    first = min(frames)
    unique = [f for i, f in enumerate(sorted(frames)) if i not in repeats and f >= PROCESS[0]]
    repeated = sorted(f for i, f in enumerate(sorted(frames)) if i in repeats)
    pose = {int(k): v for k, v in json.loads((work / "pose.json").read_text()).items()}
    small = np.load(work / "masks.npz")
    mask_small = {f: small[str(f)] for f in unique}

    def full_mask(f, dilate):
        m = cv2.resize(mask_small[f].astype(np.uint8), (WIDTH, HEIGHT), interpolation=cv2.INTER_NEAREST)
        return cv2.dilate(m, np.ones((dilate, dilate), np.uint8)) > 0

    # ---- 2. rotation
    segs = cached(work, "segments", lambda: {f: lines.segments(frames[f], full_mask(f, 15)) for f in unique})
    grid = lines.rotation_grid()
    fits = cached(work, "line_fits", lambda: {f: lines.fit_frame(segs[f], FX, CX, CY, grid) for f in unique})
    rel = cached(work, "relative", lambda: tracking.relative_rotations(
        frames, {f: full_mask(f, 25) for f in unique}, unique, FX, CX, CY))
    candidates = [f for f in unique if fits[f] and sorted(fits[f]["per_axis"])[-2] > 300]
    anchor = ANCHOR if ANCHOR in candidates else max(candidates, key=lambda f: fits[f]["frac"])
    W, anchors = camera.combine(unique, rel, fits, anchor)
    # axis convention: the line fit fixes the axes only up to 90-degree turns about +Y; turn the world so the camera
    # at ORIGIN_FRAME looks along +X (room.py is written in that frame: elevator behind, clock wall ahead)
    forward = W[ORIGIN_FRAME] @ np.array([0.0, 0.0, -1.0])
    turns = [Rotation.from_euler("Y", 90 * k, degrees=True).as_matrix() for k in range(4)]
    fix = max(turns, key=lambda T: (T @ forward)[0])
    W = {f: fix @ R for f, R in W.items()}

    # ---- 3. matchmove
    tracks = cached(work, "tracks", lambda: tracking.klt_tracks(
        frames, {f: full_mask(f, 21) for f in unique}, unique, W, FX, CX, CY))
    span = [f for f in unique if SCENE[0] <= f <= SCENE[1] + 1]
    tr = [[(f, uv) for f, uv in t if f in span] for t in tracks]
    tr = [t if len(t) >= 3 else [] for t in tr]
    obs = {}
    for p, t in enumerate(tr):
        for f, uv in t:
            obs.setdefault(f, {})[p] = uv
    pairs = []
    anchor_set = set(anchors)
    for i, a in enumerate(span):
        for b in span[i + 6:]:
            if a not in anchor_set or b not in anchor_set or b > VISTA4D_END:
                continue
            P = sorted(set(obs.get(a, {})) & set(obs.get(b, {})))
            if len(P) < 40:
                continue
            ba = tracking.bearings(np.array([obs[a][p] for p in P]), W[a], FX, CX, CY)
            bb = tracking.bearings(np.array([obs[b][p] for p in P]), W[b], FX, CX, CY)
            pairs.append((float(np.median(np.degrees(np.arccos(np.clip(np.sum(ba * bb, 1), -1, 1))))), a, b))
    _, pa, pb = max(pairs) if PAIR is None else (0, *PAIR)

    def solve():
        cams, pts = matchmove.register(span, W, tr, (pa, pb), FX, CX, CY)
        sigma = {f: (0.1 if f in anchor_set else 3.0) for f in span}
        return matchmove.bundle_adjust(cams, pts, W, tr, FX, CX, CY, (pa, pb), sigma)
    cams_u, rots, pts_u, err, good = cached(work, "matchmove", solve)

    # ---- 4. scale
    floor_u = float(min(pts_u[p][1] for p in pts_u if good[p] >= 6))
    start_u = float(np.median([cams_u[f][1] for f in sorted(cams_u)[:15]]))
    scale = ASSUME["headHeightM"] / (start_u - floor_u)
    origin = (cams_u[ORIGIN_FRAME] - np.array([0, floor_u, 0])) * scale
    origin[1] = 0.0
    cams = {f: (c - np.array([0, floor_u, 0])) * scale - origin for f, c in cams_u.items()}
    pts = {p: (X - np.array([0, floor_u, 0])) * scale - origin for p, X in pts_u.items() if good[p] >= 4}
    scene_frames = [f for f in span if f <= SCENE[1] and f in cams]

    # ---- 5. room, measured in this solve's frame (so camera and room agree by construction)
    room_params, room_report = room.measure(scene_frames, cams, rots, pts, segs, frames,
                                            {f: full_mask(f, 9) for f in scene_frames}, FX, CX, CY)

    # ---- 6. him
    offsets = {f: subject.offset(f, mask_small[f], pose, rots[f], FX, CX, CY, (WIDTH, HEIGHT)) for f in scene_frames}
    path = subject.floor_path(scene_frames, offsets, cams)

    # ---- checks
    P = np.array(list(pts.values()))
    chairs = P[(P[:, 1] > 0.05) & (P[:, 1] < 1.0) & (P[:, 0] > 5.0) & (np.abs(P[:, 2]) > 1.0) & (np.abs(P[:, 2]) < 2.3)]
    agree = [lines.line_agreement(segs[f], rots[f], FX, CX, CY) for f in scene_frames if f in anchor_set]
    window = [f for f in unique if f <= VISTA4D_END][-49:]
    measurement = {
        "lens": {"fxPixels": FX, "horizontalFovDeg": round(math.degrees(2 * math.atan(CX / FX)), 2),
                 "method": "vanishing points of perpendicular room edges (no lens assumed) + line agreement sweep"},
        "rotation": {"lineAnchoredFrames": len([f for f in scene_frames if f in anchor_set]),
                     "frames": len(scene_frames), "anchorFrame": anchor,
                     "lineAgreementOnAnchors": round(sum(a for a, _ in agree) / max(sum(t for _, t in agree), 1), 3)},
        "matchmove": {"initialPair": [pa, pb], "points": len(pts),
                      "reprojectionPx": {"median": round(float(np.median(err)), 3),
                                         "p90": round(float(np.percentile(err, 90)), 3)}},
        "scale": {"metresPerUnit": round(scale, 4), "floorRule": "lowest triangulated point seen in 6+ frames",
                  "cameraHeightAtStartM": ASSUME["headHeightM"]},
        "crossChecks": {"chairPointsHeightM": [round(float(np.percentile(chairs[:, 1], q)), 2) for q in (10, 50, 90)]
                        if len(chairs) else None,
                        "ceilingHeightM": room_report.get("ceiling height", {}).get("value"),
                        "note": "lounge-chair seats/arms ~0.4-0.65 m and backs ~0.75 m; office ceiling ~2.7-3.0 m"},
        "room": room_report,
    }
    if args.report:
        print(json.dumps(measurement, indent=1))

    # ---- spec
    t0 = SCENE[0]
    cam_samples, subj_samples = [], []
    prev_yaw = 90.0
    for i, f in enumerate(scene_frames):
        q = Rotation.from_matrix(rots[f]).as_quat()                    # x, y, z, w
        cam_samples.append({"t": round((f - t0) / FPS, 4), "sourceFrame": f,
                            "position": [round(float(v), 4) for v in cams[f]],
                            "rotation": [round(float(v), 8) for v in q],
                            "intrinsics": {"fx": FX, "fy": FX, "cx": CX, "cy": CY, "imageSize": [WIDTH, HEIGHT]}})
        j0, j1 = scene_frames[max(0, i - 3)], scene_frames[min(len(scene_frames) - 1, i + 3)]
        v = (path[j1] - path[j0]) / max((j1 - j0) / FPS, 1e-6)
        if np.linalg.norm(v) > 0.4:
            prev_yaw = math.degrees(math.atan2(v[0], v[1]))               # facing his walking direction
        x, z = path[f]
        subj_samples.append({"t": round((f - t0) / FPS, 4), "position": [round(float(x), 4),
                             ASSUME["subjectHeightM"] / 2, round(float(z), 4)], "yawDegrees": round(prev_yaw, 2)})
    spec = {
        "schemaVersion": "1.0", "kind": "blenderSceneSpec", "sceneId": "severance-lobby",
        "description": "A man in a dark suit steps out of an elevator into a white office lobby and walks toward the "
                       "seating area while the camera follows him through the doorway.",
        "source": {"video": args.video.name, "fps": FPS, "materialFps": 24, "frames": list(SCENE),
                   "letterboxRows": [TOP, BOTTOM], "imageSize": [WIDTH, HEIGHT],
                   "repeatedFrames": [f for f in repeated if SCENE[0] <= f <= SCENE[1]]},
        "coordinates": {"upAxis": "+Y", "cameraForwardAxis": "-Z", "lengthUnit": "meter",
                        "origin": f"floor under the source camera at frame {ORIGIN_FRAME}; axes = the room's walls"},
        "assumptions": {**ASSUME, "fxPixels": FX, "focalMmSuper35": round(FX / WIDTH * 24.89, 1),
                        "note": "scale from the camera starting at his head height; distances scale together"},
        "ground": {"y": 0.0, "size": 30, "surface": "concrete"},
        "boxes": room.boxes(room_params),
        "camera": {"id": "source_camera", "samples": cam_samples},
        "subjects": [{"id": "subject_1", "label": "man in a dark suit", "kind": "human",
                      "size": [0.5, ASSUME["subjectHeightM"], 0.3], "samples": subj_samples}],
        "vista4dWindow": {"sourceFrames": [window[0], window[-1]], "uniqueFrames": window,
                          "t": [round((window[0] - t0) / FPS, 4), round((window[-1] - t0) / FPS, 4)],
                          "note": "49 unique frames (repeats dropped): from behind him in the elevator as the doors "
                                  "open, through the doorway. 2.39:1 letterbox, same 16:9 crop note as starwars-b."},
        "measurement": measurement,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(spec, indent=1))
    if args.report:
        report_lens(args.video, work)
    mm = measurement["matchmove"]["reprojectionPx"]
    print(f"wrote {args.output}: {len(cam_samples)} camera samples, matchmove {mm['median']} px median, "
          f"scale {scale:.3f} m/unit, him {path[scene_frames[0]].round(2)} -> {path[scene_frames[-1]].round(2)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
