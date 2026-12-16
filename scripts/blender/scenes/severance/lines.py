"""Camera rotation and lens from a room's straight edges (Manhattan world: walls, floor and ceiling are axis-aligned).

A straight 3D edge along world axis k projects to an image segment; the plane through the camera centre and that
segment (its interpretation plane) contains the edge, so the plane's normal n is perpendicular to axis k. For the right
rotation R and focal length fx, every structural segment has n . (R^T e_k) ~ 0 for one k. The fits below maximise the
segment length explained that way.

Conventions (same as the rest of scripts/blender): environment +Y up, camera looks along -Z, R is camera-to-world.
OpenCV camera axes (x right, y down, z forward) are C @ env camera axes, C = diag(1, -1, -1).
"""
from __future__ import annotations

import math

import cv2
import numpy as np
from scipy.optimize import least_squares
from scipy.spatial.transform import Rotation

C = np.diag([1.0, -1.0, -1.0])
_LSD = cv2.createLineSegmentDetector(cv2.LSD_REFINE_STD)


def segments(frame: np.ndarray, mask: np.ndarray | None = None, min_length: float = 30.0) -> np.ndarray:
    """LSD segments [x1, y1, x2, y2] longer than min_length px; segments whose midpoint lies in mask are dropped."""
    lines = _LSD.detect(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY))[0]
    if lines is None:
        return np.zeros((0, 4))
    lines = lines.reshape(-1, 4).astype(float)
    lines = lines[np.hypot(lines[:, 2] - lines[:, 0], lines[:, 3] - lines[:, 1]) > min_length]
    if mask is not None and len(lines):
        mx = np.clip(((lines[:, 0] + lines[:, 2]) / 2).astype(int), 0, mask.shape[1] - 1)
        my = np.clip(((lines[:, 1] + lines[:, 3]) / 2).astype(int), 0, mask.shape[0] - 1)
        lines = lines[~mask[my, mx]]
    return lines


def normals(lines: np.ndarray, fx: float, cx: float, cy: float) -> tuple[np.ndarray, np.ndarray]:
    """Unit interpretation-plane normals (OpenCV camera axes) and segment lengths (used as weights)."""
    r1 = np.stack([(lines[:, 0] - cx) / fx, (lines[:, 1] - cy) / fx, np.ones(len(lines))], 1)
    r2 = np.stack([(lines[:, 2] - cx) / fx, (lines[:, 3] - cy) / fx, np.ones(len(lines))], 1)
    n = np.cross(r1, r2)
    n /= np.linalg.norm(n, axis=1, keepdims=True)
    return n, np.hypot(lines[:, 2] - lines[:, 0], lines[:, 3] - lines[:, 1])


def rotation(params) -> np.ndarray:
    """Camera-to-world: yaw about world +Y, then pitch about camera +X, then roll about camera +Z (radians)."""
    return Rotation.from_euler("YXZ", params).as_matrix()


def euler(R: np.ndarray) -> np.ndarray:
    return Rotation.from_matrix(R).as_euler("YXZ")


def axes_in_camera(R: np.ndarray) -> np.ndarray:
    """Columns: world X, Y, Z directions in OpenCV camera axes."""
    return C @ R.T


def _residuals(params, n, w):
    return np.abs(n @ axes_in_camera(rotation(params))).min(1) * np.sqrt(w)


def refine(n, w, start, f_scale=0.008):
    return least_squares(_residuals, start, args=(n, w), loss="soft_l1", f_scale=f_scale * math.sqrt(np.median(w))).x


def rotation_grid(yaw=(-45, 45, 2), pitch=(-50, 50, 2), roll=(-20, 20, 2)):
    """Candidate rotations. Yaw within +-45 deg: a box looks the same turned by 90 deg, so this picks the nearest
    branch; the right branch is decided later from the feature chain (see camera.combine)."""
    ys, ps, rs = (np.radians(np.arange(a, b + 0.01, s)) for a, b, s in (yaw, pitch, roll))
    params = np.array(np.meshgrid(ys, ps, rs, indexing="ij")).reshape(3, -1).T
    mats = Rotation.from_euler("YXZ", params).as_matrix()
    return params, np.einsum("ij,gkj->gik", C, mats)


