#!/usr/bin/env python3
"""Launch the deployment's Vista4D runner (tools/run_pianist.py) so it accepts a camera file that ZOOMS.

    "$VISTA4D_ROOT/venv/bin/python" scripts/vista4d/run_pianist_zoom.py [any run_pianist.py arguments]

run_pianist.py requires an external camera's intrinsics to equal the reconstruction's bit-for-bit, so a focal length
that changes over the shot is refused, although Vista4D itself (render_single.py) renders it fine. This launcher loads
run_pianist.py unchanged from $VISTA4D_ROOT/tools (nothing is copied or edited) and replaces only that one check by
`validate_zoom_camera`: everything else it checked stays (49 frames, finite values, proper rotations, bit-exact first
pose), the first frame's intrinsics must still be identical, the principal point and the fx/fy ratio must stay the same
on every frame, and the focal length may change by up to 4x either way. GPU selection, waiting, adaptive VRAM, resume
and logging are run_pianist.py's own.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import numpy as np

MAX_ZOOM = 4.0


def validate_zoom_camera(poses, intrinsics, source_poses, source_intrinsics) -> None:
    """run_pianist.validate_external_camera with 'intrinsics identical' relaxed to 'only the focal length scales'."""
    if poses.shape != source_poses.shape or intrinsics.shape != source_intrinsics.shape:
        raise ValueError(f"camera shapes {poses.shape}, {intrinsics.shape} differ from the reconstruction's")
    if poses.dtype.kind != "f" or intrinsics.dtype.kind != "f":
        raise ValueError("External camera arrays must use floating point values")
    if not np.isfinite(poses).all() or not np.isfinite(intrinsics).all():
        raise ValueError("Non-finite camera arrays")
    if not np.allclose(poses[:, 3], [0, 0, 0, 1], atol=1e-5, rtol=0):
        raise ValueError("Invalid homogeneous camera rows")
    rotation = poses[:, :3, :3].astype(np.float64)
    if (not np.allclose(rotation.transpose(0, 2, 1) @ rotation, np.eye(3), atol=5e-3, rtol=0)
            or not np.allclose(np.linalg.det(rotation), 1, atol=5e-3, rtol=0)):
        raise ValueError("External camera rotations must be proper orthonormal matrices")
    if not np.array_equal(poses[0], source_poses[0]):
        raise ValueError("External camera must start at the exact first reconstruction camera")
    if not np.array_equal(intrinsics[0], source_intrinsics[0]):
        raise ValueError("External camera must start with the reconstruction's exact intrinsics")
    if not np.allclose(intrinsics[:, 2:], source_intrinsics[:, 2:], atol=1e-3, rtol=0):
        raise ValueError("Zoom must keep the principal point (cx, cy) of the reconstruction")
    if (intrinsics[:, :2] <= 0).any():
        raise ValueError("Non-positive focal length")
    zoom = intrinsics[:, :2].astype(np.float64) / source_intrinsics[:, :2].astype(np.float64)
    if not np.allclose(zoom[:, 0], zoom[:, 1], rtol=1e-4, atol=0):
        raise ValueError("Zoom must scale fx and fy by the same factor")
    if zoom.max() > MAX_ZOOM or zoom.min() < 1 / MAX_ZOOM:
        raise ValueError(f"Zoom factor {zoom.min():.2f}-{zoom.max():.2f} is outside 1/{MAX_ZOOM:g}..{MAX_ZOOM:g}")


def load_runner(root: Path):
    path = root / "tools" / "run_pianist.py"
    spec = importlib.util.spec_from_file_location("run_pianist", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["run_pianist"] = module
    spec.loader.exec_module(module)

    def relaxed(filename, source):
        poses, intrinsics = module.camera_arrays(filename)
        source_poses, source_intrinsics = module.camera_arrays(source)
        validate_zoom_camera(poses, intrinsics, source_poses, source_intrinsics)

    if not hasattr(module, "validate_external_camera"):
        raise RuntimeError(f"{path} has no validate_external_camera(); this launcher no longer matches it")
    module.validate_external_camera = relaxed
    return module


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    root = Path(os.environ.get("VISTA4D_ROOT", "/media/external20/morteza_abolghasemi/vista4d"))
    for i, value in enumerate(argv):
        if value == "--root" and i + 1 < len(argv):
            root = Path(argv[i + 1])
    module = load_runner(root)
    sys.argv = [str(root / "tools" / "run_pianist.py"), *argv]
    try:
        return module.main()
    except KeyboardInterrupt:
        print("Interrupted; stage state was preserved for rerun.", file=sys.stderr)
        return 130
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
