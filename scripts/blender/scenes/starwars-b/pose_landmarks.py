#!/usr/bin/env python3
"""Body landmarks per frame for shot B (MediaPipe Pose, legacy solution API, bundled model_complexity=1).

    python pose_landmarks.py --video starwars.mp4 --output poseB.json

Needs mediapipe==0.10.14 (Python 3.11): newer releases download their models at runtime.
Writes {frame: {name: [x_px, y_px, visibility]}} in letterbox-cropped pixels (rows 92-627 of the 720p file).
"""
import argparse
import json

import cv2
import mediapipe as mp

TOP, BOTTOM, FIRST, LAST = 92, 627, 77, 382


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--video", required=True)
    ap.add_argument("--output", required=True)
    args = ap.parse_args()
    landmark = mp.solutions.pose.PoseLandmark
    names = {"nose": landmark.NOSE, "lsh": landmark.LEFT_SHOULDER, "rsh": landmark.RIGHT_SHOULDER,
             "lhip": landmark.LEFT_HIP, "rhip": landmark.RIGHT_HIP}
    pose = mp.solutions.pose.Pose(static_image_mode=False, model_complexity=1, smooth_landmarks=True)
    capture, index, out = cv2.VideoCapture(args.video), 0, {}
    while True:
        ok, frame = capture.read()
        if not ok:
            break
        if FIRST <= index <= LAST:
            crop = frame[TOP:BOTTOM]
            h, w = crop.shape[:2]
            result = pose.process(cv2.cvtColor(crop, cv2.COLOR_BGR2RGB))
            if result.pose_landmarks:
                lm = result.pose_landmarks.landmark
                out[index] = {k: [lm[v].x * w, lm[v].y * h, lm[v].visibility] for k, v in names.items()}
        index += 1
    with open(args.output, "w") as stream:
        json.dump(out, stream)
    print(f"{len(out)} frames with landmarks -> {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