def grid_score(n, w, axes, tol=0.012):
    out = np.empty(len(axes))
    for a in range(0, len(axes), 4000):
        d = np.abs(np.einsum("si,gik->gsk", n, axes[a:a + 4000])).min(2)
        out[a:a + 4000] = ((d < tol) * w).sum(1)
    return out


def fit_frame(lines, fx, cx, cy, grid, tol=0.012) -> dict | None:
    """Best rotation for one frame: exhaustive grid, then a robust refine. per_axis = explained length per axis."""
    params, axes = grid
    n, w = normals(lines, fx, cx, cy)
    if len(n) < 8:
        return None
    s = grid_score(n, w, axes, tol)
    p = refine(n, w, params[int(s.argmax())])
    d = np.abs(n @ axes_in_camera(rotation(p)))
    k, ok = d.argmin(1), d.min(1) < tol
    return {"params": p, "frac": float(w[ok].sum() / w.sum()),
            "per_axis": [float(w[ok & (k == j)].sum()) for j in range(3)], "segments": len(n)}


def line_agreement(lines, R, fx, cx, cy, sigma=0.004) -> tuple[float, float]:
    """Soft fraction of segment length aligned with the room axes under rotation R (1 = every segment)."""
    n, w = normals(lines, fx, cx, cy)
    if len(n) == 0:
        return 0.0, 0.0
    d = np.abs(n @ axes_in_camera(R)).min(1)
    return float(np.sum(w * np.exp(-(d / sigma) ** 2))), float(w.sum())


# ---------- lens from vanishing points, with no lens assumed ----------

def _angle_err(sel, v):
    mid = (sel[:, :2] + sel[:, 2:]) / 2
    d = sel[:, 2:] - sel[:, :2]
    t = v[:2] / v[2] - mid if abs(v[2]) > 1e-9 else np.tile(v[:2], (len(sel), 1))
    c = np.abs(np.sum(d * t, 1)) / np.linalg.norm(d, axis=1) / (np.linalg.norm(t, axis=1) + 1e-12)
    return np.degrees(np.arccos(np.clip(c, 0, 1)))


def ransac_vanishing_points(lines, n_vps=3, iters=600, tol_deg=1.0, seed=0):
    rng = np.random.default_rng(seed)
    lines = lines.copy()
    w = np.hypot(lines[:, 2] - lines[:, 0], lines[:, 3] - lines[:, 1])
    found = []
    for _ in range(n_vps):
        if len(lines) < 4:
            break
        L = np.cross(np.c_[lines[:, :2], np.ones(len(lines))], np.c_[lines[:, 2:], np.ones(len(lines))])
        best = None
        for _ in range(iters):
            i, j = rng.choice(len(lines), 2, replace=False)
            v = np.cross(L[i], L[j])
            if np.linalg.norm(v) < 1e-12:
                continue
            inl = _angle_err(lines, v / np.linalg.norm(v)) < tol_deg
            if best is None or w[inl].sum() > best[0]:
                best = (w[inl].sum(), inl)
        if best is None or best[1].sum() < 4:
            break
        sel = lines[best[1]]
        Ls = np.cross(np.c_[sel[:, :2], np.ones(len(sel))], np.c_[sel[:, 2:], np.ones(len(sel))])
        Ls /= np.linalg.norm(Ls[:, :2], axis=1, keepdims=True)
        found.append((np.linalg.svd(Ls * np.sqrt(w[best[1]])[:, None])[2][-1], int(best[1].sum())))
        lines, w = lines[~best[1]], w[~best[1]]
    return found


def focal_from_vanishing_points(lines, cx, cy, max_dist=3000.0) -> list[float]:
    """For two perpendicular directions with finite vanishing points v1, v2: (v1 - c).(v2 - c) = -f^2."""
    pts = []
    for v, n in ransac_vanishing_points(lines):
        if abs(v[2]) < 1e-9 or n < 5:
            continue
        u = v[:2] / v[2] - [cx, cy]
        if np.hypot(*u) < max_dist:
            pts.append(u)
    out = []
    for a in range(len(pts)):
        for b in range(a + 1, len(pts)):
            q = -float(np.dot(pts[a], pts[b]))
            if q > 0:
                out.append(math.sqrt(q))
    return out
