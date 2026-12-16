#!/usr/bin/env python3
"""Rebuild a long-video reconstruction from its RAW Pi3X windows: correct every window first, then blend.

    python3 scripts/longvideo/merge_windows.py --prepared <run>/preprocessed \\
        --output-dir /media/external20/arian_fathi/work/longvideo/merged/<name>

CPU only. Reads the prepared folder (its manifest lists the raw windows, frames, masks and video) and the raw windows
(<run>/raw/window_*/recon_and_seg); writes a prepared folder of the same layout to --output-dir, then the static map
and the diagnostics. Nothing of Morteza's is modified.

Why. global_align.py corrects the finished merge, where the 17 overlap frames are already a blend of two windows that
disagreed: no correction of the blend can make them consistent with both sides, which left speed bumps at the joins.
Here every window is still its own reconstruction:

  1. Each window gets one Sim(3) correction about its own middle camera (window 0 fixed), the clip one focal length,
     each window an inverse-depth shift (as global_align.py, same Model and residuals).
  2. Fitted on (a) depth agreement between sampled frames of ALL windows, so windows far apart constrain each other,
     and (b) the overlap frames, which each neighbouring pair reconstructed TWICE: there the two corrected estimates of
     the same frame must agree in camera position and rotation (and, through (a), pixel for pixel in depth).
  3. Only then are neighbours blended through the overlap exactly as his merge does (smootherstep weights, log depth,
     slerp rotation, linear position), so the hand-off mixes two estimates that already agree.
  4. Optional parts of his pipeline, from his tools folder (--tools-dir, read only): the foreground temporal depth
     filter, the subject centres and his orbit (make_orbit, same degrees and direction as his manifest). Without them
     the orbit is replaced by the source cameras and the report says so.
  5. Repeated source frames (identical images) get one shared geometry, the mean of their estimates, and the person's
     distance is steadied over time (local straight-line fit, at most 6% change, person pixels only): on stable_v3 the
     man jumped 15-25 px sideways on every repeated frame late in the 90-degree orbit, where a depth difference is a
     sideways move. --no-repeat-fix turns the first off; the distance smoothing is OFF by default (--person-smoothing:
     it assumes one person walking steadily, and changed stable_v3 by at most 0.6%). That alone did not remove the jumps (stable_v3,
     19 jumps > 8 px either way): the person still advanced in two-frame steps while the orbit camera follows his
     smoothed centre. So a repeated frame's people are also placed on the straight line between their two real
     positions (its source camera moved accordingly; the static map uses the unmoved cameras): 27 -> 6 jumps > 8 px.
     With several people this is done only when they all move alike; otherwise the frame is left as is and reported.
     --no-repeat-interpolation.
  6. Static map with view averaging (global_align.build_map) and the diagnostics.
"""
from __future__ import annotations

import argparse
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
sys.path.insert(0, str(HERE.parent / "scene"))
import diagnose_reconstruction as dr  # noqa: E402
import global_align as ga  # noqa: E402
from pi3_scene import read_depth, read_masks  # noqa: E402


# --------------------------------------------------------------------------- loading

def load_windows(prepared: Path, raw_root: Path | None = None):
    """The raw windows as one 'virtual' clip: every (window, local frame) is its own frame, windows are disjoint."""
    manifest = json.loads((prepared / "manifest.json").read_text())
    entries = manifest.get("windows") or []
    if len(entries) < 2:
        raise ValueError("the manifest lists fewer than two windows")
    poses, intrinsics, depths, dynamic, sky, frame_of, window_of, groups = [], [], [], [], [], [], [], []
    templates = None
    for k, entry in enumerate(entries):
        recon = Path(entry.get("reconstruction") or "")
        if raw_root is not None or not recon.is_dir():
            recon = (raw_root or prepared.parent / "raw") / f"window_{entry['index']:03d}" / "recon_and_seg"
        if not (recon / "cameras.npz").is_file():
            raise ValueError(f"window {entry['index']}: no cameras.npz in {recon}")
        with np.load(recon / "cameras.npz") as data:
            if "cam_c2w" not in data or "intrinsics" not in data:
                raise ValueError(f"{recon}/cameras.npz has {data.files}, expected cam_c2w and intrinsics")
            c2w, k_ = data["cam_c2w"].astype(np.float64), data["intrinsics"].astype(np.float64)
        frames = list(dict.fromkeys(int(f) for f in entry["frame_indices"]))        # padding repeats dropped
        count = len(frames)
        files = sorted((recon / "depths").glob("*.exr")) or sorted((recon / "depths").glob("*.npy"))
        if len(files) < count or len(c2w) < count:
            raise ValueError(f"window {entry['index']}: {len(files)} depths, {len(c2w)} cameras for {count} frames")
        group = list(range(len(frame_of), len(frame_of) + count))
        groups.append(group)
        poses.append(c2w[:count])
        intrinsics.append(k_[:count])
        depths.append(np.stack([read_depth(f) for f in files[:count]]))
        n_all = len(c2w)
        dynamic.append(read_masks(recon / "dynamic_mask", n_all)[:count])
        sky.append(read_masks(recon / "sky_mask", n_all)[:count] if (recon / "sky_mask").is_dir()
                   else np.zeros_like(dynamic[-1]))
        frame_of += frames
        window_of += [k] * count
    data = {"n": len(frame_of), "windows": groups, "poses": np.concatenate(poses), "intrinsics": np.concatenate(intrinsics),
            "depths": np.concatenate(depths), "dynamic": np.concatenate(dynamic), "sky": np.concatenate(sky),
            "video": None, "frame_of": np.asarray(frame_of), "window_of": np.asarray(window_of), "manifest": manifest}
    return data


