#!/usr/bin/env python3
"""Prepare step for a long shot whose reference is OUR corrected reconstruction (merge_windows.py / global_align.py).

    python3 scripts/vista4d/use_reference.py --reference <aligned or merged folder> \\
        --camera <shot>/long/cameras_global.npz --output-dir <run>/preprocessed

long_camera.py runs Morteza's prepare_stable_longvideo.py, which rebuilds the whole-video world from the raw windows
with HIS alignment: with a corrected reference that would silently throw our correction away (our camera would be
re-attached to his cameras and rendered from his map). Here nothing is rebuilt. The camera file already comes from
trajectory_to_vista4d.py run against this very reference, so it is in the reference's world as it is:

  * manifest.json = the reference's, with global_camera = a copy of our camera file, and each window's
    cameras_tgt.npz = its frames of it, render_dir = <output>/windows/window_k/render_384p (hashes updated);
  * global_reconstruction and static_map stay where they are (the reference folder, read only), with their hashes,
    so the stock render_stable_longvideo.py and longvideo_runner.py read it like any prepared folder.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from pathlib import Path

import numpy as np


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def is_ours(reference: Path) -> bool:
    """A reference made by our tools (global_align.py or merge_windows.py), not by his prepare."""
    try:
        manifest = json.loads((reference / "manifest.json").read_text())
    except (OSError, ValueError):
        return False
    return str((manifest.get("derived_from") or {}).get("tool", "")).startswith("tfc ")


def prepare(reference: Path, camera: Path, output: Path) -> dict:
    manifest = json.loads((reference / "manifest.json").read_text())
    for key in ("static_map", "global_reconstruction"):
        if not Path(manifest[key]).exists():
            raise ValueError(f"reference {key} missing: {manifest[key]}")
    if sha256(Path(manifest["static_map"])) != manifest["static_map_sha256"]:
        raise ValueError("reference static_map does not match its hash")
    with np.load(camera) as data:
        target, target_k = data["cam_c2w"], data["intrinsics"]
    with np.load(Path(manifest["global_reconstruction"]) / "cameras.npz") as data:
        frames = len(data["cam_c2w"])
    if len(target) != frames or len(target_k) != frames:
        raise ValueError(f"{camera}: {len(target)} cameras for {frames} reference frames")
    output.mkdir(parents=True, exist_ok=True)
    global_camera = output / "cameras_global.npz"
    shutil.copy2(camera, global_camera)
    for entry in manifest["windows"]:
        folder = output / "windows" / f"window_{entry['index']:03d}"
        folder.mkdir(parents=True, exist_ok=True)
        idx = np.asarray(entry["frame_indices"])
        np.savez(folder / "cameras_tgt.npz", cam_c2w=target[idx], intrinsics=target_k[idx])
        entry.update(camera_path=str(folder / "cameras_tgt.npz"), camera_sha256=sha256(folder / "cameras_tgt.npz"),
                     render_dir=str(folder / "render_384p"))
    manifest.update(global_camera=str(global_camera), global_camera_sha256=sha256(global_camera),
                    orbit={"kind": "tfc camera", "camera_file": str(camera.resolve()), "camera_sha256": sha256(camera),
                           "reference": str(reference.resolve()),
                           "policy": "planned against this reference; used as is (no re-alignment)"})
    (output / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n")
    return manifest


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--reference", type=Path, required=True)
    ap.add_argument("--camera", type=Path, required=True)
    ap.add_argument("--output-dir", type=Path, required=True)
    args = ap.parse_args(argv)
    if not is_ours(args.reference):
        print("Error: the reference was not made by global_align.py / merge_windows.py (use long_camera.py)", file=sys.stderr)
        return 2
    try:
        manifest = prepare(args.reference, args.camera, args.output_dir)
    except (OSError, ValueError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    print(f"wrote {args.output_dir}/manifest.json ({len(manifest['windows'])} windows, reference {args.reference})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
