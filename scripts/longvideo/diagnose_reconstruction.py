#!/usr/bin/env python3
"""Diagnose a long-video Pi3X reconstruction (Morteza's prepared folder): what the static map keeps, loses and gets wrong.

    python3 scripts/longvideo/diagnose_reconstruction.py --prepared <run>/preprocessed \\
        --output-dir /media/external20/arian_fathi/work/longvideo/diagnostics/<name>

CPU only; reads the prepared folder (manifest.json, global_reconstruction/, static_map.npz, cameras_global.npz) and
writes only to --output-dir. Five measurements, each answering one question about the reconstruction:

  A. consistency   Static points of frame j projected into frame i and compared with frame i's own depth, for frame
                   pairs across the whole video. Fraction that agree (|dz|/z <= 4%) vs fraction that land IN FRONT of
                   what frame i measured (free-space conflicts: misalignment, ghosts); points more than 30% behind
                   the measured surface are taken as occluded and left out. Plotted as a frame x frame matrix
                   with the window joins: if fusing distant frames is unsafe, it shows up far from the diagonal and
                   across joins. This decides whether a non-causal map (all frames for every frame) is trustworthy.
  B. completeness  For each source frame, the share of its own static pixels that the map reproduces (rendered into
                   that camera, depth within 4%): the current capped map vs an uncapped map from every 2nd frame.
                   What the frame stride and the 750k-point cap lose of what the camera actually saw.
  C. target views  Coverage of the TARGET camera (the orbit in cameras_global.npz, or --target-camera) per frame:
                   current map, full non-causal map (all frames), causal map (only frames seen up to now) and
                   window-local points. Non-causal gain = full - causal; cap loss = full - current; what remains
                   uncovered was never seen at all (only the video model can fill it).
  D. seams         Per-frame camera step, rotation step, focal length and median static depth over the 240 frames,
                   with the window joins marked: jumps at joins are misalignment or per-window lens disagreement.
  E. images        Target views at four times rendered from the current, full and causal maps, side by side.

Outputs: report.json, consistency.png, completeness.png, target_coverage.png, seams.png, target_views.jpg.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "scene"))
from pi3_scene import read_depth, read_masks  # noqa: E402

AGREE, FRONT = 0.04, 0.08          # relative depth tolerances, as Morteza's fuse_static.py
OCCLUDED = 0.30                    # a point more than 30% behind the measured surface is taken as occluded


# --------------------------------------------------------------------------- loading

def load_prepared(prepared: Path, target_camera: Path | None = None):
    manifest = json.loads((prepared / "manifest.json").read_text())
    recon = Path(manifest.get("global_reconstruction", prepared / "global_reconstruction"))
    if not recon.is_dir():
        recon = prepared / "global_reconstruction"
    with np.load(recon / "cameras.npz") as data:
        poses, intrinsics = data["cam_c2w"].astype(np.float64), data["intrinsics"].astype(np.float64)
    n = len(poses)
    files = sorted((recon / "depths").glob("*.exr")) or sorted((recon / "depths").glob("*.npy"))
    depths = np.stack([read_depth(f) for f in files])
    dynamic = read_masks(recon / "dynamic_mask", n)
    sky = read_masks(recon / "sky_mask", n) if (recon / "sky_mask").is_dir() else np.zeros_like(dynamic)
    video = None
    if (recon / "video.mp4").is_file():
        import cv2
        capture, frames = cv2.VideoCapture(str(recon / "video.mp4")), []
        while True:
            ok, frame = capture.read()
            if not ok:
                break
            frames.append(frame[..., ::-1])
        capture.release()
        video = np.stack(frames) if len(frames) == n else None
    static_map = Path(manifest.get("static_map", prepared / "static_map.npz"))
    if not static_map.is_file():
        static_map = prepared / "static_map.npz"
    with np.load(static_map) as data:
        map_points = data["points"].astype(np.float64)
        map_colors = data["colors"] if "colors" in data else None
        map_origin = data["origin_frame"] if "origin_frame" in data else None
    if len(files) != n:
        raise ValueError(f"{recon}/depths: {len(files)} depth maps for {n} cameras")
    target = target_camera or Path(manifest.get("global_camera", prepared / "cameras_global.npz"))
    if not Path(target).is_file():
        target = prepared / "cameras_global.npz"
    with np.load(target) as data:
        target_poses, target_k = data["cam_c2w"].astype(np.float64), data["intrinsics"].astype(np.float64)
    if target_k.ndim == 1:
        target_k = np.tile(target_k, (len(target_poses), 1))
    if len(target_poses) < n:
        raise ValueError(f"{target}: {len(target_poses)} target cameras for {n} frames")
    if map_colors is not None and map_colors.dtype.kind == "f":
        map_colors = np.clip(map_colors * (255 if map_colors.max() <= 1.0 else 1), 0, 255).astype(np.uint8)
    joins = [w["frame_indices"][0] for w in manifest.get("windows", [])][1:]
    windows = [w["frame_indices"] for w in manifest.get("windows", [])]
    return {"manifest": manifest, "poses": poses, "intrinsics": intrinsics, "depths": depths, "dynamic": dynamic,
            "sky": sky, "video": video, "map_points": map_points, "map_colors": map_colors, "map_origin": map_origin,
            "target_poses": target_poses[:n], "target_k": target_k[:n], "joins": joins, "windows": windows, "n": n,
            "recon": recon, "depth_files": files, "static_map_path": static_map, "target_path": Path(target)}


# --------------------------------------------------------------------------- geometry

def static_mask(data, i, dilation=8):
    import cv2
    depth = data["depths"][i]
    moving = cv2.dilate(data["dynamic"][i].astype(np.uint8),
                        np.ones((2 * dilation + 1, 2 * dilation + 1), np.uint8)).astype(bool)
    valid = np.isfinite(depth) & (depth > 0) & ~moving & ~data["sky"][i]
    safe = np.where(valid, depth, 0)
    dy, dx = np.gradient(safe)
    return valid & (np.maximum(np.abs(dx), np.abs(dy)) / np.maximum(safe, 1e-6) < 0.08)


def frame_points(data, i, step=4, with_pixels=False):
    """World points of frame i's static pixels (every `step` pixels)."""
    mask = static_mask(data, i)
    grid = np.zeros_like(mask)
    grid[::step, ::step] = True
    ys, xs = np.where(mask & grid)
    z = data["depths"][i][ys, xs].astype(np.float64)
    fx, fy, cx, cy = data["intrinsics"][i]
    camera = np.column_stack(((xs + 0.5 - cx) * z / fx, (ys + 0.5 - cy) * z / fy, z))
    pose = data["poses"][i]
    world = camera @ pose[:3, :3].T + pose[:3, 3]
    return (world, ys, xs) if with_pixels else world