def overlap_pairs(data):
    """(virtual a, virtual b): the same source frame reconstructed by windows k-1 and k."""
    a, b = [], []
    first = {}
    for v, (f, k) in enumerate(zip(data["frame_of"], data["window_of"])):
        if f in first and data["window_of"][first[f]] == k - 1:
            a.append(first[f])
            b.append(v)
        first.setdefault(f, v)
    return np.asarray(a, int), np.asarray(b, int)


# --------------------------------------------------------------------------- fit

def rotation_log(M):
    """Rotation vectors of a stack of rotation matrices (small and large angles)."""
    cos = np.clip((np.trace(M, axis1=1, axis2=2) - 1) / 2, -1, 1)
    theta = np.arccos(cos)
    v = np.stack([M[:, 2, 1] - M[:, 1, 2], M[:, 0, 2] - M[:, 2, 0], M[:, 1, 0] - M[:, 0, 1]], axis=1)
    scale = np.where(theta > 1e-6, theta / (2 * np.sin(np.maximum(theta, 1e-6))), 0.5)
    return v * scale[:, None]


def initial_guess(data, model):
    """Start from HIS per-window alignment (manifest 'alignment': P_global = s R P_raw + t for each raw window).

    Every raw window is its own Pi3X run in its own world (its first camera at the origin), so their worlds are
    metres and degrees apart; started from no correction, the fit falls into a wrong minimum where windows overlap
    nowhere (stable_v3, first run: overlap copies still 0.7 units apart). His chained alignment is close; the fit
    refines it. Window 0 is the gauge: everything is expressed relative to his transform of window 0."""
    entries = {int(a.get("index", k)): a for k, a in enumerate(data["manifest"].get("alignment") or [])}
    if len(entries) < model.K:
        raise ValueError(f"the manifest has {len(entries)} alignment entries for {model.K} windows; the raw windows "
                         "need his per-window alignment as a starting point")

    def sim3(k):
        a = entries[k]
        return float(a["scale"]), np.asarray(a["rotation"], float), np.asarray(a["translation"], float)

    s0, R0, t0 = sim3(0)
    x = np.zeros(model.size)
    for k in range(1, model.K):
        sk, Rk, tk = sim3(k)
        # relative to window 0's frame: T = T0^-1 . Tk
        s, R = sk / s0, R0.T @ Rk
        t = R0.T @ (tk - t0) / s0
        p = model.pivots[k]
        # ours: P' = s R (P - p) + p + t'  =>  t' = t + s R p - p
        t_ours = t + s * R @ p - p
        x[7 * (k - 1):7 * k] = [math.log(s), *rotation_log(R[None])[0], *(t_ours / model.unit)]
    return x


