"""Camera positions from background tracks (matchmoving), with the rotations already measured.

1. Two frames with good parallax: the baseline direction is the vector perpendicular to every (b1 x b2); triangulate.
2. Every other frame by resection: with its rotation known, the camera centre is the point the bearings to known 3D
   points pass through - a linear problem in 3 unknowns, solved with 2-point RANSAC. New points are triangulated as
   frames register (at least 1.5 degrees of parallax).
3. Bundle adjustment: camera centres, small rotation corrections and points, scored in pixels (robust loss). Frames
   whose rotation comes from the room lines are held to it (0.1 deg); the others may move (3 deg).

Units are arbitrary until make_spec scales them (floor and camera height).
"""
from __future__ import annotations

import numpy as np
from scipy.optimize import least_squares
from scipy.sparse import lil_matrix
from scipy.spatial.transform import Rotation

from lines import C
from tracking import bearings


def triangulate(centres, dirs) -> np.ndarray:
    A, y = np.zeros((3, 3)), np.zeros(3)
    for c, b in zip(centres, dirs):
        P = np.eye(3) - np.outer(b, b)
        A += P
        y += P @ c
    return np.linalg.solve(A, y)


def _max_parallax(dirs) -> float:
    best = 0.0
    for i in range(len(dirs)):
        for j in range(i + 1, len(dirs)):
            best = max(best, np.degrees(np.arccos(np.clip(np.dot(dirs[i], dirs[j]), -1, 1))))
    return best


def resect(X, b, iters=200, tol_deg=0.4, seed=3):
    rng = np.random.default_rng(seed)
    if len(X) < 4:
        return None, None

    def inliers(c):
        v = X - c
        v /= np.linalg.norm(v, axis=1, keepdims=True)
        return np.degrees(np.arccos(np.clip(np.sum(v * b, 1), -1, 1))) < tol_deg

    best = None
    for _ in range(iters):
        i, j = rng.choice(len(X), 2, replace=False)
        try:
            inl = inliers(triangulate([X[i], X[j]], [b[i], b[j]]))
        except np.linalg.LinAlgError:
            continue
        if best is None or inl.sum() > best.sum():
            best = inl
    if best is None or best.sum() < 4:
        return None, None
    for _ in range(3):
        c = triangulate(X[best], b[best])
        best = inliers(c)
        if best.sum() < 4:
            return None, None
    return c, best


def register(order, W, tracks, pair, fx, cx, cy, min_parallax=1.5, tol_deg=0.4):
    """Incremental registration from the initial pair. Returns (centres {frame: c}, points {track index: X})."""
    B, obs = {}, {}
    for p, t in enumerate(tracks):
        for f, uv in t:
            B[(p, f)] = bearings(np.array([uv]), W[f], fx, cx, cy)[0]
            obs.setdefault(f, []).append(p)
    a, b = pair
    shared = sorted(set(obs[a]) & set(obs[b]))
    ba = np.array([B[(p, a)] for p in shared])
    bb = np.array([B[(p, b)] for p in shared])
    t = np.linalg.svd(np.cross(ba, bb))[2][-1]
    cams = {a: np.zeros(3)}
    for sign in (1, -1):
        cb = sign * t
        X = [triangulate([np.zeros(3), cb], [ba[k], bb[k]]) for k in range(len(shared))]
        if np.mean([X[k] @ ba[k] > 0 and (X[k] - cb) @ bb[k] > 0 for k in range(len(shared))]) > 0.5:
            cams[b] = cb
            break
    pts = {}

    def add_points():
        for p, track in enumerate(tracks):
            if p in pts:
                continue
            fs = [f for f, _ in track if f in cams]
            if len(fs) < 2:
                continue
            dirs = [B[(p, f)] for f in fs]
            if _max_parallax(dirs) < min_parallax:
                continue
            X = triangulate([cams[f] for f in fs], dirs)
            if all((X - cams[f]) @ B[(p, f)] > 0 for f in fs):
                pts[p] = X

    add_points()
    changed = True
    while changed:
        changed = False
        for f in sorted(order, key=lambda g: min(abs(g - a), abs(g - b))):
            if f in cams:
                continue
            ps = [p for p in obs.get(f, []) if p in pts]
            if len(ps) < 6:
                continue
            c, inl = resect(np.array([pts[p] for p in ps]), np.array([B[(p, f)] for p in ps]), tol_deg=tol_deg)
            if c is None or inl.sum() < 6:
                continue
            cams[f] = c
            changed = True
            add_points()
    return cams, pts