def project(points, pose, k, height, width, scale=1.0):
    """Pixel coordinates (at `scale` of the full resolution) and z of points in front of the camera."""
    camera = (points - pose[:3, 3]) @ pose[:3, :3]
    z = camera[:, 2]
    front = z > 1e-6
    fx, fy, cx, cy = k
    u = np.full(len(points), -1, np.int64)
    v = np.full(len(points), -1, np.int64)
    u[front] = np.floor((fx * camera[front, 0] / z[front] + cx) * scale).astype(np.int64)
    v[front] = np.floor((fy * camera[front, 1] / z[front] + cy) * scale).astype(np.int64)
    inside = front & (u >= 0) & (u < int(width * scale)) & (v >= 0) & (v < int(height * scale))
    return u, v, z, inside


def zbuffer(u, v, z, inside, height, width, colors=None):
    """Nearest depth (and its colour) per pixel."""
    depth = np.full(height * width, np.inf)
    index = v[inside] * width + u[inside]
    np.minimum.at(depth, index, z[inside])
    image = None
    if colors is not None:
        image = np.zeros((height * width, 3), np.uint8)
        winner = z[inside] <= depth[index] + 1e-12
        image[index[winner]] = colors[inside][winner]
        image = image.reshape(height, width, 3)
    return depth.reshape(height, width), image