def fit(data, model, *, x0=None, sample_stride=4, per_frame=200, limit=400000, rounds=3, overlap_weight=1.0, seed=0,
        log=print):
    from scipy.optimize import least_squares
    rng = np.random.default_rng(seed)
    # every window's copy of every sample_stride-th source frame: overlap frames are sampled in both windows
    frames = [v for v in range(data["n"]) if data["frame_of"][v] % sample_stride == 0]
    points = ga.sample_points(data, frames, per_frame, rng)
    res = ga.Residuals(data, model, points, frames)
    pa, pb = overlap_pairs(data)
    poses = data["poses"]
    x = np.zeros(model.size) if x0 is None else x0.copy()
    start = x.copy()
    history = []

    def overlap_terms(y):
        A, m, _, (s, R, _) = model.frames(y, poses)
        rot = R @ poses[:, :3, :3]
        dpos = (m[pa] - m[pb]) / model.unit
        drot = rotation_log(np.transpose(rot[pa], (0, 2, 1)) @ rot[pb])
        return dpos, drot

    for k, (low, high) in enumerate([(-0.40, 0.30)] + [(-0.12, 0.12)] * (rounds - 1)):
        pairs, before = res.select(x, low, high, limit, rng)
        # 1% of the depth unit between the two copies of an overlap camera, or 0.01 rad, counts like a 2% depth
        # residual; the overlap term is weighted to ~10% of the depth term (x --overlap-weight).
        w = overlap_weight * 2.0 * math.sqrt(len(pairs[0]) / (10.0 * 6 * max(len(pa), 1)))
        prior_w = 0.02 * math.sqrt(len(pairs[0]) / (100.0 * max(model.depth_knots, 1)))

        def total(y):
            dpos, drot = overlap_terms(y)
            return np.concatenate([res.evaluate(y, pairs)[0], w * dpos.ravel(), w * drot.ravel(),
                                   prior_w * model.prior(y)])

        t0 = time.time()
        result = least_squares(total, x, loss="soft_l1", f_scale=0.02, x_scale="jac", method="trf",
                               max_nfev=80, xtol=1e-7, ftol=1e-8)
        x = result.x
        after, _ = res.evaluate(x, pairs)
        history.append({"round": k + 1, "band": [low, high], "residuals": int(len(pairs[0])),
                        "medianAbsLogBefore": float(np.median(np.abs(before))),
                        "medianAbsLogAfter": float(np.median(np.abs(after))), "evaluations": int(result.nfev),
                        "seconds": round(time.time() - t0, 1)})
        log(f"round {k + 1}: {len(pairs[0])} residuals, median |log dz| {history[-1]['medianAbsLogBefore']:.4f} -> "
            f"{history[-1]['medianAbsLogAfter']:.4f} ({result.nfev} evaluations, {history[-1]['seconds']} s)")
    pairs0, r0 = res.select(start, -0.3, 0.3, 10 ** 9, rng)
    pairs1, r1 = res.select(x, -0.3, 0.3, 10 ** 9, rng)

    def overlap_stats(y):
        dpos, drot = overlap_terms(y)
        pos = np.linalg.norm(dpos, axis=1) * model.unit
        rot = np.degrees(np.linalg.norm(drot, axis=1))
        per = {}
        for k in np.unique(data["window_of"][pb]):
            sel = data["window_of"][pb] == k
            per[str(int(k))] = {"positionMedian": float(np.median(pos[sel])), "rotationMedianDeg": float(np.median(rot[sel]))}
        return {"positionMedian": float(np.median(pos)), "rotationMedianDeg": float(np.median(rot)), "byWindow": per}

    check = {"start": "his per-window alignment" if x0 is not None else "no correction",
             "identity": {"pairs": int(len(r0)), "agree": float(np.mean(np.abs(r0) <= math.log1p(ga.AGREE)))},
             "aligned": {"pairs": int(len(r1)), "agree": float(np.mean(np.abs(r1) <= math.log1p(ga.AGREE))),
                         "breakdown": ga.breakdown(res, pairs1, r1, model)},
             "overlapCopiesBefore": overlap_stats(start), "overlapCopiesAfter": overlap_stats(x)}
    return x, history, check


# --------------------------------------------------------------------------- blend

def slerp(Ra, Rb, w):
    rel = Ra.T @ Rb
    v = rotation_log(rel[None])[0] * w
    return Ra @ ga.rotvec_to_matrix(v[None])[0]


