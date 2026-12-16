#!/usr/bin/env python3
"""Accuracy check for the Severance lobby: the measured room (and his box) drawn through the recreated source camera
over the real frames.

    python3 check_room.py --spec spec.json --video severance.mp4 --output check.jpg [--frames 125,150,170,184,195]

Red/green/blue = edges along X (toward the back wall) / Y (vertical) / Z (across the lobby); orange = his box. Where the
camera and the room are right, the clock, plant, chairs, light panel and wall corners sit on their edges.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import cv2
import numpy as np
from scipy.spatial.transform import Rotation

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lines import C  # noqa: E402
from room import wire_edges  # noqa: E402

COLOURS = {0: (0, 0, 255), 1: (0, 200, 0), 2: (255, 90, 0)}


def draw(frame, sample, edges, colour_of=lambda k: COLOURS[k]):
    R = Rotation.from_quat(sample["rotation"]).as_matrix()
    c = np.array(sample["position"])
    intr = sample["intrinsics"]

    def project(P):
        q = C @ R.T @ (np.asarray(P) - c)
        if q[2] <= 0.05:
            return None
        return intr["cx"] + intr["fx"] * q[0] / q[2], intr["cy"] + intr["fy"] * q[1] / q[2]

    out = frame.copy()
    for k, P0, (a, b) in edges:
        pts = []
        for t in np.linspace(a, b, 40):
            P = P0.copy()
            P[k] = t
            pts.append(project(P))
        for p, q in zip(pts[:-1], pts[1:]):
            if p is None or q is None or max(abs(p[0]), abs(q[0]), abs(p[1]), abs(q[1])) > 5000:
                continue
            cv2.line(out, (int(p[0]), int(p[1])), (int(q[0]), int(q[1])), colour_of(k), 2)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--spec", type=Path, required=True)
    ap.add_argument("--video", type=Path, required=True)
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--frames", default="125,140,150,160,170,178,184,190,195")
    args = ap.parse_args(argv)
    spec = json.loads(args.spec.read_text())
    top, bottom = spec["source"]["letterboxRows"]
    cams = {s["sourceFrame"]: s for s in spec["camera"]["samples"]}
    subject = spec["subjects"][0]
    want = [int(f) for f in args.frames.split(",")]
    capture, frames, index = cv2.VideoCapture(str(args.video)), {}, 0
    while index <= max(want):
        ok, frame = capture.read()
        if not ok:
            break
        if index in want:
            frames[index] = frame[top:bottom]
        index += 1
    room_edges = wire_edges(spec["boxes"])
    tiles = []
    for f in want:
        g = min(cams, key=lambda x: abs(x - f))
        image = draw(frames[f], cams[g], room_edges)
        sample = next((s for s in subject["samples"] if abs(s["t"] - cams[g]["t"]) < 1e-6), None)
        if sample:
            box = {"center": sample["position"], "size": subject["size"]}
            image = draw(image, cams[g], wire_edges([box]), lambda _: (0, 165, 255))
        cv2.putText(image, f"f{f}  t={cams[g]['t']:.2f}s", (12, 36), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (0, 255, 255), 2)
        tiles.append(cv2.resize(image, (640, int(640 * image.shape[0] / image.shape[1]))))
    while len(tiles) % 3:
        tiles.append(np.zeros_like(tiles[0]))
    cv2.imwrite(str(args.output), np.vstack([np.hstack(tiles[i:i + 3]) for i in range(0, len(tiles), 3)]),
                [cv2.IMWRITE_JPEG_QUALITY, 85])
    print(f"wrote {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