def full_map(data, stride=2, step=3, voxel=None):
    """Uncapped static map from every `stride`-th frame, deduplicated per voxel, keeping each voxel's FIRST frame."""
    points, frames, colors = [], [], []
    for i in range(0, data["n"], stride):
        world, ys, xs = frame_points(data, i, step=step, with_pixels=True)
        points.append(world)
        frames.append(np.full(len(world), i))
        if data["video"] is not None:
            colors.append(data["video"][i][ys, xs])
    points, frames = np.concatenate(points), np.concatenate(frames)
    colors = np.concatenate(colors) if colors else None
    if voxel is None:
        voxel = float(data["manifest"].get("static_map_report", {}).get("voxel_size_world") or
                      0.002 * np.median(data["depths"][data["depths"] > 0]))
    keys = np.floor(points / voxel).astype(np.int64)
    order = np.lexsort((frames, keys[:, 2], keys[:, 1], keys[:, 0]))
    keys, points, frames = keys[order], points[order], frames[order]
    colors = colors[order] if colors is not None else None
    first = np.r_[True, np.any(keys[1:] != keys[:-1], axis=1)]
    return {"points": points[first], "frames": frames[first], "colors": colors[first] if colors is not None else None,
            "voxel": voxel, "observations": int(len(keys)), "voxels": int(first.sum())}


# --------------------------------------------------------------------------- the five measurements

def consistency(data, frames):
    """A: for frame pairs, agreement and free-space conflicts of frame j's static points seen from frame i."""
    height, width = data["depths"].shape[1:]
    masks = {i: static_mask(data, i) for i in frames}
    points = {j: frame_points(data, j, step=4) for j in frames}
    agree = np.full((len(frames), len(frames)), np.nan)
    front = np.full_like(agree, np.nan)
    error = np.full_like(agree, np.nan)
    # Depth bands (near / mid / far thirds of the clip's static depths): monocular depth gets noisier with distance,
    # so one fixed 4% tolerance means something different for a wall at 5 m than for a facade at 80 m.
    sample = np.concatenate([data["depths"][i][masks[i]][::50] for i in frames])
    edges = np.quantile(sample, [1 / 3, 2 / 3]) if len(sample) else np.array([np.inf, np.inf])
    bands = {}
    # Pixel error. Two estimates of one surface on frame i's ray, at depths z and D, look like one point from frame i
    # itself; from the target camera, displaced by b from it, they separate by about f * b * |1/z - 1/D| pixels.
    # With b and f of the target camera at that frame (his orbit, or --target-camera), that is what the render would
    # actually show: far-away depth noise barely moves pixels, near-by errors do.
    baseline = np.linalg.norm(data["target_poses"][:, :3, 3] - data["poses"][:, :3, 3], axis=1)
    pixels = {}
    rng = np.random.default_rng(0)
    for a, i in enumerate(frames):
        depth_i = data["depths"][i]
        for b, j in enumerate(frames):
            if i == j:
                continue
            u, v, z, inside = project(points[j], data["poses"][i], data["intrinsics"][i], height, width)
            idx = np.flatnonzero(inside)
            idx = idx[masks[i][v[idx], u[idx]]]
            if len(idx) < 100:
                continue
            measured = depth_i[v[idx], u[idx]]
            rel = (z[idx] - measured) / measured
            # Far behind frame i's surface: genuinely occluded (the back of an object), not evidence either way.
            # Slightly behind (up to 30%) or in front: the same surface misplaced, so it counts against agreement.
            visible = rel <= OCCLUDED
            if visible.sum() < 50:
                continue
            band = np.digitize(measured, edges)
            bucket = gap_bucket(abs(i - j))
            px = data["target_k"][i, 1] * baseline[i] * np.abs(1.0 / z[idx][visible] - 1.0 / measured[visible])
            if len(px) > 1500:
                px = rng.choice(px, 1500, replace=False)
            pixels.setdefault(bucket, []).append(px)
            for k, name in enumerate(("near", "mid", "far")):
                sel = visible & (band == k)
                acc = bands.setdefault(name, {}).setdefault(bucket, [0, 0, 0])
                acc[0] += int((sel & (np.abs(rel) <= AGREE)).sum())
                acc[1] += int((sel & (rel < -FRONT)).sum())
                acc[2] += int(sel.sum())
            agree[a, b] = float((np.abs(rel) <= AGREE).sum() / visible.sum())
            front[a, b] = float((rel < -FRONT).sum() / visible.sum())
            near = np.abs(rel) <= 0.2
            error[a, b] = float(np.median(np.abs(rel[near]))) if near.any() else np.nan
    pixel_summary = {}
    for bucket, chunks in sorted(pixels.items()):
        px = np.concatenate(chunks)
        pixel_summary[bucket] = {"median": float(np.median(px)), "p90": float(np.quantile(px, 0.9)),
                                 "within1px": float(np.mean(px <= 1.0)), "within2px": float(np.mean(px <= 2.0)),
                                 "points": int(len(px))}
    return {"frames": frames, "agree": agree, "front": front, "median_rel_error": error, "bands": bands,
            "bandEdges": edges.tolist(), "pixels": pixel_summary,
            "targetBaselineMedian": float(np.median(baseline))}


