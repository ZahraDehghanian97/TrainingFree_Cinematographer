#!/usr/bin/env python3
"""Person masks and pose landmarks for the Severance clip (MediaPipe; run it in a Python that has mediapipe,
e.g. 3.11 - the main pipeline does not need it).

    python pose_masks.py --video severance.mp4 --first 100 --last 200 --output-dir <work>

Writes <work>/pose.json ({frame: {name: [x_px, y_px, visibility]}}) and <work>/masks.npz (bool, 1/4 resolution) for
the letterbox-cropped frames. The masks keep the moving person out of every line and feature measurement.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import cv2
import mediapipe as mp
import numpy as np

TOP, BOTTOM = 92, 628
NAMES = {0: "nose", 7: "lear", 8: "rear", 11: "lsh", 12: "rsh", 23: "lhip", 24: "rhip", 27: "lank", 28: "rank"}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--video", type=Path, required=True)
    ap.add_argument("--first", type=int, default=100)
    ap.add_argument("--last", type=int, default=200)
    ap.add_argument("--output-dir", type=Path, required=True)
    args = ap.parse_args(argv)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    pose = mp.solutions.pose.Pose(static_image_mode=False, model_complexity=1, enable_segmentation=True,
                                  smooth_landmarks=True)
    capture = cv2.VideoCapture(str(args.video))
    landmarks, masks, index = {}, {}, 0
    while True:
        ok, frame = capture.read()
        if not ok or index > args.last:
            break
        if index >= args.first:
            rgb = cv2.cvtColor(frame[TOP:BOTTOM], cv2.COLOR_BGR2RGB)
            result = pose.process(rgb)
            h, w = rgb.shape[:2]
            if result.pose_landmarks:
                lm = result.pose_landmarks.landmark
                landmarks[index] = {n: [lm[k].x * w, lm[k].y * h, lm[k].visibility] for k, n in NAMES.items()}
            m = np.zeros((h // 4, w // 4), bool)
            if result.segmentation_mask is not None:
                m = cv2.resize((result.segmentation_mask > 0.4).astype(np.uint8), (w // 4, h // 4)) > 0
            masks[str(index)] = m
        index += 1
    (args.output_dir / "pose.json").write_text(json.dumps(landmarks))
    np.savez_compressed(args.output_dir / "masks.npz", **masks)
    print(f"pose on {len(landmarks)} frames, masks for {len(masks)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
