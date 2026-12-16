#!/usr/bin/env python3
"""Build our scene (scene.environment.json + scene.tracking.json + scale.json) from a Pi3X reconstruction.

    python scripts/scene/pi3_scene.py --recon <run>/recon_and_seg --scene-id my-clip --output-dir <dir> \\
        [--fps 23.976] [--source-video clip.mp4] [--first-source-frame 0] [--subject-label "the man in a tan jacket"]

Why
  Vista4D renders from Pi3X's reconstruction. Planning our camera in a second reconstruction (SpaTracker) meant
  two estimates of the same shot that had to be aligned: their lenses disagreed (15.4 vs 29.5 deg) and so did
  their proportions. Built from Pi3X itself, our scene IS Vista4D's world up to a known rotation and scale, so a
  camera planned here maps onto it exactly. Works for a 49-frame recon_and_seg folder and for a long video's
  global_reconstruction (any number of frames). No SpaTracker, no separate SAM 3 run: Pi3X's depth, cameras and
  person masks (Vista4D's own SAM 3 pass) are all it needs.

What it derives (all in Pi3X units; metres come from --human-height, as in scripts/scene/estimate_scale.py)
  source camera    cameras.npz, per frame, axes converted (OpenCV +Y down/+Z forward -> ours +Y up/-Z forward)
  floor and up     RANSAC + least squares on static points below the cameras, normal within 25 deg of the
                   cameras' mean down direction; the floor becomes y = 0 and its normal +Y
  walls            up to three vertical planes on the remaining static points (thin boxes, like the old scene)
  people           person-mask pixels x depth, per 2D component, robustly filtered and unprojected; components
                   linked over time into tracks; the longest/largest one is subject_1. Box: the visible extent;
                   its centre sits half a body depth behind the visible surface, along the view
  metres           metersPerUnit = human height / median head-top height above the floor, frames whose mask
                   touches the top of the picture excluded (head possibly cut)
Output files are the ones the SpaTracker pipeline wrote, so `npm run video:register`, the optimizer, the pin and
the Vista4D converter read them unchanged. Exit codes: 0 written, 4 no floor or no usable person (no scale), 2 bad input.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
from pathlib import Path

import numpy as np

SCHEMA = "1.0"
DEFAULT_HEIGHT_M = 1.75
BODY_DEPTH_M = 0.30          # front-to-back depth of a person; the visible surface alone has almost none
FLIP = np.diag([1.0, -1.0, -1.0])   # camera axes: OpenCV (+Y down, +Z forward) <-> ours (+Y up, -Z forward)


class Unavailable(Exception):
    """No floor or no person: the scene cannot be scaled to metres."""


# --------------------------------------------------------------------------- input

def read_depth(path: Path):
    if path.suffix == ".npy":
        return np.load(path).astype(np.float32)
    try:
        import OpenEXR
        file = OpenEXR.InputFile(str(path))
        window = file.header()["dataWindow"]
        width, height = window.max.x - window.min.x + 1, window.max.y - window.min.y + 1
        dtype = np.float16 if str(file.header()["channels"]["Y"].type) == "HALF" else np.float32
        data = np.frombuffer(file.channel("Y"), dtype=dtype).reshape(height, width).astype(np.float32)
        file.close()
        return data
    except ImportError:
        os.environ.setdefault("OPENCV_IO_ENABLE_OPENEXR", "1")
        import cv2
        data = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
        if data is None:
            raise ValueError(f"cannot read {path} (install OpenEXR or an OpenCV build with EXR support)")
        return (data[..., 0] if data.ndim == 3 else data).astype(np.float32)


def read_masks(folder: Path, count: int):
    import cv2
    files = sorted(folder.glob("*.png"))
    if len(files) != count:
        raise ValueError(f"{folder}: {len(files)} masks for {count} frames")
    return np.stack([cv2.imread(str(f), cv2.IMREAD_GRAYSCALE) > 127 for f in files])


def load_recon(recon: Path):
    with np.load(recon / "cameras.npz") as data:
        poses, intrinsics = data["cam_c2w"].astype(np.float64), data["intrinsics"].astype(np.float64)
    count = len(poses)
    depth_files = sorted((recon / "depths").glob("*.exr")) or sorted((recon / "depths").glob("*.npy"))
    if len(depth_files) != count:
        raise ValueError(f"{recon / 'depths'}: {len(depth_files)} depth maps for {count} cameras")
    depths = np.stack([read_depth(f) for f in depth_files])
    people = read_masks(recon / "dynamic_mask", count)
    sky = read_masks(recon / "sky_mask", count) if (recon / "sky_mask").is_dir() else np.zeros_like(people)
    fps = None
    video = recon / "video.mp4"
    if video.is_file():
        import cv2
        capture = cv2.VideoCapture(str(video))
        fps = capture.get(cv2.CAP_PROP_FPS) or None
        capture.release()
    return poses, intrinsics, depths, people, sky, fps


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


# --------------------------------------------------------------------------- geometry

def unproject(depth, pose, intrinsics, ys, xs):
    """Pixel centres to world points; Pi3X depth is z along the optical axis (as Morteza's geometry.py)."""
    z = depth[ys, xs].astype(np.float64)
    fx, fy, cx, cy = intrinsics
    camera = np.column_stack(((xs + 0.5 - cx) * z / fx, (ys + 0.5 - cy) * z / fy, z))
    return camera @ pose[:3, :3].T + pose[:3, 3]


def static_points(poses, intrinsics, depths, people, sky, *, stride=None, step=4, dilation=6):
    """Static surface points: person pixels (dilated), sky, invalid depth and depth edges excluded."""
    import cv2
    count, height, width = depths.shape
    stride = stride or max(1, count // 24)
    kernel = np.ones((2 * dilation + 1, 2 * dilation + 1), np.uint8)
    points, frames = [], []
    for i in range(0, count, stride):
        depth = depths[i]
        moving = cv2.dilate(people[i].astype(np.uint8), kernel).astype(bool)
        valid = np.isfinite(depth) & (depth > 0) & ~moving & ~sky[i]
        safe = np.where(valid, depth, 0)
        dy, dx = np.gradient(safe)
        valid &= np.maximum(np.abs(dx), np.abs(dy)) / np.maximum(safe, 1e-6) < 0.05
        ys, xs = np.mgrid[0:height:step, 0:width:step]
        keep = valid[ys, xs]
        ys, xs = ys[keep], xs[keep]
        far = np.percentile(depth[ys, xs], 97) if len(ys) else 0
        near = depth[ys, xs] <= far                          # drop the farthest 3% (horizon, residual sky)
        points.append(unproject(depth, poses[i], intrinsics[i], ys[near], xs[near]))
        frames.append(np.full(int(near.sum()), i))
    return np.concatenate(points), np.concatenate(frames)


def fit_plane(points, *, threshold, normal_ok, trials=600, seed=0):
    """RANSAC over planes whose unit normal passes `normal_ok`, then total least squares on the consensus."""
    if len(points) < 50:
        return None
    rng = np.random.default_rng(seed)
    best, best_count = None, 0
    triples = rng.integers(0, len(points), size=(trials, 3))
    for a, b, c in triples:
        n = np.cross(points[b] - points[a], points[c] - points[a])
        norm = np.linalg.norm(n)
        if norm < 1e-12:
            continue
        n = n / norm
        if not normal_ok(n):
            continue
        count = int((np.abs((points - points[a]) @ n) < threshold).sum())
        if count > best_count:
            best, best_count = (n, points[a]), count
    if best is None:
        return None
    n, centre = best
    for band in (threshold, 0.5 * threshold):      # TLS, then again on a tighter band (drops points of meeting planes)
        inliers = np.abs((points - centre) @ n) < band
        centre = points[inliers].mean(axis=0)
        _, _, vt = np.linalg.svd(points[inliers] - centre, full_matrices=False)
        n = vt[2] if normal_ok(vt[2]) else n
    inliers = np.abs((points - centre) @ n) < threshold
    rmse = float(np.sqrt(np.mean(((points[inliers] - centre) @ n) ** 2)))
    return {"normal": n, "point": centre, "inliers": inliers, "count": int(inliers.sum()), "rmse": rmse}


def environment_frame(up, floor_point, camera0):
    """Rotation R (rows = our x, y, z axes in Pi3X world) and origin o: p_env = R (p - o).

    +Y = floor normal (up), -Z = the first camera's forward direction on the floor, origin = the first camera's
    centre projected onto the floor (so y = height above the floor)."""
    up = up / np.linalg.norm(up)
    forward = camera0[:3, 2] - (camera0[:3, 2] @ up) * up
    if np.linalg.norm(forward) < 1e-6:
        raise Unavailable("the first camera looks straight up or down: no horizontal forward direction")
    forward /= np.linalg.norm(forward)
    z = -forward
    x = np.cross(up, z)
    R = np.stack([x, up, z])
    centre = camera0[:3, 3]
    origin = centre - ((centre - floor_point) @ up) * up
    return R, origin


def quaternion(matrix):
    """xyzw quaternion of a rotation matrix (Shepperd)."""
    m = np.asarray(matrix, np.float64)
    trace = np.trace(m)
    if trace > 0:
        s = math.sqrt(trace + 1.0) * 2
        q = [(m[2, 1] - m[1, 2]) / s, (m[0, 2] - m[2, 0]) / s, (m[1, 0] - m[0, 1]) / s, 0.25 * s]
    elif m[0, 0] > m[1, 1] and m[0, 0] > m[2, 2]:
        s = math.sqrt(1.0 + m[0, 0] - m[1, 1] - m[2, 2]) * 2
        q = [0.25 * s, (m[0, 1] + m[1, 0]) / s, (m[0, 2] + m[2, 0]) / s, (m[2, 1] - m[1, 2]) / s]
    elif m[1, 1] > m[2, 2]:
        s = math.sqrt(1.0 + m[1, 1] - m[0, 0] - m[2, 2]) * 2
        q = [(m[0, 1] + m[1, 0]) / s, 0.25 * s, (m[1, 2] + m[2, 1]) / s, (m[0, 2] - m[2, 0]) / s]
    else:
        s = math.sqrt(1.0 + m[2, 2] - m[0, 0] - m[1, 1]) * 2
        q = [(m[0, 2] + m[2, 0]) / s, (m[1, 2] + m[2, 1]) / s, 0.25 * s, (m[1, 0] - m[0, 1]) / s]
    q = np.array(q)
    q /= np.linalg.norm(q)
    return (q if q[3] >= 0 else -q).tolist()


def plane_box(points_env, normal_env, role, thickness):
    """A thin box over a plane's inliers (env coordinates): position, rotation (xyzw), scale."""
    n = normal_env / np.linalg.norm(normal_env)
    if role == "floor":
        a, b = np.array([1.0, 0, 0]), np.array([0, 0, 1.0])
        axes = np.stack([a, n, b])                     # box local x, y (= normal), z
    else:
        h = np.array([0, 1.0, 0])
        a = np.cross(h, n)
        a /= np.linalg.norm(a)
        axes = np.stack([a, h, np.cross(a, h)])        # local z along the normal
    local = (points_env - points_env.mean(axis=0)) @ axes.T
    low, high = np.percentile(local, 2, axis=0), np.percentile(local, 98, axis=0)
    centre = points_env.mean(axis=0) + ((low + high) / 2) @ axes
    size = high - low
    thin = 1 if role == "floor" else 2
    size[thin] = max(float(thickness), 1e-3)      # a display/collision proxy: the fit's noise, not the inlier spread
    return centre, quaternion(axes.T), size


# --------------------------------------------------------------------------- people

def person_observations(poses, intrinsics, depths, people, R, origin, *, min_pixels=150):
    """Per frame and per 2D mask component: robust env-space stats of the visible person surface."""
    import cv2
    count, height, width = depths.shape
    observations = []
    for i in range(count):
        labels_count, labels, stats, _ = cv2.connectedComponentsWithStats(people[i].astype(np.uint8), connectivity=8)
        frame = []
        for label in range(1, labels_count):
            area = int(stats[label, cv2.CC_STAT_AREA])
            if area < min_pixels:
                continue
            component = labels == label
            # all mask pixels: the extent matters (eroding would shrink the box); edge pixels whose depth belongs to
            # the background are removed by the depth filter below instead
            depth = depths[i]
            ys, xs = np.where(component & np.isfinite(depth) & (depth > 0))
            if len(ys) < 50:
                continue
            z = depth[ys, xs]
            med = np.median(z)
            mad = np.median(np.abs(z - med)) * 1.4826
            keep = np.abs(z - med) <= max(3 * mad, 0.05 * med)
            world = unproject(depth, poses[i], intrinsics[i], ys[keep], xs[keep])
            env = (world - origin) @ R.T
            top_rows = int(stats[label, cv2.CC_STAT_TOP])
            frame.append({
                "frame": i, "area": area, "points": len(env),
                "low": np.percentile(env, 1, axis=0), "high": np.percentile(env, 99, axis=0),
                "median": np.median(env, axis=0), "topY": float(np.percentile(env[:, 1], 99.5)),
                "headClipped": top_rows <= 1,
                "camera": (poses[i][:3, 3] - origin) @ R.T,
            })
        observations.append(frame)
    return observations


def link_tracks(observations, *, max_jump):
    """Greedy nearest-neighbour linking of components over frames (env median position)."""
    tracks = []
    for frame in observations:
        if not frame:
            continue
        current = frame[0]["frame"]
        free = list(range(len(frame)))
        for track in sorted(tracks, key=lambda t: -len(t)):
            last = track[-1]
            if not free or current - last["frame"] > 6 or last["frame"] == current:
                continue
            distances = [np.linalg.norm(frame[j]["median"] - last["median"]) for j in free]
            j = int(np.argmin(distances))
            if distances[j] <= max_jump:
                track.append(frame[free.pop(j)])
        for j in free:
            tracks.append([frame[j]])
    return tracks


def smooth(times, values, radius):
    """Local linear fit within +-radius seconds (keeps motion, removes per-frame depth noise)."""
    out = np.empty_like(values)
    for i, t in enumerate(times):
        near = np.abs(times - t) <= radius
        if near.sum() < 3:
            out[i] = values[i]
            continue
        A = np.column_stack([np.ones(near.sum()), times[near] - t])
        coef, *_ = np.linalg.lstsq(A, values[near], rcond=None)
        out[i] = coef[0]
    return out


def subject_track(track, times, fps, body_depth_units):
    """Keyframed box centre and a constant box size for one person track."""
    frames = np.array([o["frame"] for o in track])
    t = times[frames]
    low = np.array([o["low"] for o in track])
    high = np.array([o["high"] for o in track])
    median = np.array([o["median"] for o in track])
    camera = np.array([o["camera"] for o in track])
    size = np.median(high - low, axis=0)
    size[2] = max(float(size[2]), body_depth_units)
    size[0] = max(float(size[0]), 0.5 * body_depth_units)
    # centre: horizontally half a body depth behind the visible surface, along the camera->person direction
    ray = median - camera
    ray[:, 1] = 0
    ray /= np.maximum(np.linalg.norm(ray, axis=1, keepdims=True), 1e-9)
    centre = np.column_stack([median[:, 0], (low[:, 1] + high[:, 1]) / 2, median[:, 2]]) + ray * (size[2] / 2)
    centre = smooth(t, centre, radius=max(0.13, 1.5 / fps))
    return frames, t, centre, size


# --------------------------------------------------------------------------- the scene

def build(recon: Path, scene_id: str, *, fps=None, source_video=None, first_source_frame=0,
          human_height=DEFAULT_HEIGHT_M, subject_label=None):
    poses, intrinsics, depths, people, sky, video_fps = load_recon(recon)
    count, height, width = depths.shape
    fps = float(fps or video_fps or 24.0)
    warnings = [] if (fps or video_fps) else ["no fps given and no video.mp4 in the reconstruction: 24 fps assumed"]
    times = np.arange(count) / fps

    statics, _ = static_points(poses, intrinsics, depths, people, sky)
    scene_depth = float(np.median(depths[np.isfinite(depths) & (depths > 0)]))
    down = poses[:, :3, 1].mean(axis=0)
    down /= np.linalg.norm(down)
    centre = poses[:, :3, 3].mean(axis=0)
    below = statics[(statics - centre) @ down > 0.05 * scene_depth]
    floor = fit_plane(below, threshold=0.008 * scene_depth, normal_ok=lambda n: abs(n @ down) > math.cos(math.radians(25)))
    if floor is None or floor["count"] < 0.05 * len(below):
        raise Unavailable("no floor plane found below the cameras (needed for the up direction and the metres)")
    up = -floor["normal"] if floor["normal"] @ down > 0 else floor["normal"]
    R, origin = environment_frame(up, floor["point"], poses[0])
    env = (statics - origin) @ R.T

    # walls: vertical planes among the static points above the floor
    walls = []
    remaining = env[env[:, 1] > 0.02 * scene_depth]
    for k in range(3):
        wall = fit_plane(remaining, threshold=0.008 * scene_depth, seed=k + 1,
                         normal_ok=lambda n: abs(n[1]) < math.sin(math.radians(15)))
        if wall is None or wall["count"] < max(200, 0.08 * len(remaining)):
            break
        walls.append((remaining[wall["inliers"]], wall))
        remaining = remaining[~wall["inliers"]]

    observations = person_observations(poses, intrinsics, depths, people, R, origin)
    tracks = [t for t in link_tracks(observations, max_jump=0.15 * scene_depth) if len(t) >= max(3, 0.3 * count)]
    if not tracks:
        raise Unavailable("no person seen in at least 30% of the frames")
    tracks.sort(key=lambda t: (-len(t), -np.mean([o["area"] for o in t])))

    # metres: head-top height above the floor (y), frames with a possibly cut head excluded
    tops = [o["topY"] for o in tracks[0] if not o["headClipped"] and o["topY"] > 0]
    if len(tops) < max(3, 0.3 * len(tracks[0])):
        raise Unavailable("the main person's head is cut by the top of the picture in most frames")
    median_top = float(np.median(tops))
    meters_per_unit = human_height / median_top
    spread = (np.percentile(tops, 90) - np.percentile(tops, 10)) / 2 / median_top
    if spread > 0.15:
        warnings.append(f"head-top height varies by +-{100 * spread:.0f}% between frames: the scale is uncertain")

    subjects = []
    for index, track in enumerate(tracks, start=1):
        frames, t, centre_env, size = subject_track(track, times, fps, BODY_DEPTH_M / meters_per_unit)
        label = (subject_label if index == 1 and subject_label else
                 "Main person" if index == 1 else f"Person {index}")
        subjects.append({"id": f"subject_{index}", "label": label, "frames": frames, "t": t, "centre": centre_env,
                         "size": size, "observations": len(track)})

    camera_env = (poses[:, :3, 3] - origin) @ R.T
    camera_rot = np.einsum("ij,njk,kl->nil", R, poses[:, :3, :3], FLIP)
    return {
        "count": count, "width": width, "height": height, "fps": fps, "times": times, "R": R, "origin": origin,
        "poses": poses, "intrinsics": intrinsics, "camera_env": camera_env, "camera_rot": camera_rot,
        "floor": floor, "floor_points": env[np.abs(env[:, 1]) < 0.008 * scene_depth], "walls": walls,
        "subjects": subjects, "meters_per_unit": meters_per_unit, "median_top": median_top, "tops": tops,
        "spread": spread, "human_height": human_height, "warnings": warnings, "scene_depth": scene_depth,
        "static_env": env, "first_source_frame": first_source_frame, "source_video": source_video,
        "recon": recon, "scene_id": scene_id,
    }


def r9(value):
    return [round(float(v), 9) for v in value]


def environment_document(scene):
    env_id = f"video_{scene['scene_id']}"
    entities, anchors = [], []
    floor_pts = scene["floor_points"]
    if len(floor_pts) > 50:
        c, q, s = plane_box(floor_pts, np.array([0, 1.0, 0]), "floor", 2 * scene["floor"]["rmse"])
        entities.append({"id": "static_floor", "label": "Estimated observed floor/support plane",
                         "transform": {"space": "world", "position": r9(c), "rotation": r9(q), "scale": r9(s)},
                         "visual": {"type": "primitive", "shape": "box", "params": {"size": [1, 1, 1]}, "color": "#77746c"},
                         "bounds": {"type": "box", "min": [-0.5, -0.5, -0.5], "max": [0.5, 0.5, 0.5]},
                         "layout": {"role": "floor", "purpose": "Pi3X static points; RANSAC floor; thickness is a display proxy"}})
    for k, (points, wall) in enumerate(scene["walls"], start=1):
        normal_env = scene["R"] @ wall["normal"]
        c, q, s = plane_box(points, normal_env, "wall", 2 * wall["rmse"])
        entities.append({"id": f"static_wall_{k}", "label": f"Estimated observed wall plane {k}",
                         "transform": {"space": "world", "position": r9(c), "rotation": r9(q), "scale": r9(s)},
                         "visual": {"type": "primitive", "shape": "box", "params": {"size": [1, 1, 1]}, "color": "#737c89"},
                         "bounds": {"type": "box", "min": [-0.5, -0.5, -0.5], "max": [0.5, 0.5, 0.5]},
                         "layout": {"role": "wall", "purpose": "Pi3X static points; RANSAC vertical plane; thickness is a display proxy"}})
    for subject in scene["subjects"]:
        keyframes = [{"t": round(float(t), 9), "value": r9(c)} for t, c in zip(subject["t"], subject["centre"])]
        entities.append({"id": subject["id"], "label": subject["label"],
                         "transform": {"space": "world",
                                       "position": {"interpolation": "linear", "extrapolation": "hold", "keyframes": keyframes},
                                       "rotation": [0.0, 0.0, 0.0, 1.0],
                                       "scale": {"interpolation": "step", "extrapolation": "hold",
                                                 "keyframes": [{"t": 0.0, "value": r9(subject["size"])}]}},
                         "visual": {"type": "primitive", "shape": "box", "params": {"size": [1, 1, 1]}, "color": "#efb564"},
                         "bounds": {"type": "box", "min": [-0.5, -0.5, -0.5], "max": [0.5, 0.5, 0.5]},
                         "layout": {"role": "subject", "purpose": "Pi3X person mask x depth; visible extent, centre half a body depth behind"}})
        anchors.append({"id": f"{subject['id']}_center", "entityId": subject["id"], "label": subject["label"],
                        "localAnchor": [0, 0, 0], "localBounds": {"type": "box", "min": [-0.5, -0.5, -0.5], "max": [0.5, 0.5, 0.5]}})
    extent = float(np.percentile(np.abs(scene["static_env"][:, [0, 2]]), 95)) * 2
    first = scene["camera_env"][0]
    target = scene["subjects"][0]["centre"][0]
    return {
        "schemaVersion": SCHEMA, "kind": "environment", "id": env_id, "promptExampleId": env_id,
        "prompt": f"RELATIVE-SCALE Pi3X reconstruction of {scene['scene_id']}",
        "clock": {"durationSeconds": round(scene["count"] / scene["fps"], 9), "timeDomain": "playback",
                  "fpsHint": round(scene["fps"], 9)},
        "coordinates": {"handedness": "right", "upAxis": "+Y", "cameraForwardAxis": "-Z", "lengthUnit": "meter",
                        "rotationOrder": "quaternion-xyzw", "metricScale": {"status": "relative"}},
        "evaluation": {"distanceMetric": "boundsSurface", "epsilon": 0.001},
        "world": {"profile": "studio", "background": "#121a24",
                  "overviewCamera": {"position": r9(first + np.array([extent * 0.4, extent * 0.3, extent * 0.2])),
                                     "target": r9(target)},
                  "grid": {"size": round(extent, 9), "divisions": 20},
                  "ground": {"y": 0.0, "size": [round(extent, 9)] * 2, "render": False, "continuation": "none",
                             "details": "authored", "surface": "concrete"}},
        "entities": entities, "semanticAnchors": anchors,
    }


def tracking_document(scene):
    R, origin = scene["R"], scene["origin"]
    to_env = np.eye(4)
    to_env[:3, :3] = R
    to_env[:3, 3] = -R @ origin
    samples = []
    for i in range(scene["count"]):
        fx, fy, cx, cy = scene["intrinsics"][i]
        c2w = np.eye(4)
        c2w[:3, :3] = scene["camera_rot"][i]
        c2w[:3, 3] = scene["camera_env"][i]
        samples.append({
            "sampledFrame": i, "sourceFrameIndex": scene["first_source_frame"] + i,
            "sourceFrame": scene["first_source_frame"] + i, "t": round(float(scene["times"][i]), 9),
            "position": r9(scene["camera_env"][i]), "rotation": r9(quaternion(scene["camera_rot"][i])),
            "cameraToWorld": [r9(row) for row in c2w],
            "intrinsicsMatrix": [[round(fx, 9), 0.0, round(cx, 9)], [0.0, round(fy, 9), round(cy, 9)], [0.0, 0.0, 1.0]],
            "intrinsics": {"fx": round(fx, 9), "fy": round(fy, 9), "cx": round(cx, 9), "cy": round(cy, 9),
                           "imageSize": [scene["width"], scene["height"]]},
        })
    floor = scene["floor"]
    floor_normal_env = R @ (floor["normal"] if floor["normal"] @ R[1] > 0 else -floor["normal"])
    return {
        "schemaVersion": SCHEMA, "kind": "selected-video-scene-tracking", "environmentId": f"video_{scene['scene_id']}",
        "source": {"width": scene["width"], "height": scene["height"], "frames": scene["count"], "fps": scene["fps"],
                   "inferenceWidth": scene["width"], "inferenceHeight": scene["height"],
                   "video": str(scene["source_video"]) if scene["source_video"] else None},
        "sourceFrameIndices": [scene["first_source_frame"] + i for i in range(scene["count"])],
        "timestampsSeconds": [round(float(t), 9) for t in scene["times"]],
        "scale": {"status": "relative-unscaled", "coordinateUnit": "pi3x-world-unit"},
        "coordinates": {"trackerWorldToEnvironment": [r9(row) for row in to_env],
                        "environmentToTrackerWorld": [r9(row) for row in np.linalg.inv(to_env)],
                        "trackerConvention": "+X right,+Y down,+Z forward (Pi3X/OpenCV world)",
                        "environmentConvention": "+X right,+Y up,-Z forward; floor y = 0"},
        "cameraTrajectory": {"id": "capture-camera", "poseConvention": "cameraToWorld",
                             "intrinsicsConvention": "OpenCV pixels of the Pi3X reconstruction", "samples": samples},
        "tracks": [{"subjectId": k, "trackId": s["id"], "entityId": s["id"], "label": s["label"], "type": "human",
                    "lifecycle": {"birthFrame": int(s["frames"][0]), "birthT": round(float(s["t"][0]), 9)},
                    "observedFrames": int(s["observations"])} for k, s in enumerate(scene["subjects"], start=1)],
        "staticGeometry": [{"entityId": "static_floor", "role": "floor", "evidence": {
            "status": "supported-plane-estimate", "method": "RANSAC (normal within 25 deg of the cameras' down) + TLS",
            "inlierPoints": floor["count"], "orthogonalRmse": floor["rmse"], "normal": r9(floor_normal_env)}}]
            + [{"entityId": f"static_wall_{k}", "role": "wall", "evidence": {
                "status": "supported-plane-estimate", "method": "RANSAC (vertical normal) + TLS",
                "inlierPoints": w["count"], "orthogonalRmse": w["rmse"]}} for k, (_, w) in enumerate(scene["walls"], start=1)],
        "provenance": {"method": "pi3x-scene (scripts/scene/pi3_scene.py)", "recon": str(scene["recon"]),
                       "reconCamerasSha256": sha256(scene["recon"] / "cameras.npz")},
    }


def scale_document(scene):
    return {"schemaVersion": SCHEMA, "kind": "sceneScaleEstimate", "status": "estimated",
            "metersPerUnit": scene["meters_per_unit"], "method": "head-top-above-floor (Pi3X)",
            "assumedAdultHeightMeters": scene["human_height"],
            "floor": {"status": "supported-plane-estimate", "inlierPoints": scene["floor"]["count"]},
            "subjects": [{"entityId": "subject_1", "framesUsed": len(scene["tops"]),
                          "medianHeadTopUnits": scene["median_top"], "relativeSpread": scene["spread"]}],
            "cameraHeightMetersAtStart": float(scene["camera_env"][0][1] * scene["meters_per_unit"]),
            "warnings": scene["warnings"]}


def write_ply(path: Path, points):
    points = points[:: max(1, len(points) // 200000)].astype(np.float32)
    with open(path, "wb") as f:
        f.write(f"ply\nformat binary_little_endian 1.0\nelement vertex {len(points)}\n"
                "property float x\nproperty float y\nproperty float z\nend_header\n".encode())
        f.write(points.tobytes())


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--recon", type=Path, required=True, help="recon_and_seg or global_reconstruction folder")
    ap.add_argument("--scene-id", required=True)
    ap.add_argument("--output-dir", type=Path, required=True)
    ap.add_argument("--fps", type=float, help="frame rate of the reconstructed frames (default: its video.mp4, else 24)")
    ap.add_argument("--source-video", help="recorded as the scene's source video")
    ap.add_argument("--first-source-frame", type=int, default=0, help="source-video frame of reconstruction frame 0")
    ap.add_argument("--subject-label", help="label of the main person (what the director's 'him/her' binds to)")
    ap.add_argument("--human-height", type=float, default=DEFAULT_HEIGHT_M)
    args = ap.parse_args(argv)
    if not 1.4 <= args.human_height <= 2.1:
        print("--human-height must be between 1.4 and 2.1 m", file=sys.stderr)
        return 2
    try:
        scene = build(args.recon, args.scene_id, fps=args.fps, source_video=args.source_video,
                      first_source_frame=args.first_source_frame, human_height=args.human_height,
                      subject_label=args.subject_label)
    except Unavailable as exc:
        print(f"no scene: {exc}", file=sys.stderr)
        return 4
    except (OSError, ValueError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    out = args.output_dir
    out.mkdir(parents=True, exist_ok=True)
    (out / "scene.environment.json").write_text(json.dumps(environment_document(scene), indent=2) + "\n")
    (out / "scene.tracking.json").write_text(json.dumps(tracking_document(scene), indent=2) + "\n")
    (out / "scale.json").write_text(json.dumps(scale_document(scene), indent=2) + "\n")
    write_ply(out / "static_points.ply", scene["static_env"])
    m = scene["meters_per_unit"]
    s1 = scene["subjects"][0]
    distance = np.linalg.norm((s1["centre"][0] - scene["camera_env"][s1["frames"][0]])[[0, 2]]) * m
    print(f"scene {args.scene_id}: {scene['count']} frames at {scene['fps']:.3f} fps, {len(scene['subjects'])} person(s), "
          f"{len(scene['walls'])} wall(s); {m:.3f} m per Pi3X unit; camera {scene['camera_env'][0][1] * m:.2f} m above "
          f"the floor, {distance:.2f} m from {s1['label']} at the start")
    for w in scene["warnings"]:
        print("WARNING:", w)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