def gap_bucket(gap):
    return "0-24" if gap <= 24 else "25-72" if gap <= 72 else "73-144" if gap <= 144 else "145+"


def window_of(frame, windows):
    for k, w in enumerate(windows):
        if w[0] <= frame <= w[-1]:
            return k
    return -1


def summarize_consistency(result, windows):
    frames = result["frames"]
    gaps, same, cross = {}, [], []
    for a, i in enumerate(frames):
        for b, j in enumerate(frames):
            value = result["agree"][a, b]
            if np.isnan(value):
                continue
            gap = abs(i - j)
            bucket = gap_bucket(gap)
            gaps.setdefault(bucket, []).append((value, result["front"][a, b]))
            (same if window_of(i, windows) == window_of(j, windows) else cross).append((value, result["front"][a, b]))
    stat = lambda pairs: {"pairs": len(pairs), "agreeMedian": float(np.median([p[0] for p in pairs])),
                          "frontConflictMedian": float(np.median([p[1] for p in pairs]))} if pairs else None
    by_band = {name: {gap: {"agree": acc[0] / acc[2], "frontConflict": acc[1] / acc[2], "points": acc[2]}
                      for gap, acc in sorted(buckets.items()) if acc[2]}
               for name, buckets in result.get("bands", {}).items()}
    return {"byFrameGap": {k: stat(v) for k, v in sorted(gaps.items())}, "sameWindow": stat(same),
            "differentWindows": stat(cross), "byDepthBand": by_band, "depthBandEdges": result.get("bandEdges"),
            "targetPixelError": result.get("pixels"), "targetBaselineMedian": result.get("targetBaselineMedian")}


def completeness(data, frames, maps, factor=4):
    """B: share of each frame's own static pixels that a map reproduces (depth within AGREE), at 1/factor resolution."""
    height, width = data["depths"].shape[1:]
    scale = 1.0 / factor
    h, w = height // factor, width // factor
    out = {name: [] for name in maps}
    c = factor // 2                                  # sample the centre pixel of each factor x factor block
    for i in frames:
        mask = static_mask(data, i)[c::factor, c::factor][:h, :w]
        measured = data["depths"][i][c::factor, c::factor][:h, :w]
        for name, points in maps.items():
            u, v, z, inside = project(points, data["poses"][i], data["intrinsics"][i], height, width, scale)
            depth, _ = zbuffer(u, v, z, inside, h, w)
            ok = mask & np.isfinite(depth) & (np.abs(depth - measured) <= AGREE * measured)
            out[name].append(float(ok.sum() / max(mask.sum(), 1)))
    return out


def target_coverage(data, frames, current, full, factor=4):
    """C: share of target-view pixels covered by static points, for the current, full, causal and window maps."""
    height, width = data["depths"].shape[1:]
    scale = 1.0 / factor
    h, w = height // factor, width // factor
    out = {"current": [], "full": [], "causal": [], "window": []}
    for t in frames:
        pose, k = data["target_poses"][t], data["target_k"][t]
        win = data["windows"][max(0, window_of(t, data["windows"]))] if data["windows"] else [0, data["n"] - 1]
        sets = {"current": current, "full": full["points"], "causal": full["points"][full["frames"] <= t],
                "window": full["points"][(full["frames"] >= win[0]) & (full["frames"] <= win[-1])]}
        for name, points in sets.items():
            u, v, z, inside = project(points, pose, k, height, width, scale)
            depth, _ = zbuffer(u, v, z, inside, h, w)
            out[name].append(float(np.isfinite(depth).mean()))
    return out


