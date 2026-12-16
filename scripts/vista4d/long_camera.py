#!/usr/bin/env python3
"""Run Morteza's long-video prepare step with OUR camera instead of its built-in 90-degree orbit.

    "$VISTA4D_ROOT/venv/bin/python" scripts/vista4d/long_camera.py \\
        --camera cameras_global.npz --reference <reference prepare>/global_reconstruction/cameras.npz \\
        --tools-dir $VISTA4D_ROOT/longvideo/tools/stable_v3 -- \\
        --raw-manifest <raw run>/raw_manifest.json --output-dir <run>/preprocessed --frames 240 --fps 24 --overlap 17

prepare_stable_longvideo.py builds the whole-video world (seven per-window Pi3X reconstructions aligned and smoothed
into one global reconstruction), then calls make_orbit(poses, intrinsics, centers, ...) for the target camera, then
slices it into the seven windows' cameras_tgt.npz. This launcher loads that script UNCHANGED from --tools-dir (nothing
is copied or edited) and replaces only make_orbit by `external_camera`, which returns our camera:

  * The camera file comes from trajectory_to_vista4d.py run against a REFERENCE prepare of the same raw run (the stock
    script, orbit and all), because the global source cameras exist only once a prepare has run. Each of our cameras is
    re-attached to this run's source camera of the same frame, target_i = poses_i . A_i^-1 . T_i (A = the reference's
    source cameras): the follow-source offset is kept exactly, so a prepare that is not bit-identical to the reference
    cannot shift the path. Frame 0 is set to poses[0] exactly, as make_orbit does. A reference that disagrees with
    this run by more than --max-reference-error-deg / -ratio is refused (a different raw run, not numerical noise).
  * Lens: make_orbit holds the first source frame's intrinsics for the whole shot (per-window focal jitter excluded).
    We keep that policy and apply only our plan's zoom on top: fx, fy of frame 0 times our fx_i / A's fx_i.
    Without a zoom the lens is exactly make_orbit's.
  * The returned info dict (stored in the manifest as "orbit") records the camera file, its sha256, the reference and
    the re-attachment error; make_orbit's checks (subject in front of every camera) are repeated.

Everything after make_orbit -- the static map, the window slicing, the manifest and its hashes -- is the script's own.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import math
import sys
from pathlib import Path

import numpy as np


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def rotation_degrees(a, b) -> float:
    """Angle between two rotation matrices (Frobenius form: stable near 0)."""
    return math.degrees(2 * math.asin(min(1.0, float(np.linalg.norm(a - b)) / (2 * math.sqrt(2)))))


def rebase(target, reference, poses):
    """target_i = poses_i . reference_i^-1 . target_i, with frame 0 = poses[0] exactly."""
    out = np.empty_like(poses, dtype=np.float64)
    for i in range(len(poses)):
        out[i] = poses[i].astype(np.float64) @ np.linalg.inv(reference[i].astype(np.float64)) @ target[i].astype(np.float64)
    out[:, 3] = [0, 0, 0, 1]
    out = out.astype(poses.dtype)
    out[0] = poses[0]
    return out


def lens(ours_k, reference_k, intrinsics):
    """make_orbit's constant first-frame lens, times our plan's per-frame zoom (ours / reference focal length)."""
    zoom = ours_k[:, :2].astype(np.float64) / reference_k[:, :2].astype(np.float64)
    if np.allclose(zoom, 1.0, rtol=0, atol=1e-6):
        return np.repeat(intrinsics[:1], len(intrinsics), axis=0), 1.0, 1.0
    if not np.allclose(zoom[:, 0], zoom[:, 1], rtol=1e-4, atol=0):
        raise ValueError("the camera file scales fx and fy differently")
    out = np.repeat(intrinsics[:1].astype(np.float64), len(intrinsics), axis=0)
    out[:, :2] *= zoom
    out = out.astype(intrinsics.dtype)
    out[0] = intrinsics[0]
    return out, float(zoom.min()), float(zoom.max())


def external_camera(camera: Path, reference: Path, *, max_error_deg=1.0, max_error_ratio=0.1):
    """A make_orbit replacement returning our camera, re-attached to this run's source cameras."""
    with np.load(camera) as data:
        ours, ours_k = data["cam_c2w"], data["intrinsics"]
    with np.load(reference) as data:
        ref, ref_k = data["cam_c2w"], data["intrinsics"]

    def make_camera(poses, intrinsics, centers, degrees=None, direction=None):
        n = len(poses)
        centers = np.asarray(centers, dtype=np.float64)
        for name, array, shape in (("camera file poses", ours, (n, 4, 4)), ("camera file intrinsics", ours_k, (n, 4)),
                                   ("reference poses", ref, (n, 4, 4)), ("reference intrinsics", ref_k, (n, 4)),
                                   ("subject centres", centers, (n, 3))):
            if array.shape != shape:
                raise ValueError(f"{name} have shape {array.shape}, this run needs {shape}")
        if not (np.isfinite(ours).all() and np.isfinite(ours_k).all()):
            raise ValueError("non-finite camera file")
        if not np.allclose(ours[0], ref[0], rtol=0, atol=1e-9):
            raise ValueError("the camera file does not start at the reference's first source camera")
        # how far this run's source cameras are from the reference's (the same raw run gives ~0)
        rot_err = max(rotation_degrees(p[:3, :3].astype(np.float64), r[:3, :3].astype(np.float64)) for p, r in zip(poses, ref))
        travel = float(np.linalg.norm(np.diff(ref[:, :3, 3].astype(np.float64), axis=0), axis=1).sum())
        pos_err = float(np.abs(poses[:, :3, 3].astype(np.float64) - ref[:, :3, 3]).max())
        ratio = pos_err / travel if travel > 0 else 0.0
        if rot_err > max_error_deg or ratio > max_error_ratio:
            raise ValueError(f"this run's source cameras differ from the reference's by {rot_err:.3f} deg / "
                             f"{100 * ratio:.1f}% of the path: the camera file was made for another reconstruction")
        target = rebase(ours, ref, poses)
        target_k, zoom_min, zoom_max = lens(ours_k, ref_k, intrinsics)
        subject_in_camera = np.einsum("nji,nj->ni", target[:, :3, :3].astype(np.float64), centers - target[:, :3, 3])
        if (subject_in_camera[:, 2] <= 0).any():
            raise ValueError("Tracked subject is behind target camera")
        info = {
            "source": "external camera (TrainingFree_Cinematographer optimizer, scripts/vista4d/long_camera.py)",
            "camera_path": str(Path(camera).resolve()), "camera_sha256": sha256(camera),
            "reference_cameras": str(Path(reference).resolve()), "reference_cameras_sha256": sha256(reference),
            "reference_max_rotation_error_degrees": rot_err, "reference_max_position_error": pos_err,
            "rebase": "target_i = poses_i . reference_i^-1 . camera_i (follow-source offset kept)",
            "degrees": None, "direction": None,
            "first_pose_exact": bool(np.array_equal(target[0], poses[0])),
            "first_intrinsics_exact": bool(np.array_equal(target_k[0], intrinsics[0])),
            "zoom_range": [zoom_min, zoom_max],
            "camera_subject_coordinates": subject_in_camera.tolist(),
            "min_person_optical_depth": float(subject_in_camera[:, 2].min()),
            "intrinsics_policy": "first source-frame intrinsics across the shot (as make_orbit), times the plan's zoom",
        }
        return target, target_k, info

    return make_camera