def blend(data, model, x, n_frames):
    """Corrected windows -> one clip, handing over through each overlap like his merge (after correction)."""
    A, m, f, (s, R, t) = model.frames(x, data["poses"])
    g, beta = model.depth_terms(x)
    H, W = data["depths"].shape[1:]
    poses = np.repeat(np.eye(4)[None], n_frames, axis=0)
    intr = np.zeros((n_frames, 4))
    depths = np.zeros((n_frames, H, W), np.float32)
    written = np.zeros(n_frames, bool)
    source = np.full(n_frames, -1)
    for k, group in enumerate(data["windows"]):
        shared = [v for v in group if written[data["frame_of"][v]]]
        weights = dict(zip(shared, ga.smootherstep(len(shared)))) if len(shared) >= 2 else {}
        for v in group:
            frame = int(data["frame_of"][v])
            d = data["depths"][v].astype(np.float64)
            ok = np.isfinite(d) & (d > 0) & ~data["sky"][v]
            corrected = np.where(ok, s[v] * model.apply_depth(np.where(ok, d, 1.0), g[v], beta[v]), d)
            rot = R[v] @ data["poses"][v, :3, :3]
            lens = np.array([f[v] * model.ratio, f[v], *data["intrinsics"][v, 2:]])
            if not written[frame]:
                poses[frame, :3, :3], poses[frame, :3, 3], intr[frame] = rot, m[v], lens
                depths[frame] = corrected
                written[frame] = True
                source[frame] = v
                continue
            w = weights.get(v, 1.0)
            if w <= 0:
                continue
            old = depths[frame].astype(np.float64)
            good_a, good_b = np.isfinite(old) & (old > 0), np.isfinite(corrected) & (corrected > 0)
            both = good_a & good_b
            out = np.where(good_a, old, np.where(good_b, corrected, 0.0))
            out[both] = np.exp((1 - w) * np.log(old[both]) + w * np.log(corrected[both]))
            depths[frame] = out
            poses[frame, :3, :3] = slerp(poses[frame, :3, :3], rot, w)
            poses[frame, :3, 3] = (1 - w) * poses[frame, :3, 3] + w * m[v]
            intr[frame] = (1 - w) * intr[frame] + w * lens
    if not written.all():
        raise ValueError(f"frames without any window: {np.flatnonzero(~written).tolist()[:10]}")
    return poses, intr, depths


# --------------------------------------------------------------------------- repeated frames and the person's depth
#
# On stable_v3 the man jumps 15-25 px sideways in the last windows of the 90-degree orbit, exactly on repeated source
# frames (the cut repeats 38 of 240 frames, alternately around 201-207): the two identical images got slightly
# different depths, and seen from the side a depth difference is a sideways move. Both fixes touch geometry only.

def repeat_groups(video, threshold=0.5):
    """Runs of consecutive identical source frames (mean absolute difference below `threshold` grey levels)."""
    groups, current = [], [0]
    for g in range(1, len(video)):
        if float(np.abs(video[g].astype(np.float32) - video[g - 1]).mean()) < threshold:
            current.append(g)
        else:
            if len(current) > 1:
                groups.append(current)
            current = [g]
    if len(current) > 1:
        groups.append(current)
    return groups


def unify_repeats(depths, poses, intr, dynamic, groups):
    """An identical image gets identical geometry: every frame of a run gets the mean of the run's estimates (log-mean
    depth where all are valid, else the first valid one; mean position, mean rotation, mean lens; the first mask)."""
    for group in groups:
        stack = depths[group].astype(np.float64)
        valid = np.isfinite(stack) & (stack > 0)
        all_valid = valid.all(axis=0)
        mean = np.exp(np.log(np.where(valid, stack, 1.0)).mean(axis=0))
        first = stack[np.argmax(valid, axis=0), np.arange(stack.shape[1])[:, None], np.arange(stack.shape[2])[None]]
        depth = np.where(all_valid, mean, np.where(valid.any(axis=0), first, stack[0]))
        R = poses[group[0], :3, :3].copy()
        for i, g in enumerate(group[1:], start=2):              # running mean of rotations
            R = slerp(R, poses[g, :3, :3], 1.0 / i)
        position = poses[group, :3, 3].mean(axis=0)
        lens = intr[group].mean(axis=0)
        for g in group:
            depths[g] = depth
            poses[g, :3, :3], poses[g, :3, 3], intr[g] = R, position, lens
            dynamic[g] = dynamic[group[0]]
    return sum(len(g) - 1 for g in groups)