def duplicate_frames(data, threshold=0.5):
    """Frames whose image repeats the previous one (mean absolute difference below `threshold` grey levels)."""
    if data.get("video") is None:
        return set()
    v = data["video"]
    return {i for i in range(1, data["n"]) if float(np.abs(v[i].astype(np.float32) - v[i - 1]).mean()) < threshold}


def seams(data):
    """D: per-frame camera/lens/depth series and their jumps at the window joins."""
    # A repeated source frame (the clip has them) has no motion and the next frame carries two frames of it, which
    # would read as a jump anywhere. Steps are therefore taken between distinct frames, per frame of time, and
    # left empty on the repeats.
    duplicates = duplicate_frames(data)
    distinct = [i for i in range(data["n"]) if i not in duplicates]
    step = np.full(data["n"], np.nan)
    rot = np.full(data["n"], np.nan)
    for a, b in zip(distinct[:-1], distinct[1:]):
        pa, pb = data["poses"][a], data["poses"][b]
        step[b] = np.linalg.norm(pb[:3, 3] - pa[:3, 3]) / (b - a)
        rot[b] = math.degrees(2 * math.asin(min(1.0, np.linalg.norm(pb[:3, :3] - pa[:3, :3]) / (2 * math.sqrt(2))))) / (b - a)
    rot = rot.tolist()
    focal = data["intrinsics"][:, 1]
    depth = np.full(data["n"], np.nan)
    for i in range(data["n"]):
        mask = static_mask(data, i)
        if mask.any():
            depth[i] = float(np.median(data["depths"][i][mask]))
    series = {"cameraStep": step.tolist(), "rotationStepDeg": rot, "duplicateFrames": sorted(duplicates), "focalY": focal.tolist(), "medianStaticDepth": depth.tolist()}

    # Where the global reconstruction switches from one window to the next is somewhere inside their overlap, so
    # each join is searched over the overlap (first frame of window k .. one past the last frame of window k-1):
    # the largest step there, against the median step just outside it.
    steps = {"cameraStep": step, "rotationStepDeg": np.asarray(rot, float),
             "focalLogStep": np.r_[np.nan, np.abs(np.diff(np.log(focal)))],
             "depthLogStep": np.r_[np.nan, np.abs(np.diff(np.log(depth)))]}
    def peak(values, first, last):
        region = values[first:last + 1]
        if not np.isfinite(region).any():
            return None
        outside = np.r_[np.arange(max(1, first - 8), first), np.arange(last + 1, min(data["n"], last + 9))]
        at = first + int(np.nanargmax(region))
        base = values[outside]
        base = float(np.median(base[np.isfinite(base)])) if np.isfinite(base).any() else float("nan")
        return {"frame": at, "value": float(values[at]), "neighbourMedian": base,
                "ratio": float(values[at] / base) if base and np.isfinite(base) and base > 0 else None}

    # Speed bump: camera speed (distinct frames) smoothed with a 9-frame running median, which removes Pi3X's
    # frame-to-frame jitter; its peak inside the overlap against its median in the 10 frames on either side.
    smooth_speed = np.full(data["n"], np.nan)
    for t in range(data["n"]):
        near = step[max(0, t - 4):t + 5]
        if np.isfinite(near).sum() >= 3:
            smooth_speed[t] = float(np.nanmedian(near))
    series["smoothedSpeed"] = smooth_speed.tolist()
    joins, spans = {}, []
    for k in range(1, len(data["windows"])):
        first, last = data["windows"][k][0], min(data["windows"][k - 1][-1] + 1, data["n"] - 1)
        if first < 1 or last < first:
            continue
        spans.append(last - first + 1)
        entry = {"overlap": [int(first), int(last)]}
        for name, values in steps.items():
            result = peak(values, first, last)
            if result:
                entry[name] = result
        around = np.r_[smooth_speed[max(0, first - 10):first], smooth_speed[last + 1:last + 11]]
        around = around[np.isfinite(around)]
        inside = smooth_speed[first:last + 1]
        if len(around) and np.isfinite(inside).any():
            entry["speedBump"] = float(np.nanmax(inside) / np.median(around))
        joins[str(first)] = entry
    # Control: the same statistic (largest step in an equally long span vs the steps around it) in the middle of
    # each window, away from any overlap. A join is only suspicious if its ratio clearly exceeds this.
    control = {name: [] for name in steps}
    length = int(np.median(spans)) if spans else 0
    shared = set()
    for k in range(1, len(data["windows"])):
        shared |= set(data["windows"][k - 1]) & set(data["windows"][k])
    for frames in data["windows"]:
        own = sorted(set(frames) - shared)
        if length and len(own) >= length:
            mid = own[(len(own) - length) // 2]
            for name, values in steps.items():
                result = peak(values, max(1, mid), min(data["n"] - 1, mid + length - 1))
                if result and result["ratio"] is not None:
                    control[name].append(result["ratio"])
    control = {name: (float(np.median(v)) if v else None) for name, v in control.items()}
    focal_range = float(focal.max() / focal.min() - 1)
    return series, joins, focal_range, control


# --------------------------------------------------------------------------- plots

def plot_all(out: Path, data, cons, comp, comp_frames, cover, cover_frames, series):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    frames = cons["frames"]
    fig, axes = plt.subplots(1, 2, figsize=(13, 5.5))
    for ax, key, title, cmap in ((axes[0], "agree", "agreement (|dz|/z <= 4%)", "viridis"),
                                 (axes[1], "front", "free-space conflicts (point in front of frame i's surface)", "magma")):
        image = ax.imshow(cons[key], cmap=cmap, vmin=0, vmax=1 if key == "agree" else 0.3, origin="lower",
                          extent=[frames[0], frames[-1], frames[0], frames[-1]])
        for j in data["joins"]:
            ax.axvline(j, color="w", lw=0.6, alpha=0.6)
            ax.axhline(j, color="w", lw=0.6, alpha=0.6)
        ax.set_xlabel("frame j (points from)")
        ax.set_ylabel("frame i (seen from)")
        ax.set_title(title, fontsize=10)
        fig.colorbar(image, ax=ax, fraction=0.046)
    fig.tight_layout()
    fig.savefig(out / "consistency.png", dpi=120)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(10, 4))
    for name, values in comp.items():
        ax.plot(comp_frames, values, marker=".", label=name)
    for j in data["joins"]:
        ax.axvline(j, color="grey", lw=0.6, ls=":")
    ax.set_ylim(0, 1)
    ax.set_xlabel("source frame")
    ax.set_ylabel("own static pixels reproduced")
    ax.set_title("B. completeness: what each source frame saw, kept by the map")
    ax.legend()
    fig.tight_layout()
    fig.savefig(out / "completeness.png", dpi=120)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(10, 4))
    for name, values in cover.items():
        ax.plot(cover_frames, values, marker=".", label=name)
    for j in data["joins"]:
        ax.axvline(j, color="grey", lw=0.6, ls=":")
    ax.set_ylim(0, 1)
    ax.set_xlabel("frame")
    ax.set_ylabel("target-view pixels covered")
    ax.set_title("C. target camera coverage: current map, full non-causal, causal, window-local")
    ax.legend()
    fig.tight_layout()
    fig.savefig(out / "target_coverage.png", dpi=120)
    plt.close(fig)

    fig, axes = plt.subplots(4, 1, figsize=(10, 9), sharex=True)
    for ax, (key, label) in zip(axes, (("cameraStep", "camera step"), ("rotationStepDeg", "rotation step (deg)"),
                                       ("focalY", "focal length fy (px)"), ("medianStaticDepth", "median static depth"))):
        ax.plot(series[key], lw=1)
        for j in data["joins"]:
            ax.axvline(j, color="r", lw=0.6, ls=":")
        ax.set_ylabel(label, fontsize=9)
    axes[-1].set_xlabel("frame (red: window joins)")
    fig.suptitle("D. seams")
    fig.tight_layout()
    fig.savefig(out / "seams.png", dpi=120)
    plt.close(fig)


