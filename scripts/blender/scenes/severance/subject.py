"""Where he is: his offset from the camera per frame, in metres, then a cleaned floor path.

Distance comes from apparent size, which needs no scene scale:
  - head width of the person mask near its top: 0.19 m (head plus hair), works when only his head is in view;
  - shoulder joints (MediaPipe): 0.40 m apart (biacromial breadth), when both are confidently detected.
The two agree within ~10 % where both exist; their median is used. Direction = the bearing of the head centre (head
estimate) or the shoulder midpoint, through the camera's measured rotation.
"""
from __future__ import annotations

import cv2
import numpy as np

from tracking import bearings

HEAD_M, SHOULDER_M = 0.19, 0.40


def offset(frame_id, mask_small, pose, R, fx, cx, cy, image_size):
    w, h = image_size
    estimates = []
    m = cv2.resize(mask_small.astype(np.uint8), (w, h), interpolation=cv2.INTER_NEAREST) > 0
    rows = np.flatnonzero(m.any(1))
    if len(rows) > 20:
        top = rows[0]
        band = [y for y in range(top + 8, top + 8 + max(30, int(0.18 * (rows[-1] - top)))) if y < h and m[y].any()]
        if len(band) >= 10:
            head_px = np.percentile([np.ptp(np.flatnonzero(m[y])) for y in band], 60)
            centre = np.array([[np.mean([np.flatnonzero(m[y]).mean() for y in band]), np.mean(band)]])
            estimates.append((fx * HEAD_M / max(head_px, 1.0), centre))
    p = pose.get(frame_id)
    if p and min(p["lsh"][2], p["rsh"][2]) > 0.6:
        l, r = np.array(p["lsh"][:2]), np.array(p["rsh"][:2])
        sw = np.linalg.norm(l - r)
        d = fx * SHOULDER_M / max(sw, 1.0)
        if not estimates or 0.6 < d / estimates[0][0] < 1.6:      # reject a shoulder pair the head disagrees with
            estimates.append((d, ((l + r) / 2)[None, :]))
    if not estimates:
        return None
    d = float(np.median([e[0] for e in estimates]))
    b = bearings(estimates[-1][1], R, fx, cx, cy)[0]
    return b * d


def floor_path(frames, offsets: dict, cams: dict, reject_m=0.3, radius=8) -> dict:
    """Floor position (x, z) per frame: camera + offset, outliers against a running median dropped, then a local
    linear fit (+-radius frames)."""
    keys = sorted(f for f in offsets if offsets[f] is not None and f in cams)
    xz = np.array([(cams[f] + offsets[f])[[0, 2]] for f in keys])
    med = np.array([np.median(xz[max(0, i - 6):i + 7], 0) for i in range(len(keys))])
    ok = np.linalg.norm(xz - med, axis=1) < reject_m
    K = np.array(keys, float)[ok]
    V = xz[ok]
    out = {}
    for f in frames:
        near = np.abs(K - f) <= radius
        if near.sum() < 3:
            out[f] = V[np.argmin(np.abs(K - f))]
            continue
        A = np.c_[np.ones(near.sum()), K[near] - f]
        out[f] = np.linalg.lstsq(A, V[near], rcond=None)[0][0]
    return out