def steady_person_depth(depths, dynamic, groups, *, radius=3, max_change=0.06):
    """Steady the person's distance over time: per frame, the median depth of the person mask; over the distinct frames,
    a local straight-line fit through +-radius neighbours (he walks steadily); each frame's person pixels are scaled
    to that fitted distance, by at most max_change. Only person pixels change, and their shape does not."""
    import cv2
    n = len(depths)
    later = {g for group in groups for g in group[1:]}
    distinct = [g for g in range(n) if g not in later]
    owner = {g: group[0] for group in groups for g in group}
    dist = np.full(n, np.nan)
    for g in distinct:
        core = cv2.erode(dynamic[g].astype(np.uint8), np.ones((5, 5), np.uint8)).astype(bool)
        core &= np.isfinite(depths[g]) & (depths[g] > 0)
        if core.sum() >= 200:
            dist[g] = float(np.median(depths[g][core]))
    t = np.asarray(distinct, float)
    d = dist[distinct]
    fitted = np.full(n, np.nan)
    for k, g in enumerate(distinct):
        lo, hi = max(0, k - radius), min(len(distinct), k + radius + 1)
        tt, dd = t[lo:hi], d[lo:hi]
        ok = np.isfinite(dd)
        if ok.sum() >= 3 and np.isfinite(d[k]):
            a, b = np.polyfit(tt[ok], np.log(dd[ok]), 1)
            fitted[g] = math.exp(a * t[k] + b)
    factors = np.ones(n)
    for g in range(n):
        source = owner.get(g, g)
        if np.isfinite(fitted[source]) and np.isfinite(dist[source]):
            factors[g] = float(np.clip(fitted[source] / dist[source], 1 - max_change, 1 + max_change))
        if factors[g] != 1.0:
            mask = dynamic[g] & np.isfinite(depths[g]) & (depths[g] > 0)
            depths[g][mask] *= np.float32(factors[g])
    rel = np.abs(np.log(dist[distinct] / fitted[distinct]))
    rel = rel[np.isfinite(rel)]
    return {"frames": int(n), "distinctFrames": len(distinct), "radius": radius, "maxChange": max_change,
            "personDistanceJitterMedian": float(np.median(rel)) if len(rel) else None,
            "personDistanceJitterP90": float(np.quantile(rel, 0.9)) if len(rel) else None,
            "factorsApplied": int((factors != 1.0).sum()),
            "factorRange": [float(factors.min()), float(factors.max())]}


def people(depth, mask, pose, k, *, min_pixels=300, step=2):
    """World centres of the separate people in one frame: connected parts of the person mask of at least min_pixels and
    5% of the mask (so a hand or a strand of the mask cut off from the body does not count as another person)."""
    import cv2
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8), connectivity=8)
    fx, fy, cx, cy = k
    smallest = max(min_pixels, 0.05 * float(mask.sum()))
    out = []
    for c in range(1, count):
        if stats[c, cv2.CC_STAT_AREA] < smallest:
            continue
        ys, xs = np.nonzero(labels[::step, ::step] == c)
        ys, xs = ys * step, xs * step
        z = depth[ys, xs].astype(np.float64)
        ok = np.isfinite(z) & (z > 0)
        if ok.sum() < 30:
            continue
        cam = np.column_stack(((xs[ok] + 0.5 - cx) * z[ok] / fx, (ys[ok] + 0.5 - cy) * z[ok] / fy, z[ok]))
        out.append((cam @ pose[:3, :3].T + pose[:3, 3]).mean(axis=0))
    return out


def match_people(before, after, limit):
    """Greedy nearest pairing of two frames' people; None unless everyone pairs within `limit` (same people, both)."""
    if not before or len(before) != len(after):
        return None
    pairs, free = [], list(range(len(after)))
    for i in np.argsort([min(np.linalg.norm(b - a) for a in after) for b in before]):
        j = min(free, key=lambda j: np.linalg.norm(before[i] - after[j]))
        if np.linalg.norm(before[i] - after[j]) > limit:
            return None
        pairs.append((before[i], after[j]))
        free.remove(j)
    return pairs


def interpolate_repeats(poses, depths, intr, dynamic, groups, *, spread=0.3, floor=0.01, match=0.15):
    """Put the people of each repeated frame where they would be in time.

    A repeated frame carries no new picture, so after unify_repeats everyone stands still for it, then moves two frames'
    worth: they advance in steps. The orbit camera follows the subject's SMOOTHED centre, so from it they lag, then jump
    ahead, every repeat; at 90 degrees a walk is sideways and that was the 15-25 px back-and-forth on stable_v3.

    The renderer lifts a frame's people with that frame's source camera, so moving the camera moves its people. For a
    run starting at a with next distinct frame b, frame g gets the camera moved by mean_delta * (g - a) / (b - a), where
    each person's delta is their centre's move from a to b (people paired by nearest centre). That is right only if
    everyone moves alike, so the frame is LEFT AS IS (and reported) when: the frames have different numbers of people,
    someone cannot be paired within `match` x their distance per frame of the gap, or the people's deltas differ by more than
    max(spread x |mean delta|, floor units). Only the returned copy changes; the static map uses the unmoved cameras."""
    shifted = poses.copy()
    moved, skipped = [], {}

    def skip(reason, group):
        skipped[reason] = skipped.get(reason, 0) + len(group) - 1

    for group in groups:
        a, b = group[0], group[-1] + 1
        if b >= len(poses):
            skip("run reaches the last frame", group)
            continue
        pa = people(depths[a], dynamic[a], poses[a], intr[a])
        pb = people(depths[b], dynamic[b], poses[b], intr[b])
        if not pa and not pb:
            skip("no person", group)
            continue
        distance = np.median([np.linalg.norm(c - poses[a, :3, 3]) for c in pa]) if pa else 1.0
        pairs = match_people(pa, pb, match * distance * (b - a))     # allowed travel grows with the gap
        if pairs is None:
            skip("people appear, leave or cannot be paired", group)
            continue
        deltas = np.array([cb - ca for ca, cb in pairs])
        mean = deltas.mean(axis=0)
        if np.linalg.norm(deltas - mean, axis=1).max() > max(spread * np.linalg.norm(mean), floor):
            skip("people move differently", group)
            continue
        for g in group[1:]:
            delta = mean * (g - a) / (b - a)
            shifted[g, :3, 3] += delta
            moved.append(float(np.linalg.norm(delta)))
    return shifted, moved, skipped


