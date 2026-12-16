#!/usr/bin/env python3
"""Optimizer trajectory -> Vista4D target cameras (the .npz that `run_pianist.py --camera-path` imports).

    python3 scripts/vista4d/trajectory_to_vista4d.py \
        --scene-dir video/the-pianist --trajectory video/the-pianist/shots/<shot>/trajectory.json \
        --recon <vista4d run>/recon_and_seg --start 3.0 --output out/<shot>/cameras_tfc.npz [--preview out/<shot>/align.png]

Two coordinate systems describe the same physical source camera:
  * ours: the environment (+Y up, camera looks -Z, metres), source camera in source/scene.tracking.json;
  * Vista4D's: the Pi3X reconstruction of the clip (OpenCV axes: +X right, +Y down, +Z forward), first camera =
    identity, arbitrary scale, in recon_and_seg/cameras.npz.
One similarity G (rotation Rg, scale k, translation tg) maps ours onto Pi3X's:
  * Rg and tg are fixed by frame 0, so a pinned trajectory starts exactly on the reconstruction's first camera
    (run_pianist.py requires that bit-exactly);
  * k comes from Pi3X depth inside the person mask against our subject's distance (default; it keeps the subject
    where Pi3X's point cloud has him), or from the two source-camera paths (least squares) when there is no subject or
    depth. Both are reported; they disagree when Pi3X's lens estimate differs from ours.
Default (`--alignment follow-source`): the target's offset from our source camera, in the source camera's own frame and
scaled by k, is applied to Pi3X's source camera of the same frame (c2w_i = A_i . S_k(B_i^-1 . T_i)), as Vista4D's
make_camera.py "follow-source" mode does. Pi3X's own record of the source motion is kept, so a scale that fits the
subject but not the camera travel causes no drift. `--alignment global` maps the whole path with one similarity
c2w = G . (E(t) . diag(1,-1,-1)); both give the same cameras when the two reconstructions agree.

run_pianist.py also requires the reconstruction's intrinsics bit-exactly. The lens, by the image-size change the plan's
fov makes against the start lens, tan(fov0/2)/tan(fov/2):
  default        up to --lens-tolerance (2%): the start lens is held, with a warning (an invisible numerical wobble);
                 more: refused (a real zoom: decide with one of the two flags)
  --lock-lens    always hold the start lens (position and rotation only come from the plan)
  --allow-zoom   scale fx, fy by that factor (run_pianist_zoom.py accepts it; render_single.py renders it)
The report (alignment, residuals, pin error, warnings) is written next to the .npz with the same stem, which
run_pianist.py records as the camera's provenance.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path

import numpy as np

FLIP = np.diag([1.0, -1.0, -1.0])  # environment camera axes <-> OpenCV camera axes
FRAMES = 49


# --------------------------------------------------------------------------- small maths

def quat_to_matrix(q):
    x, y, z, w = (float(v) for v in q)
    n = math.sqrt(x * x + y * y + z * z + w * w)
    x, y, z, w = x / n, y / n, z / n, w / n
    return np.array([
        [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
        [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
        [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
    ])


def slerp(q0, q1, s):
    q0 = np.asarray(q0, float) / np.linalg.norm(q0)
    q1 = np.asarray(q1, float) / np.linalg.norm(q1)
    dot = float(np.dot(q0, q1))
    if dot < 0:
        q1, dot = -q1, -dot
    if dot > 0.9995:
        q = q0 + s * (q1 - q0)
    else:
        theta = math.acos(min(1.0, dot))
        q = (math.sin((1 - s) * theta) * q0 + math.sin(s * theta) * q1) / math.sin(theta)
    return q / np.linalg.norm(q)


def quintic_hermite(t0, t1, p0, v0, a0, p1, v1, a1, t):
    h = t1 - t0
    s = (t - t0) / h
    s3, s4, s5 = s ** 3, s ** 4, s ** 5
    h00 = 1 - 10 * s3 + 15 * s4 - 6 * s5
    h10 = s - 6 * s3 + 8 * s4 - 3 * s5
    h20 = 0.5 * s * s - 1.5 * s3 + 1.5 * s4 - 0.5 * s5
    h01 = 10 * s3 - 15 * s4 + 6 * s5
    h11 = -4 * s3 + 7 * s4 - 3 * s5
    h21 = 0.5 * s3 - s4 + 0.5 * s5
    return h00 * p0 + h10 * h * v0 + h20 * h * h * a0 + h01 * p1 + h11 * h * v1 + h21 * h * h * a1


def angle_degrees(R):
    """Rotation angle of R. ||R - I||_F = 2*sqrt(2)*sin(angle/2) stays accurate near 0, unlike acos of the trace."""
    return math.degrees(2 * math.asin(min(1.0, float(np.linalg.norm(np.asarray(R) - np.eye(3))) / (2 * math.sqrt(2)))))


def pose(R, c):
    T = np.eye(4)
    T[:3, :3], T[:3, 3] = R, c
    return T


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --------------------------------------------------------------------------- inputs

class Trajectory:
    """CameraTrajectoryV1 (the optimizer's trajectory.json), sampled with its declared interpolation.
    Same rules as scripts/ttm/prepare_optimizer_view.py, so TTM and Vista4D see the same camera."""

    def __init__(self, document):
        if document.get("kind") != "cameraTrajectory":
            raise ValueError("not a CameraTrajectoryV1 document")
        if document["orientation"]["mode"] != "quaternion":
            raise ValueError("only quaternion orientation is supported")
        samples = document["samples"]
        if any(s.get("cutBefore") for s in samples):
            raise ValueError("trajectories with cuts need one Vista4D clip per cut")
        self.t = np.array([s["t"] for s in samples], float)
        if len(self.t) < 2 or not np.all(np.diff(self.t) > 0):
            raise ValueError("need at least two samples with strictly increasing times")
        default_fov = document.get("intrinsics", {}).get("fovYDegrees", 50.0)
        self.p = np.array([s["position"] for s in samples], float)
        self.q = np.array([s["rotation"] for s in samples], float)
        self.fov = np.array([s.get("fovYDegrees", default_fov) for s in samples], float)
        self.v = np.array([s.get("positionVelocity", [np.nan] * 3) for s in samples], float)
        self.a = np.array([s.get("positionAcceleration", [np.nan] * 3) for s in samples], float)
        declared = document.get("interpolation", {}).get("position", "linear")
        self.hermite = declared == "quinticHermite" and np.isfinite(self.v).all() and np.isfinite(self.a).all()

    def at(self, time):
        time = float(np.clip(time, self.t[0], self.t[-1]))
        i = int(np.clip(np.searchsorted(self.t, time, side="right") - 1, 0, len(self.t) - 2))
        s = (time - self.t[i]) / (self.t[i + 1] - self.t[i])
        if self.hermite:
            p = quintic_hermite(self.t[i], self.t[i + 1], self.p[i], self.v[i], self.a[i],
                                self.p[i + 1], self.v[i + 1], self.a[i + 1], time)
        else:
            p = (1 - s) * self.p[i] + s * self.p[i + 1]
        return p, quat_to_matrix(slerp(self.q[i], self.q[i + 1], s)), float((1 - s) * self.fov[i] + s * self.fov[i + 1])


class SourceCamera:
    """The measured source camera in environment metres (tracking positions x metersPerTrackerUnitApplied)."""

    def __init__(self, scene_dir: Path):
        registry = json.loads((scene_dir / "scene.json").read_text())
        self.scene_id = registry.get("sceneId")
        self.metres_per_unit = float(registry.get("metersPerTrackerUnitApplied", 1.0))
        tracking = json.loads((scene_dir / "source" / "scene.tracking.json").read_text())
        samples = tracking["cameraTrajectory"]["samples"]
        self.t = np.array([s["t"] for s in samples], float)
        self.frames = [s.get("sourceFrame", s.get("sourceFrameIndex")) for s in samples]
        self.p = np.array([s["position"] for s in samples], float) * self.metres_per_unit
        self.q = np.array([s["rotation"] for s in samples], float)
        self.fov = np.array([fov_y(s.get("intrinsics")) for s in samples], float)
        # a scene built by scripts/scene/pi3_scene.py records the cameras.npz it came from
        self.recon_cameras_sha256 = (tracking.get("provenance") or {}).get("reconCamerasSha256")

    def fov_at(self, time):
        """Vertical field of view (deg) of the nearest source sample; nan when the tracking has no intrinsics."""
        return float(self.fov[int(np.abs(self.t - time).argmin())])

    def time_of_frame(self, frame):
        if frame not in self.frames:
            raise ValueError(f"source frame {frame} has no camera sample in scene.tracking.json")
        return float(self.t[self.frames.index(frame)])

    def at(self, time):
        if time < self.t[0] - 1e-6 or time > self.t[-1] + 1e-6:
            raise ValueError(f"t={time:.3f}s is outside the measured source camera {self.t[0]:.3f}..{self.t[-1]:.3f}s")
        time = float(np.clip(time, self.t[0], self.t[-1]))
        i = int(np.clip(np.searchsorted(self.t, time, side="right") - 1, 0, len(self.t) - 2))
        s = (time - self.t[i]) / (self.t[i + 1] - self.t[i])
        return (1 - s) * self.p[i] + s * self.p[i + 1], quat_to_matrix(slerp(self.q[i], self.q[i + 1], s))


def fov_y(intrinsics):
    """Vertical field of view (deg) from {fy, imageSize:[w,h]} or {fy, cy}. Vista4D crops wide frames to 16:9 by
    columns, so the vertical field of view is what both reconstructions must agree on."""
    if not intrinsics or "fy" not in intrinsics:
        return float("nan")
    height = intrinsics["imageSize"][1] if "imageSize" in intrinsics else 2 * intrinsics["cy"]
    return math.degrees(2 * math.atan(0.5 * height / intrinsics["fy"]))


def keyframed(value, time):
    """Environment transform field: a fixed list or {keyframes:[{t,value}]} (linear, held at the ends)."""
    if isinstance(value, list):
        return np.asarray(value, float)
    keys = value["keyframes"]
    ts = np.array([k["t"] for k in keys], float)
    vs = np.array([k["value"] for k in keys], float)
    if len(ts) == 1 or value.get("interpolation") == "step":
        return vs[max(0, int(np.searchsorted(ts, time, side="right")) - 1)]
    return np.array([np.interp(time, ts, vs[:, a]) for a in range(vs.shape[1])])


def load_subject(scene_dir: Path, subject_id: str | None):
    env_dir = scene_dir / "environment"
    manifest = env_dir / "manifest.json"
    names = [json.loads(manifest.read_text()).get("environment")] if manifest.is_file() else []
    candidates = [env_dir / n for n in names if n] + sorted(env_dir.glob("*.json"))
    for path in candidates:
        if path.name == "manifest.json" or not path.is_file():
            continue
        document = json.loads(path.read_text())
        for entity in document.get("entities", []):
            role = entity.get("layout", {}).get("role")
            if (subject_id and entity["id"] == subject_id) or (not subject_id and role == "subject"):
                return entity
    return None


def read_depth(path: Path):
    try:
        import OpenEXR  # Vista4D's own reader (its venv has it)
        file = OpenEXR.InputFile(str(path))
        window = file.header()["dataWindow"]
        width, height = window.max.x - window.min.x + 1, window.max.y - window.min.y + 1
        channel = file.header()["channels"]["Y"].type
        dtype = np.float16 if str(channel) == "HALF" else np.float32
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


def load_recon(recon: Path):
    with np.load(recon / "cameras.npz") as data:
        poses, intrinsics = data["cam_c2w"], data["intrinsics"]
    fps = None
    video = recon / "video.mp4"
    if video.is_file():
        try:
            import cv2
            capture = cv2.VideoCapture(str(video))
            fps = capture.get(cv2.CAP_PROP_FPS) or None
            capture.release()
        except ImportError:
            pass
    return poses, intrinsics, fps


# --------------------------------------------------------------------------- alignment

def to_cv(R_env, c):
    return pose(R_env @ FLIP, c)


def path_scale(A, B, Rg):
    """Least-squares k with (cA - mean) ~ k Rg (cB - mean); also how far each camera travelled."""
    cA, cB = A[:, :3, 3], B[:, :3, 3]
    X = (Rg @ (cB - cB.mean(0)).T).T
    Y = cA - cA.mean(0)
    travel_B = float(np.linalg.norm(np.diff(cB, axis=0), axis=1).sum())
    travel_A = float(np.linalg.norm(np.diff(cA, axis=0), axis=1).sum())
    denominator = float((X * X).sum())
    k = float((X * Y).sum() / denominator) if denominator > 0 else float("nan")
    return k, travel_A, travel_B


def depth_scale(recon: Path, B, intrinsics, subject, times, every=4):
    """k from Pi3X depth inside the person mask vs our subject's distance (box centre minus half its depth)."""
    if subject is None or not (recon / "depths").is_dir() or not (recon / "dynamic_mask").is_dir():
        return None
    import cv2
    depth_files = sorted((recon / "depths").glob("*.exr"))
    mask_files = sorted((recon / "dynamic_mask").glob("*.png"))
    if len(depth_files) < len(B) or len(mask_files) < len(B):
        return None
    ratios = []
    for i in range(0, len(B), every):
        mask = cv2.imread(str(mask_files[i]), cv2.IMREAD_GRAYSCALE) > 127
        mask = cv2.erode(mask.astype(np.uint8), np.ones((5, 5), np.uint8)).astype(bool)
        depth = read_depth(depth_files[i])
        values = depth[mask & np.isfinite(depth) & (depth > 0)]
        if values.size < 50:
            continue
        centre = keyframed(subject["transform"]["position"], times[i])
        size = keyframed(subject["transform"]["scale"], times[i])
        R, c = B[i][:3, :3], B[i][:3, 3]
        z = float((R.T @ (centre - c))[2])  # OpenCV camera: +Z forward
        surface = z - 0.5 * float(min(size[0], size[2]))
        if surface > 0:
            ratios.append(float(np.median(values)) / surface)
    if not ratios:
        return None
    return {"k": float(np.median(ratios)), "spread": float(np.ptp(ratios)), "frames": len(ratios)}


def residuals(A, B, Rg, k, tg):
    rot = [angle_degrees(A[i][:3, :3].T @ Rg @ B[i][:3, :3]) for i in range(len(A))]
    pos = [float(np.linalg.norm(A[i][:3, 3] - (k * Rg @ B[i][:3, 3] + tg))) for i in range(len(A))]
    return rot, pos


# --------------------------------------------------------------------------- the conversion

def convert(trajectory_doc, source: SourceCamera, recon_poses, recon_intrinsics, times, *, subject=None,
            recon_dir: Path | None = None, scale="auto", alignment="follow-source", allow_zoom=False,
            lock_lens=False, lens_tolerance=0.02, pin_tolerance_m=0.05, pin_tolerance_deg=0.5, min_travel_ratio=0.05):
    n = len(recon_poses)               # 49 for a Vista4D shot; 240 for a long-video global reconstruction
    if n < 2 or recon_poses.shape != (n, 4, 4) or recon_intrinsics.shape != (n, 4):
        raise ValueError(f"reconstruction cameras must be [n,4,4] and [n,4], got {recon_poses.shape}, {recon_intrinsics.shape}")
    if len(times) != n:
        raise ValueError(f"need {n} clip times (one per reconstruction camera), got {len(times)}")
    trajectory = Trajectory(trajectory_doc)
    warnings = []
    half_frame = 0.5 * float(np.median(np.diff(times)))   # a clip may end a few ms past a plan of n/fps seconds
    if times[0] < trajectory.t[0] - 1e-6 or times[-1] > trajectory.t[-1] + half_frame:
        raise ValueError(f"clip {times[0]:.3f}..{times[-1]:.3f}s is outside the trajectory "
                         f"{trajectory.t[0]:.3f}..{trajectory.t[-1]:.3f}s (plan the shot with this --start)")
    if trajectory.t[-1] - times[-1] > 0.1:
        warnings.append(f"the trajectory runs {trajectory.t[-1] - times[-1]:.2f}s past the clip; that part is not used")

    A = recon_poses.astype(np.float64)
    B = np.array([to_cv(R, c) for c, R in (source.at(t) for t in times)])
    targets = [trajectory.at(t) for t in times]
    T = np.array([to_cv(R, p) for p, R, _ in targets])
    fovs = np.array([f for _, _, f in targets])
    planned_fov = (float(fovs.min()), float(fovs.max()))
    # what a viewer sees of a lens change: the image-size factor against the start lens
    size_change = float(np.abs(np.tan(np.radians(fovs[0]) / 2) / np.tan(np.radians(fovs) / 2) - 1).max())
    lens_held = None
    if lock_lens and allow_zoom:
        raise ValueError("--lock-lens and --allow-zoom contradict each other: pick one")
    if lock_lens:
        lens_held = "locked"
        if size_change > 1e-3:
            warnings.append(f"lens locked: the planned fovY {planned_fov[0]:.2f}-{planned_fov[1]:.2f} deg "
                            f"(image size {100 * size_change:.1f}%) is ignored and the start lens ({fovs[0]:.2f} deg) is "
                            f"held; only camera position and rotation come from the plan")
    elif not allow_zoom and size_change > 1e-3:
        if size_change > lens_tolerance:
            raise ValueError(f"the trajectory zooms: fovY {planned_fov[0]:.2f}-{planned_fov[1]:.2f} deg changes the image "
                             f"size by {100 * size_change:.1f}%, more than the {100 * lens_tolerance:g}% tolerance; rerun "
                             f"with --lock-lens (hold the start lens) or --allow-zoom (keep the zoom)")
        lens_held = "tolerance"
        warnings.append(f"lens drift fovY {planned_fov[0]:.2f}-{planned_fov[1]:.2f} deg (image size "
                        f"{100 * size_change:.1f}%, within the {100 * lens_tolerance:g}% tolerance): the start lens "
                        f"({fovs[0]:.2f} deg) is held")
    if lens_held:
        fovs = np.full_like(fovs, fovs[0])

    # lenses: the runner keeps Pi3X's intrinsics, so the plan should use the source lens, and Pi3X's estimate of that
    # lens should agree with ours (otherwise its point cloud is stretched in depth relative to our scene)
    source_fov = source.fov_at(times[0]) if hasattr(source, "fov") else float("nan")
    recon_fov = fov_y({"fy": float(recon_intrinsics[0, 1]), "cy": float(recon_intrinsics[0, 3])})
    if np.isfinite(source_fov) and abs(fovs[0] - source_fov) > 0.5:
        warnings.append(f"the plan's lens (fovY {fovs[0]:.2f} deg) is not the source lens ({source_fov:.2f} deg); "
                        f"the render keeps the source lens, so framing will differ from the plan: plan with --auto-lens")
    if np.isfinite(source_fov) and abs(recon_fov / source_fov - 1) > 0.15:
        warnings.append(f"Pi3X's lens estimate (fovY {recon_fov:.1f} deg) differs from ours ({source_fov:.1f} deg) by "
                        f"{abs(recon_fov / source_fov - 1) * 100:.0f}%: its point cloud is {'shallower' if recon_fov > source_fov else 'deeper'} "
                        f"than our scene, so distances along the view (dolly, orbit radius) will not match exactly")

    # pinned start: the trajectory's first pose must be the source camera's
    pin_m = float(np.linalg.norm(T[0][:3, 3] - B[0][:3, 3]))
    pin_deg = angle_degrees(T[0][:3, :3].T @ B[0][:3, :3])
    if pin_m > pin_tolerance_m or pin_deg > pin_tolerance_deg:
        raise ValueError(f"the trajectory does not start on the source camera at t={times[0]:.3f}s "
                         f"({pin_m:.3f} m, {pin_deg:.2f} deg off); run_pianist.py needs a pinned start: plan the shot "
                         f"with the same --start and without --free-start")

    # similarity: rotation and translation from frame 0, scale from the paths or the depth
    Rg = A[0][:3, :3] @ B[0][:3, :3].T
    k_path, travel_A, travel_B = path_scale(A, B, Rg)
    depth = depth_scale(recon_dir, B, recon_intrinsics, subject, times) if recon_dir else None
    subject_distance = None
    if subject is not None:
        centre = keyframed(subject["transform"]["position"], times[0])
        subject_distance = float((B[0][:3, :3].T @ (centre - B[0][:3, 3]))[2])
    reference = subject_distance or 1.0
    path_ok = travel_B >= min_travel_ratio * reference and np.isfinite(k_path) and k_path > 0
    if isinstance(scale, (int, float)):
        k, method = float(scale), "given"
    elif scale == "path" or (scale == "auto" and depth is None and path_ok):
        if not path_ok:
            raise ValueError(f"the source camera travels {travel_B:.3f} m: too little to fix the scale from the paths")
        k, method = k_path, "camera paths"
    elif scale in ("depth", "auto"):
        # auto prefers the subject depth: our shots are framed on the subject, and this scale puts the subject where
        # Pi3X's point cloud has him (an orbit pivots on him), even when Pi3X's lens estimate differs from ours
        if depth is None:
            raise ValueError("no depth scale: need recon depths/ + dynamic_mask/ and a subject in the environment "
                             "(or pass --scale <Pi3X units per metre>)")
        k, method = depth["k"], "subject depth"
    else:
        raise ValueError(f"unknown --scale {scale!r}")
    if depth is not None and path_ok:
        disagreement = abs(k_path / depth["k"] - 1)
        if disagreement > 0.25:
            warnings.append(f"path scale {k_path:.4f} and depth scale {depth['k']:.4f} disagree by "
                            f"{disagreement * 100:.0f}%: the reconstruction's proportions differ from our scene's "
                            f"(usually its lens estimate); {'follow-source keeps' if alignment == 'follow-source' else 'use --alignment follow-source to keep'} "
                            f"Pi3X's own source-camera motion and scales only our offset from it")
    tg = A[0][:3, 3] - k * Rg @ B[0][:3, 3]
    rot_err, pos_err = residuals(A, B, Rg, k, tg)

    out = np.empty((n, 4, 4))
    for i in range(n):
        if alignment == "global":
            out[i] = pose(Rg @ T[i][:3, :3], k * Rg @ T[i][:3, 3] + tg)
        elif alignment == "follow-source":
            relative = np.linalg.inv(B[i]) @ T[i]
            relative[:3, 3] *= k
            out[i] = A[i] @ relative
        else:
            raise ValueError(f"unknown alignment {alignment!r}")
    out = out.astype(np.float32)
    out[0] = recon_poses[0]          # bit-exact first camera (run_pianist.py checks np.array_equal)
    out[:, 3] = [0, 0, 0, 1]

    # lens: the runner wants the reconstruction's intrinsics unchanged
    zoom = np.tan(np.radians(fovs[0]) / 2) / np.tan(np.radians(fovs) / 2)
    intrinsics = recon_intrinsics.copy()
    if np.abs(zoom - 1).max() > 1e-3:
        if not allow_zoom:          # unreachable: the lens was held or refused above
            raise AssertionError("lens change left after the lens policy")
        intrinsics = recon_intrinsics.astype(np.float64)
        intrinsics[:, 0] *= zoom
        intrinsics[:, 1] *= zoom
        intrinsics = intrinsics.astype(recon_intrinsics.dtype)
        warnings.append("zoom applied to fx/fy: run_pianist.py will refuse this file; use render_single.py --cam_path")

    rel_pos = float(np.median(pos_err)) / max(travel_A, 1e-9) if travel_A > 0 else None
    report = {
        "alignment": {
            "mode": alignment, "scaleMethod": method, "piUnitsPerMetre": k,
            "scaleFromPaths": k_path if np.isfinite(k_path) else None, "scaleFromDepth": depth,
            "sourceTravelMetres": travel_B, "reconTravelUnits": travel_A,
            "rotationFromFrame0": Rg.tolist(), "translation": tg.tolist(),
        },
        "consistency": {
            "note": "our source camera mapped through G vs Pi3X's source camera, per frame",
            "rotationDegMedian": float(np.median(rot_err)), "rotationDegMax": float(np.max(rot_err)),
            "positionUnitsMedian": float(np.median(pos_err)), "positionUnitsMax": float(np.max(pos_err)),
            "positionMedianOverReconTravel": rel_pos,
        },
        "pin": {"metres": pin_m, "degrees": pin_deg},
        "lens": {"fovYDegrees": [float(fovs.min()), float(fovs.max())], "sourceFovYDegrees": source_fov if np.isfinite(source_fov) else None,
                 "reconFovYDegrees": recon_fov, "plannedFovYDegrees": list(planned_fov), "lensLocked": bool(lock_lens), "lensHeld": lens_held,
                 "plannedImageSizeChange": size_change, "lensTolerance": lens_tolerance, "zoomApplied": bool(allow_zoom and np.abs(zoom - 1).max() > 1e-3)},
        "subjectDistanceMetresAtStart": subject_distance,
        "targetFromSourceMetres": [float(np.linalg.norm(T[i][:3, 3] - B[i][:3, 3])) for i in range(n)],
        "warnings": warnings,
    }
    if float(np.median(rot_err)) > 2.0:
        warnings.append(f"our source rotation and Pi3X's differ by {np.median(rot_err):.1f} deg (median): check the "
                        f"clip's frame range (--start / --source-frames)")
    return out, intrinsics, report, {"A": A, "B": B, "T": T, "G": (Rg, k, tg), "out": out.astype(np.float64),
                                     "mode": alignment}


def validate_for_runner(poses, intrinsics, recon_poses, recon_intrinsics):
    """The checks run_pianist.py's validate_external_camera() makes, so failures show up here first."""
    if poses.shape != recon_poses.shape or intrinsics.shape != recon_intrinsics.shape:
        raise ValueError("camera shapes differ from the reconstruction's")
    if poses.dtype.kind != "f" or intrinsics.dtype.kind != "f":
        raise ValueError("camera arrays must be floating point")
    if not np.isfinite(poses).all() or not np.isfinite(intrinsics).all():
        raise ValueError("non-finite camera values")
    if not np.allclose(poses[:, 3], [0, 0, 0, 1], atol=1e-5, rtol=0):
        raise ValueError("invalid homogeneous rows")
    R = poses[:, :3, :3].astype(np.float64)
    if (not np.allclose(R.transpose(0, 2, 1) @ R, np.eye(3), atol=5e-3, rtol=0)
            or not np.allclose(np.linalg.det(R), 1, atol=5e-3, rtol=0)):
        raise ValueError("rotations must be proper orthonormal matrices")
    if not np.array_equal(intrinsics, recon_intrinsics):
        raise ValueError("intrinsics differ from the reconstruction's (run_pianist.py refuses this)")
    if not np.array_equal(poses[0], recon_poses[0]):
        raise ValueError("first camera differs from the reconstruction's first camera")


def preview(path: Path, parts, report, subject_track):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    A, B, out = parts["A"], parts["B"], parts["out"]
    Rg, k, tg = parts["G"]
    follow = parts.get("mode") == "follow-source"

    def mapped(i, point):     # an environment point (metres) in Pi3X's frame, the way the cameras were mapped
        if follow:
            local = B[i][:3, :3].T @ (np.asarray(point) - B[i][:3, 3])
            return A[i][:3, :3] @ (k * local) + A[i][:3, 3]
        return k * Rg @ np.asarray(point) + tg

    ours = np.array([k * Rg @ b[:3, 3] + tg for b in B])
    subject = None if subject_track is None else np.array([mapped(i, p) for i, p in enumerate(subject_track)])
    pts = np.vstack([A[:, :3, 3], out[:, :3, 3]] + ([subject] if subject is not None else []))
    figure, axes = plt.subplots(1, 2, figsize=(12, 5))
    for ax, (u, v, name) in zip(axes, [(0, 2, "top view (x right, z forward)"), (0, 1, "front view (x right, y down)")]):
        ax.plot(A[:, u, 3], A[:, v, 3], "k-", lw=2, label="Pi3X source camera")
        if not follow:
            ax.plot(ours[:, u], ours[:, v], "c--", lw=1.5, label="our source camera, aligned")
        ax.plot(out[:, u, 3], out[:, v, 3], "r-", lw=2, label="target camera")
        if subject is not None:
            ax.plot(subject[:, u], subject[:, v], ".", color="orange", ms=4, label="subject (box centre)")
        if u == 0 and v == 2:   # viewing directions, every 8 frames
            length = 0.12 * max(float(np.ptp(pts[:, [u, v]], axis=0).max()), 1e-3)
            for i in range(0, len(out), max(8, len(out) // 6)):
                d = out[i, :3, 2] * length
                ax.annotate("", xy=(out[i, u, 3] + d[u], out[i, v, 3] + d[v]), xytext=(out[i, u, 3], out[i, v, 3]),
                            arrowprops=dict(arrowstyle="->", color="r", alpha=0.7))
        ax.set_title(name)
        ax.set_aspect("equal", adjustable="datalim")
        if v == 1:
            ax.invert_yaxis()
    axes[0].legend(fontsize=8)
    a, c = report["alignment"], report["consistency"]
    figure.suptitle(f"{a['mode']}, scale {a['piUnitsPerMetre']:.4f} Pi3X units/m ({a['scaleMethod']}); "
                    f"source rotation agreement {c['rotationDegMedian']:.2f} deg (median)")
    figure.tight_layout()
    figure.savefig(path, dpi=110)
    plt.close(figure)


def clip_times(args, source: SourceCamera, fps, count=FRAMES):
    if args.source_frames:
        text = args.source_frames
        if Path(text).is_file():
            frames = json.loads(Path(text).read_text())
        elif "-" in text and "," not in text:          # "41-89": an inclusive range
            first, last = (int(x) for x in text.split("-"))
            frames = list(range(first, last + 1))
        else:
            frames = [int(x) for x in text.split(",")]
        if isinstance(frames, dict):
            frames = frames.get("vista4dWindow", frames).get("uniqueFrames")
        return np.array([source.time_of_frame(int(f)) for f in frames])
    if args.start is None:
        raise ValueError("give --start (environment time of clip frame 0) or --source-frames")
    if not fps:
        raise ValueError("clip fps unknown: pass --fps")
    return args.start + np.arange(count) / fps


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scene-dir", type=Path, required=True, help="video/<scene> (scene.json, source/, environment/)")
    ap.add_argument("--trajectory", type=Path, required=True, help="optimizer trajectory.json (environment frame)")
    ap.add_argument("--recon", type=Path, required=True,
                    help="Vista4D recon_and_seg folder of the same clip (49 frames), or a long video's "
                         "global_reconstruction (240 frames): one camera per reconstruction frame is written")
    ap.add_argument("--output", type=Path, required=True, help="cameras .npz to write (report: same stem .json)")
    ap.add_argument("--start", type=float, help="environment time (s) of clip frame 0")
    ap.add_argument("--source-frames", help="source frame per clip frame: 41-89 (range), comma list, json list, spec.json")
    ap.add_argument("--fps", type=float, help="clip fps (default: read from recon video.mp4)")
    ap.add_argument("--scale", default="auto", help="auto | path | depth | <Pi3X units per metre>")
    ap.add_argument("--alignment", default="follow-source", choices=("follow-source", "global"),
                    help="follow-source (default): our offset from the source camera, scaled, applied to Pi3X's source "
                         "camera per frame; global: one similarity for the whole path")
    ap.add_argument("--subject", help="subject entity id for the depth scale (default: first role=subject)")
    ap.add_argument("--allow-zoom", action="store_true")
    ap.add_argument("--lock-lens", action="store_true",
                    help="ignore the plan's lens changes and hold the start lens (position and rotation only)")
    ap.add_argument("--lens-tolerance", type=float, default=0.02,
                    help="largest image-size change (fraction) of a planned lens drift that is held silently "
                         "(default 0.02 = 2%%); more is refused unless --lock-lens or --allow-zoom")
    ap.add_argument("--preview", type=Path, help="write a top/front view of the aligned paths (png)")
    args = ap.parse_args(argv)

    source = SourceCamera(args.scene_dir)
    trajectory_doc = json.loads(args.trajectory.read_text())
    if source.scene_id and trajectory_doc.get("environmentId") not in (source.scene_id, None):
        raise SystemExit(f"trajectory is for {trajectory_doc.get('environmentId')!r}, scene is {source.scene_id!r}")
    recon_poses, recon_intrinsics, video_fps = load_recon(args.recon)
    times = clip_times(args, source, args.fps or video_fps, count=len(recon_poses))
    subject = load_subject(args.scene_dir, args.subject)
    scale = float(args.scale) if args.scale.replace(".", "", 1).isdigit() else args.scale
    exact = scale == "auto" and source.recon_cameras_sha256 == sha256(args.recon / "cameras.npz")
    if exact:
        # our scene was built from this very reconstruction: its unit IS a Pi3X unit, so k = 1 / metres per unit,
        # with nothing to estimate (the depth and path estimates are still reported as a check)
        scale = 1.0 / source.metres_per_unit

    poses, intrinsics, report, parts = convert(
        trajectory_doc, source, recon_poses, recon_intrinsics, times, subject=subject, recon_dir=args.recon,
        scale=scale, alignment=args.alignment, allow_zoom=args.allow_zoom,
        lock_lens=args.lock_lens, lens_tolerance=args.lens_tolerance)
    if exact:
        report["alignment"]["scaleMethod"] = "exact: scene built from this reconstruction (pi3_scene.py)"
    if not args.allow_zoom:
        validate_for_runner(poses, intrinsics, recon_poses, recon_intrinsics)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    np.savez(args.output, cam_c2w=poses, intrinsics=intrinsics)
    report = {
        "kind": "tfc-optimizer-camera-for-vista4d", "frames": len(poses),
        "scene": source.scene_id, "trajectory": str(args.trajectory), "trajectorySha256": sha256(args.trajectory),
        "recon": str(args.recon), "reconCamerasSha256": sha256(args.recon / "cameras.npz"),
        "clipTimesSeconds": [float(t) for t in times], **report,
    }
    args.output.with_suffix(".json").write_text(json.dumps(report, indent=2) + "\n")
    if args.preview:
        track = None
        if subject is not None:
            track = [keyframed(subject["transform"]["position"], t) for t in times]
        preview(args.preview, parts, report, track)

    c, a = report["consistency"], report["alignment"]
    print(f"wrote {args.output}  ({len(poses)} cameras, scale {a['piUnitsPerMetre']:.4f} Pi3X units/m from {a['scaleMethod']})")
    print(f"source agreement: {c['rotationDegMedian']:.2f} deg / {c['positionUnitsMedian']:.4f} units median "
          f"(max {c['rotationDegMax']:.2f} deg / {c['positionUnitsMax']:.4f})")
    for w in report["warnings"]:
        print("WARNING:", w)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