def load_prepare(tools: Path):
    path = tools / "preprocess" / "prepare_stable_longvideo.py"
    if not path.is_file():
        raise RuntimeError(f"{path} not found (--tools-dir should be Morteza's longvideo/tools/<version>)")
    sys.path.insert(0, str(path.parent))         # its own imports: geometry, stabilize_windows, ...
    spec = importlib.util.spec_from_file_location("prepare_stable_longvideo", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["prepare_stable_longvideo"] = module
    spec.loader.exec_module(module)
    if not callable(getattr(module, "make_orbit", None)) or not callable(getattr(module, "main", None)):
        raise RuntimeError(f"{path} has no make_orbit()/main(); this launcher no longer matches it")
    return module, path


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    ours, rest = (argv[:argv.index("--")], argv[argv.index("--") + 1:]) if "--" in argv else (argv, [])
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--camera", type=Path, required=True, help="our camera file (trajectory_to_vista4d.py output)")
    ap.add_argument("--reference", type=Path, required=True,
                    help="global_reconstruction/cameras.npz of the reference prepare the camera file was made against")
    ap.add_argument("--tools-dir", type=Path, required=True, help="Morteza's longvideo/tools/<version>")
    ap.add_argument("--max-reference-error-deg", type=float, default=1.0)
    ap.add_argument("--max-reference-error-ratio", type=float, default=0.1)
    args = ap.parse_args(ours)
    try:
        module, path = load_prepare(args.tools_dir)
        module.make_orbit = external_camera(args.camera, args.reference, max_error_deg=args.max_reference_error_deg,
                                            max_error_ratio=args.max_reference_error_ratio)
    except (RuntimeError, OSError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    sys.argv = [str(path), *rest]
    result = module.main()
    return int(result or 0)


if __name__ == "__main__":
    raise SystemExit(main())