# --------------------------------------------------------------------------- his tools (optional)

def his_tools(tools_dir: Path | None):
    if tools_dir is None:
        return None
    folder = next((d for d in (tools_dir / "preprocess", tools_dir) if (d / "prepare_stable_longvideo.py").is_file()), None)
    if folder is None:
        print(f"warning: no prepare_stable_longvideo.py in {tools_dir} or its preprocess/ folder")
        return None
    sys.path.insert(0, str(folder))
    try:
        import prepare_stable_longvideo as prep  # noqa: F401
        from geometry import make_orbit, smooth_centers
        from temporal_depth import stabilize_depths
        return {"subject_centers": prep.subject_centers, "smooth_centers": smooth_centers, "make_orbit": make_orbit,
                "stabilize_depths": stabilize_depths}
    except Exception as exc:                                  # their import chain is theirs: report, do not guess
        print(f"warning: his tools in {tools_dir} could not be imported ({exc}); orbit and temporal filter skipped")
        return None


# --------------------------------------------------------------------------- main

def run(prepared: Path, out: Path, *, raw_root=None, tools_dir=None, temporal=True, fix_repeats=True,
        steady_person=False, interpolate=True, sample_stride=4, per_frame=200,
        overlap_weight=30.0, map_stride=3, verify_stride=6, max_points=750000, diagnose=True, overwrite=False, log=print):
    prepared, out = prepared.resolve(), out.resolve()
    if out == prepared or prepared in out.parents or out in prepared.parents:
        raise ValueError("--output-dir must be outside the prepared folder")
    if out.exists():
        if not overwrite:
            raise ValueError(f"{out} exists (pass --overwrite to replace it)")
        if not (out / "merge_report.json").is_file() and any(out.iterdir()):
            raise ValueError(f"{out} is not an earlier merge_windows output; refusing to replace it")
        shutil.rmtree(out)
    whole = dr.load_prepared(prepared)                    # his merge: masks, video, depth file format, manifest
    raw = load_windows(prepared, raw_root)
    if whole["video"] is None:
        raise ValueError("global_reconstruction/video.mp4 is missing or has the wrong frame count")
    log(f"{raw['n']} window frames in {len(raw['windows'])} windows -> {whole['n']} frames; focal "
        f"{raw['intrinsics'][:, 1].min():.1f}-{raw['intrinsics'][:, 1].max():.1f} px")
    model = ga.Model(raw, per_window_focal=False, disparity=True)
    x0 = initial_guess(raw, model)
    x, history, check = fit(raw, model, x0=x0, sample_stride=sample_stride, per_frame=per_frame,
                            overlap_weight=overlap_weight, log=log)
    b, a = check["overlapCopiesBefore"], check["overlapCopiesAfter"]
    log(f"overlap copies of the same frame (his alignment -> ours): camera {b['positionMedian']:.3f} -> {a['positionMedian']:.3f} units, "
        f"{b['rotationMedianDeg']:.2f} -> {a['rotationMedianDeg']:.2f} deg; agreement {100 * check['identity']['agree']:.0f}% "
        f"-> {100 * check['aligned']['agree']:.0f}%")
    poses, intr, depths = blend(raw, model, x, whole["n"])

    tools = his_tools(tools_dir)
    notes = []
    temporal_report = None
    if tools and temporal:
        scene = {"video": whole["video"], "depths": depths, "cam_c2w": poses.astype(np.float32), "intrinsics": intr,
                 "dynamic_mask": whole["dynamic"], "sky_mask": whole["sky"], "static_mask": ~whole["dynamic"],
                 "fps": float(whole["manifest"].get("fps", 24))}
        try:
            scene, temporal_report = tools["stabilize_depths"](scene)
            depths = np.asarray(scene["depths"], np.float32)
            log("his foreground temporal depth filter applied")
        except Exception as exc:
            temporal_report = None
            notes.append(f"his foreground temporal depth filter failed ({type(exc).__name__}: {exc}); skipped")
    elif temporal:
        notes.append("foreground temporal depth filter skipped (his tools not available)")
    groups = repeat_groups(whole["video"]) if fix_repeats or steady_person else []
    whole["dynamic"] = whole["dynamic"].copy()
    repeat_report = person_report = None
    if fix_repeats and groups:
        unified = unify_repeats(depths, poses, intr, whole["dynamic"], groups)
        repeat_report = {"groups": [g for g in groups], "repeatedFrames": unified}
        log(f"repeated source frames: {unified} in {len(groups)} runs given one shared geometry")
    if steady_person:
        person_report = steady_person_depth(depths, whole["dynamic"], groups)
        log(f"person distance steadied: frame-to-frame jitter {100 * (person_report['personDistanceJitterMedian'] or 0):.2f}% "
            f"median, {100 * (person_report['personDistanceJitterP90'] or 0):.2f}% p90 before; factors "
            f"{person_report['factorRange'][0]:.3f}-{person_report['factorRange'][1]:.3f}")
    map_poses = poses.copy()                    # the static map is built from the unshifted cameras
    interp_report = None
    if fix_repeats and groups and interpolate:
        poses, moved, skipped = interpolate_repeats(poses, depths, intr, whole["dynamic"], groups)
        interp_report = {"framesMoved": len(moved), "shiftMedian": float(np.median(moved)) if moved else None,
                         "shiftMax": float(np.max(moved)) if moved else None, "framesLeftAsIs": skipped}
        log(f"people on repeated frames placed between their neighbours: {len(moved)} frames moved"
            + (f" (shift median {interp_report['shiftMedian']:.3f}, max {interp_report['shiftMax']:.3f} units)" if moved else "")
            + (f"; left as is: " + ", ".join(f"{v} ({k})" for k, v in skipped.items()) if skipped else ""))
    fixed = dict(whole)
    fixed.update(poses=poses, intrinsics=intr, depths=depths)
    orbit = None
    centre_report = None
    if tools:
        try:
            scene = {"video": whole["video"], "depths": depths, "cam_c2w": poses, "intrinsics": intr,
                     "dynamic_mask": whole["dynamic"], "sky_mask": whole["sky"], "static_mask": ~whole["dynamic"],
                     "fps": float(whole["manifest"].get("fps", 24))}
            raw_centres, centre_report = tools["subject_centers"](scene)
            centres = tools["smooth_centers"](raw_centres, sigma=4)
            his_orbit = whole["manifest"].get("orbit") or {}
            target, target_k, orbit = tools["make_orbit"](poses, intr, centres, float(his_orbit.get("degrees", 90)),
                                                          his_orbit.get("direction", "right"))
            fixed["target_poses"], target_k = np.asarray(target, float), np.asarray(target_k, float)
        except Exception as exc:
            tools = None
            notes.append(f"his orbit could not be rebuilt ({type(exc).__name__}: {exc})")
    if not tools:
        raw_centres = centres = orbit = None
        fixed["target_poses"], target_k = poses.copy(), intr.copy()
        notes.append("orbit not rebuilt (his tools not available): target cameras = source cameras")
    fixed["move"] = lambda points: points
    whole_for_write = dict(whole)
    whole_for_write["target_k"] = target_k

    voxel = (whole["manifest"].get("static_map_report") or {}).get("voxel_size_world")
    static_map, map_report = ga.build_map(dict(fixed, poses=map_poses), map_stride=map_stride, verify_stride=verify_stride,
                                          max_points=max_points, voxel=voxel, refine=True, log=log)
    report = {"kind": "tfc-merge-windows-v1", "prepared": str(prepared), "frames": whole["n"],
              "windows": model.window_table(x), "lens": "one focal length for the clip", "rounds": history,
              "check": check, "notes": notes, "temporalDepth": temporal_report is not None,
              "orbitRebuilt": orbit is not None, "repeatedFrames": repeat_report, "personDepth": person_report,
              "repeatInterpolation": interp_report,
              "settings": {"sampleStride": sample_stride, "pointsPerFrame": per_frame, "overlapWeight": overlap_weight,
                           "mapStride": map_stride, "verifyStride": verify_stride, "maxPoints": max_points}}
    out.mkdir(parents=True)
    ga.write_output(prepared, out, whole_for_write, fixed, static_map, map_report, report)
    manifest = json.loads((out / "manifest.json").read_text())
    if repeat_report:
        # the copied masks are his; a repeated frame gets its run's first mask, as its geometry does
        recon = out / "global_reconstruction"
        files = sorted((recon / "dynamic_mask").glob("*.png"))
        for group in groups:
            for g in group[1:]:
                shutil.copyfile(files[group[0]], files[g])
                manifest["global_reconstruction_sha256"][str(files[g].relative_to(recon))] = ga.sha256(files[g])
    manifest.pop("global_alignment", None)
    manifest["merge_windows"] = report
    if orbit is not None:
        manifest.update(orbit=orbit, subject_centers_raw_world=np.asarray(raw_centres).tolist(),
                        subject_centers_world=np.asarray(centres).tolist(), center_tracking=centre_report)
    if temporal_report is not None:
        manifest["temporal_depth_report"] = temporal_report
    manifest["derived_from"]["tool"] = "tfc merge_windows v1 (raw windows corrected, then blended)"
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1, default=float) + "\n")
    (out / "merge_report.json").write_text(json.dumps(report, indent=1) + "\n")
    log("windows (scale, rotation, focal): " + ", ".join(
        f"{w['window']}: x{w['scale']:.3f} {w['rotationDeg']:.2f}deg {w['focal']:.0f}px" for w in report["windows"]))
    for note in notes:
        log("note: " + note)
    if diagnose:
        diag = dr.run(out, out / "diagnostics")
        dr.print_summary(diag)
    return report


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--prepared", type=Path, required=True, help="his prepared folder (<run>/preprocessed)")
    ap.add_argument("--output-dir", type=Path, required=True)
    ap.add_argument("--raw-root", type=Path, help="folder with window_*/recon_and_seg (default: from the manifest)")
    ap.add_argument("--tools-dir", type=Path,
                    default=Path(os.environ.get("VISTA4D_ROOT", "/media/external20/morteza_abolghasemi/vista4d"))
                    / "longvideo" / "tools" / "stable_v3",
                    help="his long-video tools (read only): temporal depth filter, subject centres, orbit")
    ap.add_argument("--no-temporal-depth", action="store_true", help="skip his foreground temporal depth filter")
    ap.add_argument("--no-repeat-fix", action="store_true",
                    help="keep separate geometry for repeated (identical) source frames")
    ap.add_argument("--person-smoothing", action="store_true",
                    help="also steady each frame's person distance over time (off by default: it assumes one person "
                         "walking steadily, and on stable_v3 it changed distances by at most 0.6%%)")
    ap.add_argument("--no-repeat-interpolation", action="store_true",
                    help="leave the person of a repeated frame where the previous frame had him (he then moves in steps)")
    ap.add_argument("--overlap-weight", type=float, default=30.0,
                    help="weight of the agreement between two windows' copies of an overlap frame (default 30, chosen "
                         "on stable_v3: copies 0.016 units apart, joins <= x1.26 speed bump, fewest free-space "
                         "conflicts; at 1: 0.068 units, x1.61)")
    ap.add_argument("--sample-stride", type=int, default=4)
    ap.add_argument("--points-per-frame", type=int, default=200)
    ap.add_argument("--map-stride", type=int, default=3)
    ap.add_argument("--verify-stride", type=int, default=6)
    ap.add_argument("--max-points", type=int, default=750000)
    ap.add_argument("--no-diagnose", action="store_true")
    ap.add_argument("--overwrite", action="store_true")
    args = ap.parse_args(argv)
    os.environ.setdefault("OMP_NUM_THREADS", "8")
    try:
        run(args.prepared, args.output_dir, raw_root=args.raw_root, tools_dir=args.tools_dir,
            temporal=not args.no_temporal_depth, fix_repeats=not args.no_repeat_fix,
            steady_person=args.person_smoothing, interpolate=not args.no_repeat_interpolation, sample_stride=args.sample_stride, per_frame=args.points_per_frame,
            overlap_weight=args.overlap_weight, map_stride=args.map_stride, verify_stride=args.verify_stride,
            max_points=args.max_points, diagnose=not args.no_diagnose, overwrite=args.overwrite)
    except (OSError, ValueError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    print(f"\nwrote {args.output_dir}: manifest.json, global_reconstruction/, static_map.npz, merge_report.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
