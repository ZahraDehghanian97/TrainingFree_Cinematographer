"""Frame bookkeeping and 2D tracking for the Severance shot.

- repeated frames: the clip is 24 fps material in a 30 fps file (one frame in five repeats); repeats carry no new
  information and are dropped before any measurement.
- relative rotations between consecutive unique frames (essential matrix on background features): only used to pick
  the right 90-degree branch of the line fit and to fill frames the room's lines cannot fit.
- KLT tracks on the background (person masked out), each step checked against the known rotations.
"""
from __future__ import annotations

import cv2
import numpy as np

from lines import C


def repeated_frames(frames, threshold=0.8) -> list[int]:
    """Indices whose mean absolute difference from the previous frame (half resolution, grey) is below threshold."""
    out = []
    prev = None
    for i, f in enumerate(frames):
        g = cv2.cvtColor(f[::2, ::2], cv2.COLOR_BGR2GRAY).astype(float)
        if prev is not None and np.abs(g - prev).mean() < threshold:
            out.append(i)
        prev = g
    return out


def bearings(points, R, fx, cx, cy) -> np.ndarray:
    """Unit world directions of image points seen by a camera with camera-to-world rotation R."""
    r = np.c_[(points[:, 0] - cx) / fx, (points[:, 1] - cy) / fx, np.ones(len(points))]
    b = (R @ C @ r.T).T
    return b / np.linalg.norm(b, axis=1, keepdims=True)


def verify(b1, b2, iters=300, tol_deg=0.15, seed=1) -> np.ndarray:
    """Matches consistent with one camera translation. With rotations removed, a static point's two bearings and the
    baseline t are coplanar: t is perpendicular to b1 x b2. Two matches fix t (2-point RANSAC)."""
    rng = np.random.default_rng(seed)
    n = np.cross(b1, b2)
    small = np.linalg.norm(n, axis=1) < np.sin(np.radians(0.05))     # no parallax: consistent with any t
    idx = np.flatnonzero(~small)
    if len(idx) < 2:
        return small
    best = small
    for _ in range(iters):
        i, j = rng.choice(idx, 2, replace=False)
        t = np.cross(n[i], n[j])
        if np.linalg.norm(t) < 1e-12:
            continue
        t /= np.linalg.norm(t)
        inl = (np.degrees(np.arcsin(np.clip(np.abs(n @ t), 0, 1))) < tol_deg) | small
        if inl.sum() > best.sum():
            best = inl
    return best


def relative_rotations(frames: dict, masks: dict, order: list[int], fx, cx, cy) -> dict:
    """(a, b) -> (R_cv, matches, inliers) between consecutive unique frames, R_cv mapping OpenCV camera a to b.
    Of the two rotations an essential matrix allows, the smaller one is kept (consecutive frames turn little)."""
    K = np.array([[fx, 0, cx], [0, fx, cy], [0, 0, 1]])
    sift = cv2.SIFT_create(nfeatures=4000, contrastThreshold=0.008)
    feats = {}
    for f in order:
        g = cv2.cvtColor(frames[f], cv2.COLOR_BGR2GRAY)
        kp, des = sift.detectAndCompute(g, (~masks[f]).astype(np.uint8) * 255)
        feats[f] = (np.array([k.pt for k in kp], np.float32).reshape(-1, 2), des)
    bf = cv2.BFMatcher(cv2.NORM_L2)
    angle = lambda R: np.degrees(np.linalg.norm(cv2.Rodrigues(R)[0]))
    out = {}
    for a, b in zip(order[:-1], order[1:]):
        (p1, d1), (p2, d2) = feats[a], feats[b]
        out[(a, b)] = None
        if d1 is None or d2 is None or len(p1) < 12 or len(p2) < 12:
            continue
        good = [x for x, y in (m for m in bf.knnMatch(d1, d2, k=2) if len(m) == 2) if x.distance < 0.75 * y.distance]
        if len(good) < 12:
            continue
        pa = p1[[g.queryIdx for g in good]]
        pb = p2[[g.trainIdx for g in good]]
        E, inl = cv2.findEssentialMat(pa, pb, K, cv2.RANSAC, 0.999, 1.0)
        if E is None or E.shape != (3, 3):
            continue
        R1, R2, _ = cv2.decomposeEssentialMat(E)
        out[(a, b)] = (R1 if angle(R1) < angle(R2) else R2, len(good), int(inl.sum()))
    return out


def klt_tracks(frames: dict, masks: dict, order: list[int], rotations: dict, fx, cx, cy,
               max_points=1500, min_distance=10) -> list[list[tuple[int, np.ndarray]]]:
    """Corner tracks over the unique frames: forward-backward checked, person masked, and each step kept only if it
    agrees with the measured rotations (verify). Returns tracks of at least 3 observations."""
    lk = dict(winSize=(21, 21), maxLevel=4, criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 30, 0.01))
    gray = {f: cv2.cvtColor(frames[f], cv2.COLOR_BGR2GRAY) for f in order}
    h, w = gray[order[0]].shape
    tracks, active, next_id = {}, {}, 0
    for k, f in enumerate(order):
        free = ~masks[f]
        if k and active:
            ids = list(active)
            p0 = np.array([active[i] for i in ids], np.float32).reshape(-1, 1, 2)
            p1, st, _ = cv2.calcOpticalFlowPyrLK(gray[order[k - 1]], gray[f], p0, None, **lk)
            pb, st2, _ = cv2.calcOpticalFlowPyrLK(gray[f], gray[order[k - 1]], p1, None, **lk)
            p1 = p1.reshape(-1, 2)
            ok = (st.ravel() == 1) & (st2.ravel() == 1) & (np.linalg.norm(pb.reshape(-1, 2) - p0.reshape(-1, 2), axis=1) < 0.7)
            inside = (p1[:, 0] >= 0) & (p1[:, 0] < w) & (p1[:, 1] >= 0) & (p1[:, 1] < h)
            ok &= inside
            ok[inside] &= free[p1[inside, 1].astype(int), p1[inside, 0].astype(int)]
            idx = np.flatnonzero(ok)
            if len(idx) >= 8:
                good = verify(bearings(p0.reshape(-1, 2)[idx], rotations[order[k - 1]], fx, cx, cy),
                              bearings(p1[idx], rotations[f], fx, cx, cy))
                ok[idx[~good]] = False
            active = {}
            for j, i in enumerate(ids):
                if ok[j]:
                    active[i] = p1[j]
                    tracks[i].append((f, p1[j].copy()))
        if len(active) < 0.6 * max_points:
            m = free.astype(np.uint8) * 255
            for p in active.values():
                cv2.circle(m, (int(p[0]), int(p[1])), min_distance, 0, -1)
            new = cv2.goodFeaturesToTrack(gray[f], max_points - len(active), 0.005, min_distance, mask=m, blockSize=7)
            for p in ([] if new is None else new.reshape(-1, 2)):
                active[next_id] = p
                tracks[next_id] = [(f, p.copy())]
                next_id += 1
    return [t for t in tracks.values() if len(t) >= 3]