def target_views(out: Path, data, full, scale=1 / 2):
    import cv2
    height, width = data["depths"].shape[1:]
    h, w = int(height * scale), int(width * scale)
    n = data["n"]
    rows = []
    colors_current = data["map_colors"] if data["map_colors"] is not None else np.full((len(data["map_points"]), 3), 200, np.uint8)
    colors_full = full["colors"] if full["colors"] is not None else np.full((len(full["points"]), 3), 200, np.uint8)
    for t in (0, n // 3, 2 * n // 3, n - 1):
        pose, k = data["target_poses"][t], data["target_k"][t]
        tiles = []
        for name, points, colors in (("current map", data["map_points"], colors_current),
                                     ("full (all frames)", full["points"], colors_full),
                                     ("causal (frames <= t)", full["points"][full["frames"] <= t], colors_full[full["frames"] <= t])):
            u, v, z, inside = project(points, pose, k, height, width, scale)
            _, image = zbuffer(u, v, z, inside, h, w, colors)
            image = np.ascontiguousarray(image[..., ::-1])
            cv2.putText(image, f"{name}, frame {t}", (6, 16), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (255, 255, 255), 1)
            tiles.append(image)
        rows.append(np.concatenate(tiles, axis=1))
    cv2.imwrite(str(out / "target_views.jpg"), np.concatenate(rows, axis=0), [cv2.IMWRITE_JPEG_QUALITY, 88])


# --------------------------------------------------------------------------- main

def run(prepared: Path, out: Path, *, target_camera=None, stride=12, plots=True):
    data = load_prepared(prepared, target_camera)
    n = data["n"]
    frames = list(range(0, n, stride))
    if frames[-1] != n - 1:
        frames.append(n - 1)
    print(f"{n} frames, {len(data['map_points'])} map points, joins at {data['joins']}", flush=True)

    cons = consistency(data, frames)
    print("A done", flush=True)
    full = full_map(data)
    print(f"full map: {full['voxels']} voxels from {full['observations']} observations", flush=True)
    comp = completeness(data, frames, {"current map": data["map_points"], "full map (every 2nd frame, uncapped)": full["points"]})
    print("B done", flush=True)
    cover = target_coverage(data, frames, data["map_points"], full)
    print("C done", flush=True)
    series, joins, focal_range, control = seams(data)

    mean = lambda values: float(np.mean(values)) if values else None
    report = {
        "kind": "longvideo-reconstruction-diagnostics-v1", "prepared": str(prepared), "frames": n,
        "joins": data["joins"], "sampledFrames": frames,
        "map": {"currentPoints": int(len(data["map_points"])), "fullMapVoxels": full["voxels"],
                "fullMapObservations": full["observations"], "voxelSize": full["voxel"],
                "currentShareOfFull": float(len(data["map_points"]) / max(full["voxels"], 1)),
                "currentPointsByOriginFrame": ({str(int(k)): int(v) for k, v in zip(*np.unique(data["map_origin"], return_counts=True))}
                                               if data["map_origin"] is not None else None),
                "manifestReport": data["manifest"].get("static_map_report")},
        "A_consistency": {"summary": summarize_consistency(cons, data["windows"]),
                          "agree": np.round(cons["agree"], 4).tolist(), "front": np.round(cons["front"], 4).tolist(),
                          "medianRelError": np.round(cons["median_rel_error"], 5).tolist()},
        "B_completeness": {"frames": frames, **comp, "means": {k: mean(v) for k, v in comp.items()}},
        "C_targetCoverage": {"frames": frames, **cover, "means": {k: mean(v) for k, v in cover.items()},
                             "nonCausalGainMean": mean([f - c for f, c in zip(cover["full"], cover["causal"])]),
                             "capLossMean": mean([f - c for f, c in zip(cover["full"], cover["current"])]),
                             "neverSeenMean": mean([1 - f for f in cover["full"]])},
        "D_seams": {"joins": joins, "controlRatioMedian": control, "focalRangeRelative": focal_range, "series": series},
        "alignmentFromManifest": [{k: a.get(k) for k in ("index", "scale", "inlier_fraction", "inlier_rmse_world",
                                                         "inlier_p95_world", "robust_extent_world",
                                                         "overlap_camera_position_median_world",
                                                         "overlap_camera_rotation_median_degrees")}
                                  for a in data["manifest"].get("alignment", [])],
    }
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(json.dumps(report, indent=1) + "\n")
    if plots:
        plot_all(out, data, cons, comp, frames, cover, frames, series)
        target_views(out, data, full)
    return report


def print_summary(report):
    a = report["A_consistency"]["summary"]
    c = report["C_targetCoverage"]
    m = report["map"]
    print(f"\nmap: current {m['currentPoints']} points = {100 * m['currentShareOfFull']:.0f}% of an uncapped map "
          f"({m['fullMapVoxels']} voxels)")
    print("A consistency (agree / free-space conflicts), by frame gap:")
    for gap, s in a["byFrameGap"].items():
        if s:
            print(f"   {gap:>7} frames: {100 * s['agreeMedian']:.0f}% / {100 * s['frontConflictMedian']:.1f}%  ({s['pairs']} pairs)")
    for key in ("sameWindow", "differentWindows"):
        s = a[key]
        if s:
            print(f"   {key:>17}: {100 * s['agreeMedian']:.0f}% / {100 * s['frontConflictMedian']:.1f}%")
    if a.get("byDepthBand"):
        edges = a.get("depthBandEdges") or [0, 0]
        print(f"   by depth band (near < {edges[0]:.1f} < mid < {edges[1]:.1f} < far), agree / conflicts per gap:")
        for name, gaps in a["byDepthBand"].items():
            print(f"   {name:>5}: " + ", ".join(f"{g} {100 * v['agree']:.0f}%/{100 * v['frontConflict']:.1f}%"
                                              for g, v in gaps.items()))
    if a.get("targetPixelError"):
        print(f"   in target-view pixels (target camera {a.get('targetBaselineMedian', 0):.2f} units from the source, "
              "median): median / p90 / within 1 px / within 2 px:")
        for gap, v in a["targetPixelError"].items():
            print(f"   {gap:>7} frames: {v['median']:.2f} / {v['p90']:.2f} px / {100 * v['within1px']:.0f}% / "
                  f"{100 * v['within2px']:.0f}%")
    print("B completeness (own static pixels reproduced): "
          + ", ".join(f"{k} {100 * v:.0f}%" for k, v in report["B_completeness"]["means"].items()))
    print("C target coverage: " + ", ".join(f"{k} {100 * v:.0f}%" for k, v in c["means"].items())
          + f"; non-causal gain {100 * c['nonCausalGainMean']:.1f} pts, cap loss {100 * c['capLossMean']:.1f} pts, "
            f"never seen {100 * c['neverSeenMean']:.0f}%")
    joins = report["D_seams"]["joins"]
    print(f"D seams: focal length varies {100 * report['D_seams']['focalRangeRelative']:.1f}% over the video; "
          "largest step in each overlap vs just outside it (camera / rotation / depth):")
    ratio = lambda entry, key: f"x{entry[key]['ratio']:.1f}" if entry.get(key, {}).get("ratio") else "-"
    control = report["D_seams"].get("controlRatioMedian") or {}
    fmt = lambda v: f"x{v:.1f}" if v else "-"
    print(f"   control, same statistic mid-window: {fmt(control.get('cameraStep'))} / "
          f"{fmt(control.get('rotationStepDeg'))} / {fmt(control.get('depthLogStep'))}")
    bumps = [f"{entry['overlap'][0]}-{entry['overlap'][1]} x{entry['speedBump']:.2f}" for entry in joins.values()
             if entry.get("speedBump")]
    if bumps:
        print("   smoothed camera speed, peak in overlap vs around it (1.0 = no bump): " + ", ".join(bumps))
    for j, entry in joins.items():
        print(f"   overlap {entry['overlap'][0]}-{entry['overlap'][1]}: {ratio(entry, 'cameraStep')} / "
              f"{ratio(entry, 'rotationStepDeg')} / {ratio(entry, 'depthLogStep')}, focal step "
              f"{100 * entry.get('focalLogStep', {}).get('value', 0):.2f}%")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--prepared", type=Path, required=True, help="a prepared long-video folder (<run>/preprocessed)")
    ap.add_argument("--output-dir", type=Path, required=True)
    ap.add_argument("--target-camera", type=Path, help="target cameras .npz (default: the folder's cameras_global.npz)")
    ap.add_argument("--stride", type=int, default=12, help="frame spacing of the sampled frames (default 12: 21 frames)")
    args = ap.parse_args(argv)
    os.environ.setdefault("OMP_NUM_THREADS", "4")
    try:
        report = run(args.prepared, args.output_dir, target_camera=args.target_camera, stride=args.stride)
    except (OSError, ValueError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    print_summary(report)
    print(f"\nwrote {args.output_dir}/report.json and the plots")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
