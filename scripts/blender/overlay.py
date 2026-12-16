#!/usr/bin/env python3
"""Check a Blender scene against its video: proxy renders blended over the real frames, plus reprojection errors.

    python3 overlay.py --spec spec.json --video clip.mp4 --renders <out>/renders --output overlay.jpg \
        [--pose poseB.json] [--belt 341:495,349:375,...]

- overlay.jpg: each rendered frame with the proxies at 45 % opacity and the model's horizon (red line).
- printed table: for each checked frame, where the camera model puts her nose / shoulders / belt vs where they were
  measured (pose landmarks, belt rows read by eye), in pixels. This is the error to report for the source camera.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import numpy as np


def rotation_matrix(q):
    x, y, z, w = q
    return np.array([[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
                     [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
                     [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]])


def project(sample, point):
    """Environment point -> pixel (x right, y down) for a camera sample (camera looks along its local -Z)."""
    r = rotation_matrix(sample["rotation"])
    local = r.T @ (np.asarray(point, float) - np.asarray(sample["position"], float))
    intr = sample["intrinsics"]
    if local[2] >= 0:
        return None
    return (intr["cx"] + intr["fx"] * local[0] / -local[2], intr["cy"] - intr["fy"] * local[1] / -local[2])


def horizon_row(sample):
    """Image row of the vanishing line of the ground (a far point straight ahead at camera height)."""
    r = rotation_matrix(sample["rotation"])
    forward = r @ np.array([0, 0, -1.0])
    far = np.asarray(sample["position"]) + 1e6 * np.array([forward[0], 0, forward[2]]) / math.hypot(forward[0], forward[2])
    return project(sample, far)[1]


def main(argv=None) -> int:
    import cv2   # only the overlay image needs OpenCV; project() is plain numpy (tests run without cv2)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--spec", type=Path, required=True)
    ap.add_argument("--video", type=Path, required=True)
    ap.add_argument("--renders", type=Path, required=True)
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--pose", type=Path)
    ap.add_argument("--belt", default="", help="frame:row pairs of the belt row read by eye")
    ap.add_argument("--ridge-columns", default="1000-1270", help="image columns for the ridge check (subject-free)")
    args = ap.parse_args(argv)

    spec = json.loads(args.spec.read_text())
    top, bottom = spec["source"]["letterboxRows"]
    first = spec["source"]["frames"][0]
    camera = {s["sourceFrame"]: s for s in spec["camera"]["samples"]}
    subject = spec["subjects"][0]
    assume = spec["assumptions"]
    pose = {int(k): v for k, v in json.loads(args.pose.read_text()).items()} if args.pose else {}
    belt = {int(a): float(b) for a, b in (p.split(":") for p in args.belt.split(",") if p)}

    renders = {int(p.stem.split("_")[1]): p for p in sorted(args.renders.glob("proxy_*.png"))}
    capture, frames, index = cv2.VideoCapture(str(args.video)), {}, 0
    while True:
        ok, frame = capture.read()
        if not ok:
            break
        if index in renders:
            frames[index] = frame[top:bottom]
        index += 1

    tiles, errors = [], []
    print("frame   nose dy   shoulder dy  shoulder-width ratio   belt dy   (model - measured, px)")
    for frame_id in sorted(renders):
        cam = camera[frame_id]
        k = frame_id - first
        centre = subject["samples"][k]["position"]
        feet = [centre[0], 0.0, centre[2]]
        def point(dx, height):
            return [feet[0] + dx, height, feet[2]]
        row = [f"{frame_id:5d}"]
        p = pose.get(frame_id)
        nose_ok = p is not None and p["nose"][2] > 0.9 and 0 < p["nose"][1] < bottom - top and frame_id <= 329
        if nose_ok:
            n = project(cam, point(0, assume["noseHeightM"]))
            row.append(f"{n[1] - p['nose'][1]:+8.1f}")
            errors.append(abs(n[1] - p["nose"][1]))
            l, r = project(cam, point(-assume["shoulderWidthM"] / 2, assume["shoulderHeightM"])), \
                project(cam, point(assume["shoulderWidthM"] / 2, assume["shoulderHeightM"]))
            measured_y = (p["lsh"][1] + p["rsh"][1]) / 2
            row.append(f"{(l[1] + r[1]) / 2 - measured_y:+10.1f}")
            row.append(f"{abs(r[0] - l[0]) / abs(p['lsh'][0] - p['rsh'][0]):14.3f}")
        else:
            row += [f"{'-':>8}", f"{'-':>10}", f"{'-':>14}"]
        if frame_id in belt:
            b = project(cam, point(0, assume["beltHeightM"]))
            row.append(f"{b[1] - belt[frame_id]:+12.1f}")
            errors.append(abs(b[1] - belt[frame_id]))
        print("  ".join(row))

        image = frames[frame_id].copy()
        proxy = cv2.imread(str(renders[frame_id]), cv2.IMREAD_UNCHANGED)
        alpha = proxy[..., 3:4].astype(float) / 255 * 0.45
        image = (image * (1 - alpha) + proxy[..., :3] * alpha).astype(np.uint8)
        y_h = int(round(horizon_row(cam)))
        cv2.line(image, (0, y_h), (image.shape[1], y_h), (0, 0, 255), 2)
        cv2.putText(image, f"f{frame_id}  t={cam['t']:.2f}s", (12, 34), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (0, 255, 255), 2)
        tiles.append(cv2.resize(image, (640, int(640 * image.shape[0] / image.shape[1]))))
    if len(tiles) % 2:
        tiles.append(np.zeros_like(tiles[0]))
    cv2.imwrite(str(args.output), np.vstack([np.hstack(tiles[i:i + 2]) for i in range(0, len(tiles), 2)]),
                [cv2.IMWRITE_JPEG_QUALITY, 85])
    if errors:
        print(f"body points, vertical reprojection error: median {np.median(errors):.1f} px, max {np.max(errors):.1f} px "
              f"(image height {bottom - top} px)")
    ridge_check(spec, camera, frames, args.ridge_columns)
    return 0


def ridge_check(spec, camera, frames, columns: str) -> None:
    import cv2
    """Independent check of the camera's rotation: the backdrop ridge vs the real sky/mountain edge.

    The body-point errors above reuse the measurements the camera was fitted to; the ridge is far away (its image
    position depends on rotation only) and is compared in columns the subject never covers.
    """
    if not spec.get("backdrop") or not columns:
        return
    x0, x1 = (int(v) for v in columns.split("-"))
    points = [p for ridge in spec["backdrop"] for p in ridge["points"]]
    print(f"backdrop ridge vs sky edge, columns {x0}-{x1} (model - image, px): median / 90th percentile")
    all_errors = []
    for frame_id in sorted(frames):
        hsv = cv2.cvtColor(frames[frame_id], cv2.COLOR_BGR2HSV).astype(int)
        sky = (hsv[..., 2] > 165) & (hsv[..., 1] < 90)
        errors = []
        for projected in (project(camera[frame_id], p) for p in points):
            if projected is None or not x0 <= int(round(projected[0])) < x1:
                continue
            column = sky[:, int(round(projected[0]))]
            if not column.all():
                errors.append(projected[1] - np.argmin(column))
        if errors:
            all_errors += errors
            print(f"  {frame_id:5d}  {np.median(errors):+6.1f} / {np.percentile(np.abs(errors), 90):5.1f}")
    if all_errors:
        print(f"  all     {np.median(all_errors):+6.1f} / {np.percentile(np.abs(all_errors), 90):5.1f}")


if __name__ == "__main__":
    raise SystemExit(main())
