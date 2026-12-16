"""Per-frame camera rotation: room lines where they are strong, the feature chain in between.

The line fit (lines.fit_frame) is absolute (no drift) but only defined up to 90-degree turns about the vertical, and it
needs enough structure in view. The feature chain (tracking.relative_rotations) is continuous but drifts, badly so in
fast, blurred pans. Combined:
  1. chain all frames from the anchor (the frame whose lines fit best),
  2. on each frame with a strong line fit, take the 90-degree branch nearest the chain's prediction,
  3. drop line frames that disagree with their neighbours (the drift must change smoothly),
  4. the drift (chain -> lines) is interpolated over the remaining frames, so the result passes exactly through the
     line rotations and follows the chain's shape in between.
"""
from __future__ import annotations

import cv2
import numpy as np
from scipy.spatial.transform import Rotation

from lines import C, rotation


def step_ok(r, min_inliers=15, max_deg=8.0) -> bool:
    return r is not None and r[2] >= min_inliers and np.degrees(np.linalg.norm(cv2.Rodrigues(r[0])[0])) < max_deg


def chain(order, rel) -> dict:
    W = {order[0]: np.eye(3)}
    last = np.eye(3)
    for a, b in zip(order[:-1], order[1:]):
        r = rel.get((a, b))
        if step_ok(r):
            last = C @ r[0].T @ C            # OpenCV a->b point map  ->  env camera-to-world step
        W[b] = W[a] @ last
    return W


def _angle(A, B) -> float:
    return float(np.degrees(np.linalg.norm(Rotation.from_matrix(A.T @ B).as_rotvec())))


def combine(order, rel, line_fits, anchor, min_frac=0.45, min_axis=150.0, window=6, reject_deg=3.0):
    """Returns (rotations {frame: R}, anchors [frames whose rotation comes from the room lines])."""
    Wc = chain(order, rel)
    La = rotation(line_fits[anchor]["params"])
    pred = {f: La @ Wc[anchor].T @ Wc[f] for f in order}
    accepted = {}
    for f in order:
        r = line_fits.get(f)
        if r is None or r["frac"] < min_frac or sorted(r["per_axis"])[-2] < min_axis:
            continue                                             # needs two well-supported directions
        R = rotation(r["params"])
        branches = [Rotation.from_euler("Y", 90 * k, degrees=True).as_matrix() @ R for k in range(4)]
        accepted[f] = min(branches, key=lambda B: _angle(pred[f], B))
    keys = sorted(accepted)
    drift = {f: Rotation.from_matrix(pred[f].T @ accepted[f]).as_rotvec() for f in keys}
    keep = []
    for i, f in enumerate(keys):
        nb = [drift[keys[j]] for j in range(max(0, i - window), min(len(keys), i + window + 1)) if j != i]
        if len(nb) >= 2 and np.degrees(np.linalg.norm(drift[f] - np.median(nb, 0))) > reject_deg:
            continue
        keep.append(f)
    kd = np.array([drift[f] for f in keep])
    kt = np.array(keep, float)
    W = {f: pred[f] @ Rotation.from_rotvec([np.interp(f, kt, kd[:, j]) for j in range(3)]).as_matrix() for f in order}
    return W, keep