def bundle_adjust(cams, pts, W, tracks, fx, cx, cy, gauge, rot_sigma: dict, smooth=0.2, max_nfev=300):
    """Refine centres, rotation corrections and points by reprojection. gauge = (a, b): centre a fixed, |c_b - c_a|
    kept (the scale is set later). Returns refined cams, rotations, points, per-observation errors (px)."""
    fl = sorted(cams)
    fi = {f: i for i, f in enumerate(fl)}
    pl = sorted(pts)
    pi = {p: i for i, p in enumerate(pl)}
    nc, npn = len(fl), len(pl)
    obs = [(fi[f], pi[p], uv) for p in pl for f, uv in tracks[p] if f in fi]
    oc = np.array([o[0] for o in obs])
    op = np.array([o[1] for o in obs])
    ouv = np.array([o[2] for o in obs], float)
    W0 = np.array([W[f] for f in fl])
    sig = np.array([rot_sigma.get(f, 3.0) for f in fl])
    a, b = gauge
    ga, gb = fi[a], fi[b]
    base0 = np.linalg.norm(cams[b] - cams[a])
    x0 = np.r_[np.zeros(3 * nc), np.array([cams[f] for f in fl]).ravel(), np.array([pts[p] for p in pl]).ravel()]

    def unpack(x):
        return x[:3 * nc].reshape(-1, 3), x[3 * nc:6 * nc].reshape(-1, 3), x[6 * nc:].reshape(-1, 3)

    def fun(x):
        dr, c, X = unpack(x)
        Rc = W0 @ Rotation.from_rotvec(dr).as_matrix()
        pc = np.einsum("ij,njk,nk->ni", C, np.transpose(Rc[oc], (0, 2, 1)), X[op] - c[oc])
        z = np.maximum(pc[:, 2], 1e-3)
        res = np.c_[cx + fx * pc[:, 0] / z - ouv[:, 0], cy + fx * pc[:, 1] / z - ouv[:, 1]].ravel()
        prior = (np.degrees(dr) / sig[:, None]).ravel()
        sm = smooth * (c[:-2] - 2 * c[1:-1] + c[2:]).ravel() / max(base0, 1e-6) * 100
        g = np.r_[c[ga] * 1e3, (np.linalg.norm(c[gb] - c[ga]) - base0) * 1e3]
        return np.r_[res, prior, sm, g]

    m_res = 2 * len(obs)
    S = lil_matrix((m_res + 3 * nc + 3 * (nc - 2) + 4, len(x0)), dtype=int)
    for k, (ci, p) in enumerate(zip(oc, op)):
        for r in (2 * k, 2 * k + 1):
            S[r, 3 * ci:3 * ci + 3] = 1
            S[r, 3 * nc + 3 * ci:3 * nc + 3 * ci + 3] = 1
            S[r, 6 * nc + 3 * p:6 * nc + 3 * p + 3] = 1
    r = m_res
    for i in range(nc):
        S[r:r + 3, 3 * i:3 * i + 3] = 1
        r += 3
    for i in range(1, nc - 1):
        for j in range(3):
            for q in (i - 1, i, i + 1):
                S[r, 3 * nc + 3 * q + j] = 1
            r += 1
    S[r:r + 3, 3 * nc + 3 * ga:3 * nc + 3 * ga + 3] = 1
    r += 3
    S[r, 3 * nc + 3 * ga:3 * nc + 3 * ga + 3] = 1
    S[r, 3 * nc + 3 * gb:3 * nc + 3 * gb + 3] = 1
    sol = least_squares(fun, x0, jac_sparsity=S, loss="soft_l1", f_scale=1.5, x_scale="jac", max_nfev=max_nfev)
    dr, c, X = unpack(sol.x)
    err = np.linalg.norm(fun(sol.x)[:m_res].reshape(-1, 2), axis=1)
    rotations = {f: W[f] @ Rotation.from_rotvec(dr[i]).as_matrix() for f, i in fi.items()}
    good = np.zeros(npn, int)
    for k in range(len(obs)):
        if err[k] < 1.5:
            good[op[k]] += 1
    return ({f: c[i] for f, i in fi.items()}, rotations, {p: X[i] for p, i in pi.items()}, err,
            {p: int(good[i]) for p, i in pi.items()})
