#!/usr/bin/env python3
"""Globally re-align a long-video Pi3X reconstruction and rebuild its static map from all frames.

    python3 scripts/longvideo/global_align.py --prepared <run>/preprocessed \\
        --output-dir /media/external20/arian_fathi/work/longvideo/aligned/<name>

CPU only. Reads Morteza's prepared folder; writes a corrected copy in the same layout to --output-dir (his folder is
never touched), then runs diagnose_reconstruction.py on the result (--no-diagnose to skip).

Why: his windows are aligned one after another (window k to window k-1 through their 17 shared frames). Errors add
up: frames 6+ s apart disagree by ~10% in depth, and each window's Pi3X chose its own lens (765-837 px). A map built
from all frames then puts late geometry in front of early surfaces.

Model. Window k gets a correction Sim(3) T_k = (s_k, R_k, t_k) applied to its world about its own pivot (the camera
of its middle frame: P -> s R (P - pivot) + pivot + t, so a scale difference between neighbouring windows does not
slide the camera through their overlap) (window 0 fixed: the gauge), and
the whole clip gets ONE focal length f* (--per-window-focal: one per window). A frame's correction blends its windows'
parameters with the same smootherstep weights his overlap hand-off used (log s, rotation vector, translation), so a
frame owned by one window gets exactly that window's correction. Corrected frame t:
    camera-to-world  [R_t Rc_t | s_t R_t (c_t - p_t) + p_t + t_t]      depth  s_t * D_t      intrinsics  fx = f* * (fx/fy), fy = f*
Fit: static points of sampled frames are projected into every other sampled frame and their depth compared with that
frame's depth (log ratio, soft-L1), over ALL frame pairs, so frames 10 s apart constrain each other directly. Points
far behind the other frame's surface (occluded) are excluded; the visible set is re-selected after each round. Depth
cannot see a window sliding along a plane (floor, facade), so a second robust term keeps the corrected camera path
smooth (its acceleration), weighted at ~10% of the depth term.

Depth terms (depth only, cameras untouched): --depth-disparity (default on), a per-window inverse-depth shift
z -> z / (1 + beta z) (near and far geometry rescale differently); --depth-knots N, a depth scale at N knots over
time (depth scale drifting inside a window). alignment_report.json breaks the remaining error down by source depth,
source frame and frame gap, which says which of the two is needed.

Static map. Candidates from every --map-stride frame (half-resolution grid, people and depth edges excluded); each is
checked against every --verify-stride frame: agree (|dz|/z <= 4%), free-space conflict (>= 8% in front of the measured
static surface), occluded/person/edge = neutral. Rejected when conflicts >= max(2, 25% of agreements); points seen only
once are kept (that is the non-causal content). One point per voxel at his voxel size (the best supported); if over
--max-points, an even random subset (as his map does), nothing area-biased. Written as static_map.npz in his format.

Output folder: global_reconstruction/ (cameras.npz, depths/ in the source format, masks, video, clips.json),
static_map.npz, cameras_global.npz and windows/*/cameras_tgt.npz (his target cameras moved by the same per-frame
correction), manifest.json (his, re-pointed and re-hashed, plus global_alignment), alignment_report.json,
diagnostics/.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import diagnose_reconstruction as dr  # noqa: E402

AGREE, FRONT = 0.04, 0.08


def smootherstep(count):
    t = np.linspace(0.0, 1.0, count)
    w = t * t * t * (10.0 + t * (-15.0 + 6.0 * t))
    w[0], w[-1] = 0.0, 1.0
    return w


def window_weights(windows, n):
    """n x K weights reproducing his sequential hand-off: window k fades in over the frames it shares with k-1."""
    K = len(windows)
    W = np.zeros((n, K))
    assigned = np.zeros(n, bool)
    for k, frames in enumerate(windows):
        frames = sorted(set(int(f) for f in frames if 0 <= f < n))
        if k == 0:
            W[frames, 0] = 1.0
            assigned[frames] = True
            continue
        shared = [f for f in frames if assigned[f]]
        if len(shared) >= 2:
            for f, w in zip(shared, smootherstep(len(shared))):
                W[f] *= 1.0 - w
                W[f, k] += w
        for f in frames:
            if not assigned[f]:
                W[f] = 0.0
                W[f, k] = 1.0
                assigned[f] = True
    if not assigned.all():
        raise ValueError(f"frames not covered by any window: {np.flatnonzero(~assigned).tolist()[:10]}")
    return W


def rotvec_to_matrix(v):
    v = np.atleast_2d(v)
    theta = np.linalg.norm(v, axis=1)
    k = v / np.maximum(theta, 1e-12)[:, None]
    K = np.zeros((len(v), 3, 3))
    K[:, 0, 1], K[:, 0, 2], K[:, 1, 0] = -k[:, 2], k[:, 1], k[:, 2]
    K[:, 1, 2], K[:, 2, 0], K[:, 2, 1] = -k[:, 0], -k[:, 1], k[:, 0]
    s, c = np.sin(theta)[:, None, None], np.cos(theta)[:, None, None]
    return np.eye(3)[None] + s * K + (1 - c) * (K @ K)


class Model:
    """Parameters, in order:
       per window k >= 1: log s, rotation vector (3), translation / depth unit (3)      -- the world Sim(3)
       focal: one log factor for the clip (or one per window)
       --depth-disparity: per window k >= 1 a shift of inverse depth (beta / depth unit): z -> z / (1 + beta z)
                          (near and far geometry rescale differently; a common monocular depth error)
       --depth-knots N:   a depth-only log scale at N knots over time, linear in between (frame-to-frame depth
                          scale drift that the cameras do not share), with a weak prior towards 0
    Depth terms touch depth only, not the cameras."""

    def __init__(self, data, per_window_focal=False, disparity=False, depth_knots=0):
        self.n, self.K = data["n"], len(data["windows"])
        self.W = window_weights(data["windows"], self.n)
        # Each window scales and rotates about its own pivot (its middle frame's camera), not the world origin.
        # For one window this is the same family of transforms (the translation absorbs the difference); what changes
        # is the blend through an overlap: a scale difference between neighbours now moves the camera by
        # (s_k - s_k-1) * |camera - pivot| (~16 frames of travel) instead of * |camera - origin| (up to the whole
        # clip's travel), which on stable_v3 traded speed bumps at the joins against depth agreement.
        centres = data["poses"][:, :3, 3]
        self.pivots = np.array([centres[int(np.median(sorted(set(int(f) for f in w if 0 <= f < self.n))))]
                                for w in data["windows"]])
        self.pivot = self.W @ self.pivots
        self.unit = float(np.median(data["depths"][data["depths"] > 0]))
        fy = data["intrinsics"][:, 1]
        self.f0 = float(np.median(fy))
        self.ratio = float(np.median(data["intrinsics"][:, 0] / fy))
        self.per_window_focal, self.disparity, self.depth_knots = per_window_focal, disparity, int(depth_knots)
        self.n_sim = 7 * (self.K - 1)
        self.n_focal = self.K if per_window_focal else 1
        self.n_disp = self.K - 1 if disparity else 0
        self.size = self.n_sim + self.n_focal + self.n_disp + self.depth_knots
        if self.depth_knots:
            if self.depth_knots < 2:
                raise ValueError("--depth-knots needs at least 2 knots")
            knots = np.linspace(0, self.n - 1, self.depth_knots)
            self.knot_frames = knots
            self.Kmat = np.zeros((self.n, self.depth_knots))
            for t in range(self.n):
                k = min(int(np.searchsorted(knots, t, side="right")) - 1, self.depth_knots - 2)
                w = (t - knots[k]) / (knots[k + 1] - knots[k])
                self.Kmat[t, k], self.Kmat[t, k + 1] = 1 - w, w

    def split(self, x):
        a = self.n_sim
        b = a + self.n_focal
        c = b + self.n_disp
        p = np.zeros((self.K, 7))
        p[1:] = x[:a].reshape(self.K - 1, 7)
        disp = np.zeros(self.K)
        disp[1:] = x[b:c] if self.n_disp else 0.0
        return p, x[a:b], disp, x[c:]

    def unpack(self, x):
        p, f, disp, knots = self.split(x)
        blended = self.W @ p
        log_s, rot, trans = blended[:, 0], blended[:, 1:4], blended[:, 4:7] * self.unit
        log_f = (self.W @ f) if self.per_window_focal else np.full(self.n, f[0])
        return np.exp(log_s), rotvec_to_matrix(rot), trans, self.f0 * np.exp(log_f)

    def depth_terms(self, x):
        """Per frame: depth-only log scale g and inverse-depth shift beta (in 1 / depth unit)."""
        _, _, disp, knots = self.split(x)
        g = self.Kmat @ knots if self.depth_knots else np.zeros(self.n)
        beta = (self.W @ disp) / self.unit
        return g, beta

    @staticmethod
    def apply_depth(z, g, beta):
        return np.exp(g) * z / np.maximum(1.0 + beta * z, 0.2)

    def move(self, s, R, t, points):
        """The per-frame correction applied to one point per frame: s R (P - pivot) + pivot + t."""
        return s[:, None] * np.einsum("nij,nj->ni", R, points - self.pivot) + self.pivot + t

    def frames(self, x, poses):
        """Per frame: A = s R Rc (camera->world incl. scale), m = the corrected camera centre, and the focal."""
        s, R, t, f = self.unpack(x)
        A = s[:, None, None] * (R @ poses[:, :3, :3])
        m = self.move(s, R, t, poses[:, :3, 3])
        return A, m, f, (s, R, t)

    def prior(self, x):
        """Weak prior on the depth knots (they overlap with the window scales)."""
        return self.split(x)[3] / 0.1 if self.depth_knots else np.zeros(0)

    def window_table(self, x):
        p, f, disp, _ = self.split(x)
        return [{"window": k, "scale": float(math.exp(p[k, 0])),
                 "rotationDeg": float(math.degrees(np.linalg.norm(p[k, 1:4]))),
                 "translation": (p[k, 4:7] * self.unit).round(5).tolist(),
                 "pivot": self.pivots[k].round(5).tolist(),
                 "focal": float(self.f0 * math.exp(f[k] if self.per_window_focal else f[0])),
                 "inverseDepthShift": float(disp[k])} for k in range(self.K)]

    def knot_table(self, x):
        if not self.depth_knots:
            return None
        return [{"frame": float(t), "depthScale": float(math.exp(v))} for t, v in zip(self.knot_frames, self.split(x)[3])]


def sample_points(data, frames, per_frame, rng):
    """Static, edge-free pixels of the sampled frames: pixel offsets from the principal point and depth."""
    import cv2
    out = {"frame": [], "a": [], "b": [], "z": []}
    for j in frames:
        mask = cv2.erode(dr.static_mask(data, j).astype(np.uint8), np.ones((5, 5), np.uint8)).astype(bool)
        ys, xs = np.nonzero(mask[2:-2:3, 2:-2:3])
        ys, xs = ys * 3 + 2, xs * 3 + 2
        if len(ys) > per_frame:
            keep = rng.choice(len(ys), per_frame, replace=False)
            ys, xs = ys[keep], xs[keep]
        cx, cy = data["intrinsics"][j, 2:]
        out["frame"].append(np.full(len(ys), j))
        out["a"].append(xs + 0.5 - cx)
        out["b"].append(ys + 0.5 - cy)
        out["z"].append(data["depths"][j][ys, xs].astype(np.float64))
    return {k: np.concatenate(v) for k, v in out.items()}


class Residuals:
    def __init__(self, data, model, points, frames):
        import cv2
        self.data, self.model, self.points = data, model, points
        self.frames = np.asarray(frames)
        self.slot = {int(f): k for k, f in enumerate(frames)}
        H, W = data["depths"].shape[1:]
        self.H, self.W = H, W
        logs, valid = [], []
        for i in frames:
            ok = cv2.erode(dr.static_mask(data, i).astype(np.uint8), np.ones((3, 3), np.uint8)).astype(bool)
            d = data["depths"][i].astype(np.float64)
            logs.append(np.where(ok, np.log(np.maximum(d, 1e-9)), np.nan))
            valid.append(ok)
        self.logd = np.stack(logs)
        self.valid = np.stack(valid)
        self.poses = data["poses"]
        self.cxcy = data["intrinsics"][:, 2:]
        P = len(points["z"])
        point, other = np.meshgrid(np.arange(P), np.arange(len(frames)), indexing="ij")
        keep = self.frames[other] != points["frame"][point]
        self.pairs = (point[keep], other[keep])

    def evaluate(self, x, pairs):
        point, other = pairs
        p, m = self.points, self.model
        A, mm, f, _ = m.frames(x, self.poses)
        j, i = p["frame"][point], self.frames[other]
        fj, fi = f[j], f[i]
        g, beta = m.depth_terms(x)
        z0 = m.apply_depth(p["z"][point], g[j], beta[j])
        X = np.stack([p["a"][point] * z0 / (fj * m.ratio), p["b"][point] * z0 / fj, z0], axis=1)
        world = np.einsum("nij,nj->ni", A[j], X) + mm[j]
        Ainv = np.linalg.inv(A)
        Xi = np.einsum("nij,nj->ni", Ainv[i], world - mm[i])
        z = Xi[:, 2]
        front = z > 1e-6
        zs = np.where(front, z, 1.0)
        u = fi * m.ratio * Xi[:, 0] / zs + self.cxcy[i, 0] - 0.5
        v = fi * Xi[:, 1] / zs + self.cxcy[i, 1] - 0.5
        inside = front & (u >= 0) & (u <= self.W - 1.001) & (v >= 0) & (v <= self.H - 1.001)
        u, v = np.clip(u, 0, self.W - 1.001), np.clip(v, 0, self.H - 1.001)
        x0, y0 = np.floor(u).astype(np.int64), np.floor(v).astype(np.int64)
        du, dv = u - x0, v - y0
        flat = self.logd.reshape(len(self.frames), -1)
        base = y0 * self.W + x0
        vals = (flat[other, base] * (1 - du) * (1 - dv) + flat[other, base + 1] * du * (1 - dv)
                + flat[other, base + self.W] * (1 - du) * dv + flat[other, base + self.W + 1] * du * dv)
        if m.disparity or m.depth_knots:
            vals = vals + g[i] - np.log(np.maximum(1.0 + beta[i] * np.exp(vals), 0.2))
        r = np.log(zs) - vals
        ok = inside & np.isfinite(r)
        return np.where(ok, r, 0.0), ok

    def select(self, x, low, high, limit, rng):
        r, ok = self.evaluate(x, self.pairs)
        keep = ok & (r > low) & (r < high)
        idx = np.flatnonzero(keep)
        if len(idx) > limit:
            idx = np.sort(rng.choice(idx, limit, replace=False))
        return (self.pairs[0][idx], self.pairs[1][idx]), r[keep]


def acceleration(m, frames):
    """Second derivative of a path sampled at (possibly unevenly spaced) frames, per frame of time squared."""
    t = np.asarray(frames, float)
    v1 = (m[1:-1] - m[:-2]) / (t[1:-1] - t[:-2])[:, None]
    v2 = (m[2:] - m[1:-1]) / (t[2:] - t[1:-1])[:, None]
    return 2 * (v2 - v1) / (t[2:] - t[:-2])[:, None]


def smoother(frames, sigma=4.0):
    """Row-normalised Gaussian weights over (unevenly spaced) frames: the path with Pi3X's frame-to-frame jitter
    filtered out, so what is left of its acceleration is motion on the scale of an overlap (a speed bump)."""
    t = np.asarray(frames, float)
    G = np.exp(-0.5 * ((t[:, None] - t[None, :]) / sigma) ** 2)
    return G / G.sum(axis=1, keepdims=True)


def fit(data, model, *, sample_stride=6, per_frame=250, limit=400000, rounds=3, seed=0, smoothness=1.0, log=print):
    from scipy.optimize import least_squares
    rng = np.random.default_rng(seed)
    frames = list(range(0, data["n"], sample_stride))
    if frames[-1] != data["n"] - 1:
        frames.append(data["n"] - 1)
    points = sample_points(data, frames, per_frame, rng)
    res = Residuals(data, model, points, frames)
    x = np.zeros(model.size)
    # Depth agreement alone cannot see a window sliding along a plane (floor, facade): every depth stays the same.
    # The real camera moves smoothly, so the corrected camera path's acceleration is a (robust) second term. It is
    # measured on the path smoothed over ~4 frames: raw, Pi3X's frame-to-frame jitter dominates it and a correction
    # that makes the camera speed up through an overlap (17 frames) goes unseen (stable_v3, smoothness 1-30 made no
    # difference). Weight: ~10% of the depth term for a typical acceleration of the original smoothed path.
    centres = data["poses"][:, :3, 3] / model.unit
    # Repeated source frames have no motion and the next frame carries two: acceleration is taken between distinct
    # frames only, else the repeats would set the scale and fight the term.
    distinct = [i for i in range(data["n"]) if i not in dr.duplicate_frames(data)]
    G = smoother(distinct)
    times = G @ np.asarray(distinct, float)          # smoothed times too: a straight, steady path stays exactly
    acc0 = np.linalg.norm(acceleration(G @ centres[distinct], times), axis=1)   # unaccelerated, ends included
    acc_scale = max(float(np.median(acc0)), 1e-4)
    history = []
    bands = [(-0.40, 0.30)] + [(-0.12, 0.12)] * (rounds - 1)
    for k, (low, high) in enumerate(bands):
        pairs, before = res.select(x, low, high, limit, rng)
        t0 = time.time()
        weight = smoothness * 0.02 / acc_scale * math.sqrt(len(pairs[0]) / (10.0 * 3 * (len(distinct) - 2)))

        def total(y):
            depth_r = res.evaluate(y, pairs)[0]
            m = model.frames(y, data["poses"])[1] / model.unit
            prior_w = 0.02 * math.sqrt(len(pairs[0]) / (100.0 * max(model.depth_knots, 1)))
            return np.concatenate([depth_r, weight * acceleration(G @ m[distinct], times).ravel(),
                                   prior_w * model.prior(y)])

        result = least_squares(total, x, loss="soft_l1", f_scale=0.02, x_scale="jac",
                               method="trf", max_nfev=80, xtol=1e-7, ftol=1e-8)
        x = result.x
        after, _ = res.evaluate(x, pairs)
        history.append({"round": k + 1, "band": [low, high], "residuals": int(len(pairs[0])),
                        "medianAbsLogBefore": float(np.median(np.abs(before))),
                        "medianAbsLogAfter": float(np.median(np.abs(after))), "evaluations": int(result.nfev),
                        "seconds": round(time.time() - t0, 1)})
        log(f"round {k + 1}: {len(pairs[0])} residuals, median |log dz| {history[-1]['medianAbsLogBefore']:.4f} -> "
            f"{history[-1]['medianAbsLogAfter']:.4f} ({result.nfev} evaluations, {history[-1]['seconds']} s)")
    # held-out check on all pairs in the final band, before vs after
    pairs0, r0 = res.select(np.zeros(model.size), -0.3, 0.3, 10 ** 9, rng)
    pairs1, r1 = res.select(x, -0.3, 0.3, 10 ** 9, rng)
    check = {"identity": {"pairs": int(len(r0)), "agree": float(np.mean(np.abs(r0) <= math.log1p(AGREE))),
                          "breakdown": breakdown(res, pairs0, r0, model)},
             "aligned": {"pairs": int(len(r1)), "agree": float(np.mean(np.abs(r1) <= math.log1p(AGREE))),
                         "breakdown": breakdown(res, pairs1, r1, model)}}
    return x, history, check


def breakdown(res, pairs, r, model):
    """Where the remaining disagreement lives: log(projected z / measured z), signed median and median absolute value,
    by the source point's depth (error growing with depth: near and far scale differently -> --depth-disparity), by
    the source frame (error varying inside a window: depth scale drifting over time -> --depth-knots) and by the
    frame gap. Signs partly cancel because every pair is seen in both directions; the absolute values do not."""
    point, other = pairs
    z = res.points["z"][point]
    j, i = res.points["frame"][point], res.frames[other]
    out = {}
    edges = np.quantile(z, [0, 0.2, 0.4, 0.6, 0.8, 1.0])
    bins = [(z >= edges[k]) & (z <= edges[k + 1]) for k in range(5)]
    out["bySourceDepth"] = [{"depth": [round(float(edges[k]), 3), round(float(edges[k + 1]), 3)],
                             "signedMedian": float(np.median(r[b])), "medianAbs": float(np.median(np.abs(r[b])))}
                            for k, b in enumerate(bins)]
    out["bySourceFrame"] = {str(int(f)): {"signedMedian": float(np.median(r[j == f])),
                                          "medianAbs": float(np.median(np.abs(r[j == f])))}
                            for f in np.unique(j) if (j == f).sum() >= 50}
    gap = np.abs(i - j)
    out["byGap"] = {name: float(np.median(np.abs(r[(gap >= lo) & (gap <= hi)])))
                    for name, lo, hi in (("0-24", 0, 24), ("25-72", 25, 72), ("73-144", 73, 144), ("145+", 145, 10 ** 6))
                    if ((gap >= lo) & (gap <= hi)).sum() >= 50}
    return out


def corrected(data, model, x):
    """The corrected reconstruction as a data dict diagnose_reconstruction understands."""
    A, m, f, (s, R, t) = model.frames(x, data["poses"])
    poses = np.repeat(np.eye(4)[None], data["n"], axis=0)
    poses[:, :3, :3] = R @ data["poses"][:, :3, :3]
    poses[:, :3, 3] = m
    intrinsics = data["intrinsics"].copy()
    intrinsics[:, 0], intrinsics[:, 1] = f * model.ratio, f
    g, beta = model.depth_terms(x)
    depths = data["depths"].copy()
    for i in range(data["n"]):
        scale = (np.isfinite(depths[i]) & (depths[i] > 0)) & ~data["sky"][i]
        z = depths[i][scale].astype(np.float64)
        depths[i][scale] = (s[i] * model.apply_depth(z, g[i], beta[i])).astype(np.float32)
    out = dict(data)
    out.update(poses=poses, intrinsics=intrinsics, depths=depths, scale=s, R=R, t=t,
               move=lambda points: model.move(s, R, t, points))
    targets = data["target_poses"].copy()
    targets[:, :3, :3] = R @ targets[:, :3, :3]
    targets[:, :3, 3] = model.move(s, R, t, targets[:, :3, 3])
    out["target_poses"] = targets
    return out


AVERAGE = 0.08    # views whose measured surface is within 8% of a map point's depth are averaged into it


def build_map(data, *, map_stride=3, verify_stride=6, max_points=750000, voxel=None, refine=True, log=print):
    n = data["n"]
    pts, cols, origin = [], [], []
    for i in list(range(0, n, map_stride)) + ([n - 1] if (n - 1) % map_stride else []):
        world, ys, xs = dr.frame_points(data, i, step=2, with_pixels=True)
        pts.append(world)
        origin.append(np.full(len(world), i, np.int32))
        cols.append(data["video"][i][ys, xs] if data["video"] is not None else np.full((len(world), 3), 180, np.uint8))
    pts, cols, origin = np.concatenate(pts), np.concatenate(cols), np.concatenate(origin)
    log(f"map: {len(pts)} candidates from {len(np.unique(origin))} frames")
    agree = np.zeros(len(pts), np.int32)
    conflict = np.zeros(len(pts), np.int32)
    # Averaging. Each frame's depth is a noisy measurement (~1% near, ~3% at 30-100 m on stable_v3); a point seen by
    # several frames gets the mean of them: every verifying frame whose measured surface lies within 8% of the point
    # pulls it along that frame's own ray onto the surface it measured, and the point moves to the mean of its own
    # position and those pulled copies. Independent noise falls about with the square root of the views.
    shift = np.zeros_like(pts) if refine else None
    views = np.zeros(len(pts), np.int32)
    H, W = data["depths"].shape[1:]
    verify = list(range(0, n, verify_stride)) + ([n - 1] if (n - 1) % verify_stride else [])
    for v in verify:
        mask = dr.static_mask(data, v)
        depth = data["depths"][v]
        for lo in range(0, len(pts), 1_000_000):
            sl = slice(lo, lo + 1_000_000)
            u, w, z, inside = dr.project(pts[sl], data["poses"][v], data["intrinsics"][v], H, W)
            idx = np.flatnonzero(inside & (origin[sl] != v))
            idx = idx[mask[w[idx], u[idx]]]
            measured = depth[w[idx], u[idx]]
            rel = (z[idx] - measured) / measured
            agree[lo + idx[np.abs(rel) <= AGREE]] += 1
            conflict[lo + idx[rel < -FRONT]] += 1
            if refine:
                near = np.abs(rel) <= AVERAGE
                sel = idx[near]
                ray = pts[sl][sel] - data["poses"][v][:3, 3]
                shift[lo + sel] += (measured[near] / z[sel] - 1.0)[:, None] * ray
                views[lo + sel] += 1
    rejected = (conflict >= 2) & (conflict >= 0.25 * agree)
    keep = ~rejected
    report = {"candidates": int(len(pts)), "candidate_frames": int(len(np.unique(origin))),
              "verification_frames": len(verify), "rejected_free_space": int(rejected.sum()),
              "seen_once_kept": int((keep & (agree == 0)).sum())}
    if refine:
        moved = shift / (views + 1)[:, None]
        report_shift = np.linalg.norm(moved, axis=1)
        pts = pts + moved
    pts, cols, origin, agree, conflict = pts[keep], cols[keep], origin[keep], agree[keep], conflict[keep]
    views = views[keep]
    voxel = float(voxel or 0.002 * np.median(data["depths"][data["depths"] > 0]))
    keys = np.floor(pts / voxel).astype(np.int64)
    order = np.lexsort((origin, -agree, keys[:, 2], keys[:, 1], keys[:, 0]))
    k = keys[order]
    first = np.r_[True, np.any(k[1:] != k[:-1], axis=1)]
    if refine:
        # one point per voxel: the mean of every (averaged) observation that falls in it
        group = np.cumsum(first) - 1
        sums = np.zeros((int(group[-1]) + 1, 3))
        np.add.at(sums, group, pts[order])
        counts = np.bincount(group).astype(float)
        pts = pts.copy()
        pts[order[first]] = sums / counts[:, None]
    chosen = np.sort(order[first])
    unique = len(chosen)
    if unique > max_points:
        # Even thinning at his voxel size (his map: the same). Growing the voxel instead was tried: with leftover
        # depth layers the count falls slowly and the map ends up coarse (7x his voxel on stable_v3).
        chosen = chosen[np.random.default_rng(0).choice(unique, max_points, replace=False)]
        chosen.sort()
    confidence = ((agree[chosen] + 1) / (agree[chosen] + conflict[chosen] + 1)).astype(np.float32)
    report.update({"points": int(len(chosen)), "maximum_points": int(max_points), "voxel_size_world": voxel,
                   "unique_voxels_before_cap": int(unique),
                   "median_agreeing_views": float(np.median(agree[chosen])),
                   "averaging": ({"tolerance": AVERAGE, "median_views_averaged": float(np.median(views[chosen])),
                                  "share_averaged": float(np.mean(views[chosen] > 0)),
                                  "median_shift_world": float(np.median(report_shift[keep]))} if refine else None),
                   "max_relative_depth_gradient": 0.08, "foreground_exclusion_dilation_pixels": 8,
                   "depth_agreement_relative_tolerance": AGREE, "free_space_rejection_relative_tolerance": FRONT,
                   "rejection_rule": "conflicts >= max(2, 0.25 * agreements) over all verification frames",
                   "cap_policy": "even random thinning at the voxel size (seed 0)",
                   "coordinate_convention": "OpenCV world; renderer bridge flips world x,y once",
                   "dynamic_policy": "never retained in shared static map; current source-frame points only",
                   "unseen_policy": "occluded, person and depth-edge pixels are neutral; singly observed points kept",
                   "fusion_kind": ("tfc global-align-v1: all-frame verification; " +
                                   ("each point averaged over the views that measure its surface, voxel mean"
                                    if refine else "best-supported point per voxel"))})
    log(f"map: {report['rejected_free_space']} rejected by free-space conflicts, {unique} voxels -> {len(chosen)} points "
        f"(voxel {voxel:.5f})")
    return {"points": pts[chosen].astype(np.float32), "colors": cols[chosen].astype(np.uint8),
            "confidence": confidence, "origin_frame": origin[chosen].astype(np.int32)}, report


# --------------------------------------------------------------------------- writing

def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_depth(template: Path, out: Path, depth: np.ndarray):
    """Same format and header as the source depth file."""
    if template.suffix == ".npy":
        np.save(out, depth.astype(np.load(template, mmap_mode="r").dtype))
        return
    try:
        import OpenEXR
        source = OpenEXR.InputFile(str(template))
        header = source.header()
        source.close()
        channels = header["channels"]
        data = {}
        for name, channel in channels.items():
            half = "HALF" in str(channel.type)
            data[name] = depth.astype(np.float16 if half else np.float32).tobytes()
        target = OpenEXR.OutputFile(str(out), header)
        target.writePixels(data)
        target.close()
    except ImportError:
        os.environ.setdefault("OPENCV_IO_ENABLE_OPENEXR", "1")
        import cv2
        if not cv2.imwrite(str(out), depth.astype(np.float32)):
            raise ValueError(f"cannot write {out} (install OpenEXR or an OpenCV build with EXR support)")


def save_cameras(path: Path, poses, intrinsics):
    np.savez(path, cam_c2w=poses.astype(np.float32), intrinsics=intrinsics.astype(np.float32))


def write_output(prepared: Path, out: Path, data, fixed, static_map, map_report, report):
    recon = out / "global_reconstruction"
    (recon / "depths").mkdir(parents=True)
    for name in ("dynamic_mask", "sky_mask"):
        if (data["recon"] / name).is_dir():
            shutil.copytree(data["recon"] / name, recon / name)
    for name in ("video.mp4", "clips.json"):
        if (data["recon"] / name).is_file():
            shutil.copy2(data["recon"] / name, recon / name)
    for i, template in enumerate(data["depth_files"]):
        write_depth(template, recon / "depths" / template.name, fixed["depths"][i])
    save_cameras(recon / "cameras.npz", fixed["poses"], fixed["intrinsics"])
    np.savez(out / "static_map.npz", **static_map)
    save_cameras(out / "cameras_global.npz", fixed["target_poses"], data["target_k"])

    manifest = json.loads((prepared / "manifest.json").read_text())
    for key in ("subject_centers_world", "subject_centers_raw_world"):
        if isinstance(manifest.get(key), list) and len(manifest[key]) == data["n"]:
            c = np.asarray(manifest[key], float)
            manifest[key] = fixed["move"](c).tolist()
    for entry in manifest.get("windows", []):
        idx = np.asarray(entry["frame_indices"])
        folder = out / "windows" / f"window_{entry['index']:03d}"
        folder.mkdir(parents=True, exist_ok=True)
        save_cameras(folder / "cameras_tgt.npz", fixed["target_poses"][idx], data["target_k"][idx])
        entry.update(camera_path=str(folder / "cameras_tgt.npz"), camera_sha256=sha256(folder / "cameras_tgt.npz"),
                     render_dir=str(folder / "render_384p"))
    manifest.update({
        "global_reconstruction": str(recon),
        "global_reconstruction_sha256": {str(p.relative_to(recon)): sha256(p) for p in sorted(recon.rglob("*")) if p.is_file()},
        "global_camera": str(out / "cameras_global.npz"), "global_camera_sha256": sha256(out / "cameras_global.npz"),
        "static_map": str(out / "static_map.npz"), "static_map_sha256": sha256(out / "static_map.npz"),
        "static_map_report": map_report, "global_alignment": report,
        "derived_from": {"manifest": str((prepared / "manifest.json").resolve()),
                         "manifest_sha256": sha256(prepared / "manifest.json"), "tool": "tfc global_align v1"}})
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n")


def duplicate_report(data, fixed):
    if data["video"] is None:
        return None
    v = data["video"].astype(np.float32)
    diff = np.abs(v[1:] - v[:-1]).mean(axis=(1, 2, 3))
    dup = np.flatnonzero(diff < 0.5) + 1
    def steps(poses):
        return np.linalg.norm(np.diff(poses[:, :3, 3], axis=0), axis=1)
    before, after = steps(data["poses"]), steps(fixed["poses"])
    return {"frames": dup.tolist(), "count": int(len(dup)),
            "cameraStepAtDuplicatesMedian": float(np.median(before[dup - 1])) if len(dup) else None,
            "cameraStepMedian": float(np.median(before)),
            "cameraStepAtDuplicatesMedianAligned": float(np.median(after[dup - 1])) if len(dup) else None,
            "note": "a duplicated frame should not move the camera; its step is Pi3X's frame-to-frame jitter"}


def run(prepared: Path, out: Path, *, per_window_focal=False, disparity=True, smoothness=10.0, refine=True,
        fit_cameras=True, depth_knots=0, sample_stride=6, per_frame=250, map_stride=3,
        verify_stride=6, max_points=750000, diagnose=True, overwrite=False, log=print):
    prepared, out = prepared.resolve(), out.resolve()
    if out == prepared or prepared in out.parents or out in prepared.parents:
        raise ValueError("--output-dir must be outside the prepared folder")
    if out.exists():
        if not overwrite:
            raise ValueError(f"{out} exists (pass --overwrite to replace it)")
        if not (out / "alignment_report.json").is_file() and any(out.iterdir()):
            raise ValueError(f"{out} is not an earlier global_align output; refusing to replace it")
        shutil.rmtree(out)
    data = dr.load_prepared(prepared)
    if data["video"] is None:
        raise ValueError("global_reconstruction/video.mp4 is missing or has the wrong frame count")
    log(f"{data['n']} frames, {len(data['windows'])} windows; focal {data['intrinsics'][:, 1].min():.1f}-"
        f"{data['intrinsics'][:, 1].max():.1f} px")
    model = Model(data, per_window_focal, disparity, depth_knots)
    if fit_cameras:
        x, history, check = fit(data, model, sample_stride=sample_stride, per_frame=per_frame, smoothness=smoothness,
                                log=log)
    else:
        if np.ptp(data["intrinsics"][:, 1]) > 1e-3 * model.f0:
            raise ValueError("--no-fit is for an already aligned folder (one focal length); this one has several")
        x = np.zeros(model.size)
        history, check = [], {"identity": {"agree": float("nan")}, "aligned": {"agree": float("nan")}, "noFit": True}
    fixed = corrected(data, model, x)
    log(f"agreement over all sampled pairs: {100 * check['identity']['agree']:.0f}% -> {100 * check['aligned']['agree']:.0f}%")
    voxel = (data["manifest"].get("static_map_report") or {}).get("voxel_size_world")
    static_map, map_report = build_map(fixed, map_stride=map_stride, verify_stride=verify_stride,
                                       max_points=max_points, voxel=voxel, refine=refine, log=log)
    report = {"kind": "tfc-global-align-v1", "prepared": str(prepared), "frames": data["n"],
              "lens": "per-window" if per_window_focal else "one focal length for the clip",
              "focalBefore": {"min": float(data["intrinsics"][:, 1].min()), "max": float(data["intrinsics"][:, 1].max()),
                              "median": model.f0},
              "depthModel": {"inverseDepthShiftPerWindow": disparity, "depthKnots": depth_knots},
              "windows": model.window_table(x), "depthKnots": model.knot_table(x), "rounds": history, "sampledPairAgreement": check,
              "duplicates": duplicate_report(data, fixed), "settings": {
                  "smoothness": smoothness, "averageViews": refine, "sampleStride": sample_stride, "pointsPerFrame": per_frame, "mapStride": map_stride,
                  "verifyStride": verify_stride, "maxPoints": max_points}}
    out.mkdir(parents=True)
    write_output(prepared, out, data, fixed, static_map, map_report, report)
    (out / "alignment_report.json").write_text(json.dumps(report, indent=1) + "\n")
    log("windows (scale, rotation, focal): " + ", ".join(
        f"{w['window']}: x{w['scale']:.3f} {w['rotationDeg']:.2f}deg {w['focal']:.0f}px" for w in report["windows"]))
    if diagnose:
        diag = dr.run(out, out / "diagnostics")
        dr.print_summary(diag)
    return report


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--prepared", type=Path, required=True)
    ap.add_argument("--output-dir", type=Path, required=True)
    ap.add_argument("--per-window-focal", action="store_true", help="one focal length per window instead of one per clip")
    ap.add_argument("--depth-disparity", action=argparse.BooleanOptionalAction, default=True,
                    help="fit a per-window inverse-depth shift (near and far geometry rescale differently); on by "
                         "default (stable_v3: +3-4 points of agreement inside windows), --no-depth-disparity to skip")
    ap.add_argument("--depth-knots", type=int, default=0,
                    help="also fit a depth-only scale at N knots over time (e.g. 41 = every 6 frames); 0 = off")
    ap.add_argument("--smoothness", type=float, default=10.0,
                    help="multiplier on the camera-path smoothness weight (acceleration of the path smoothed over ~4 "
                         "frames; default 10, chosen on stable_v3: joins <= x1.49 speed bump vs x1.82 before, near agreement for "
                         "frames 6+ s apart 72%% vs 76%% at 1 and 56%% before; 1 = ~10%% of the depth term)")
    ap.add_argument("--no-fit", action="store_true",
                    help="skip the alignment and only rebuild the static map (for an already aligned folder)")
    ap.add_argument("--no-average", action="store_true",
                    help="keep each voxel's single best observation instead of averaging the views of each point")
    ap.add_argument("--sample-stride", type=int, default=6, help="frames used by the fit (default every 6th)")
    ap.add_argument("--points-per-frame", type=int, default=250)
    ap.add_argument("--map-stride", type=int, default=3, help="frames contributing map points (default every 3rd)")
    ap.add_argument("--verify-stride", type=int, default=6, help="frames that verify map points (default every 6th)")
    ap.add_argument("--max-points", type=int, default=750000)
    ap.add_argument("--no-diagnose", action="store_true")
    ap.add_argument("--overwrite", action="store_true", help="replace an earlier global_align output in --output-dir")
    args = ap.parse_args(argv)
    os.environ.setdefault("OMP_NUM_THREADS", "8")
    try:
        import scipy  # noqa: F401
    except ImportError:
        print("Error: scipy is required (it is in the Vista4D venv)", file=sys.stderr)
        return 2
    try:
        run(args.prepared, args.output_dir, per_window_focal=args.per_window_focal, disparity=args.depth_disparity,
            depth_knots=args.depth_knots, smoothness=args.smoothness, refine=not args.no_average,
            fit_cameras=not args.no_fit,
            sample_stride=args.sample_stride,
            per_frame=args.points_per_frame, map_stride=args.map_stride, verify_stride=args.verify_stride,
            max_points=args.max_points, diagnose=not args.no_diagnose, overwrite=args.overwrite)
    except (OSError, ValueError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    print(f"\nwrote {args.output_dir}: manifest.json, global_reconstruction/, static_map.npz, alignment_report.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
