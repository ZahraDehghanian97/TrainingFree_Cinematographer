#!/usr/bin/env python3
"""Side-by-side video of long-video renders, plus a measure of how much the person jumps.

    python3 scripts/longvideo/compare_renders.py \\
        --render "Morteza's=<run>/preprocessed" --render "ours=<merged folder>" \\
        --output /media/external20/arian_fathi/work/longvideo/compare/orbit.mp4

Each --render is LABEL=PREPARED_FOLDER whose windows/window_*/render_384p/video_pc.mp4 exist (render_stable_longvideo).
The windows are joined on the source timeline: global frame g comes from window min(g // stride, last) (the same rule
for every render, so differences are the reconstruction's, not the stitching's). Read only; writes the video and a
JSON report next to it.

Person jumps. Where the orbit has turned away from everything ever filmed, only the person is lit (lit share of the
frame below --person-only-coverage); there the horizontal centre of the lit pixels is the person's position, and the
report gives its frame-to-frame jumps: median, 90th percentile, the jumps larger than --big-jump px and whether they
fall at repeated source frames (on one, or next to one: a snap comes back the next frame; identical images
read from the source video of each folder).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def read_video(path: Path):
    import cv2
    capture, frames = cv2.VideoCapture(str(path)), []
    while True:
        ok, frame = capture.read()
        if not ok:
            break
        frames.append(frame)
    capture.release()
    return frames


def timeline(prepared: Path):
    manifest = json.loads((prepared / "manifest.json").read_text())
    windows = manifest["windows"]
    stride = windows[1]["frame_indices"][0] - windows[0]["frame_indices"][0] if len(windows) > 1 else 49
    n = int(manifest.get("num_frames") or (windows[-1]["frame_indices"][-1] + 1))
    videos = []
    for entry in windows:
        render = Path(entry.get("render_dir") or prepared / "windows" / f"window_{entry['index']:03d}" / "render_384p")
        path = render / "video_pc.mp4"
        if not path.is_file():
            raise ValueError(f"missing render: {path}")
        videos.append(read_video(path))
    frames = []
    for g in range(n):
        k = min(g // stride, len(videos) - 1)
        frames.append(videos[k][min(g - k * stride, len(videos[k]) - 1)])
    return frames, manifest


def repeats(manifest):
    import cv2
    source = Path(manifest.get("global_reconstruction", "")) / "video.mp4"
    if not source.is_file():
        return set()
    video = [f.astype(np.float32) for f in read_video(source)]
    return {g for g in range(1, len(video)) if float(np.abs(video[g] - video[g - 1]).mean()) < 0.5}


def person_jumps(frames, repeated, *, coverage=0.15, big=8.0, top=28):
    xs, used = [], []
    for g, frame in enumerate(frames):
        lit = frame[top:].max(axis=2) > 25
        if lit.mean() < coverage and lit.sum() > 500:
            xs.append(float(np.nonzero(lit)[1].mean()))
            used.append(g)
    if len(used) < 3:
        return None
    jumps = [(g, xs[k] - xs[k - 1]) for k, g in enumerate(used) if k and used[k - 1] == g - 1]
    if not jumps:
        return None
    size = np.abs([j for _, j in jumps])
    # a snap on a repeated frame comes back on the next one: both count as at a repeat
    large = [{"frame": g, "px": round(j, 1), "repeatedSourceFrame": g in repeated,
              "atRepeat": bool({g - 1, g, g + 1} & repeated)} for g, j in jumps if abs(j) > big]
    return {"framesMeasured": [used[0], used[-1]], "jumpMedianPx": float(np.median(size)),
            "jumpP90Px": float(np.quantile(size, 0.9)), "largeJumps": large,
            "largeJumpsOnRepeats": sum(1 for j in large if j["atRepeat"])}


def main(argv=None) -> int:
    import cv2
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--render", action="append", required=True, help="LABEL=PREPARED_FOLDER (repeatable)")
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--person-only-coverage", type=float, default=0.15)
    ap.add_argument("--big-jump", type=float, default=8.0)
    args = ap.parse_args(argv)
    labelled = []
    for item in args.render:
        if "=" not in item:
            print(f"Error: --render {item}: expected LABEL=FOLDER", file=sys.stderr)
            return 2
        label, folder = item.split("=", 1)
        labelled.append((label, Path(folder)))
    try:
        loaded = [(label, *timeline(folder)) for label, folder in labelled]
    except (OSError, ValueError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    n = min(len(frames) for _, frames, _ in loaded)
    h, w = loaded[0][1][0].shape[:2]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    writer = cv2.VideoWriter(str(args.output), cv2.VideoWriter_fourcc(*"mp4v"), 24, (w * len(loaded), h))
    for g in range(n):
        tiles = []
        for label, frames, _ in loaded:
            tile = cv2.resize(frames[g], (w, h)).copy()
            cv2.putText(tile, f"{label}  frame {g}", (8, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 1)
            tiles.append(tile)
        writer.write(np.concatenate(tiles, axis=1))
    writer.release()
    report = {}
    for label, frames, manifest in loaded:
        report[label] = person_jumps(frames[:n], repeats(manifest), coverage=args.person_only_coverage,
                                     big=args.big_jump)
    report_path = args.output.with_suffix(".json")
    report_path.write_text(json.dumps(report, indent=1) + "\n")
    print(f"wrote {args.output} ({n} frames, {len(loaded)} renders) and {report_path}")
    for label, r in report.items():
        if r is None:
            print(f"  {label}: no person-only frames to measure")
            continue
        print(f"  {label}: frames {r['framesMeasured'][0]}-{r['framesMeasured'][1]}, person jump median "
              f"{r['jumpMedianPx']:.1f} px, p90 {r['jumpP90Px']:.1f} px, {len(r['largeJumps'])} jumps > "
              f"{args.big_jump:g} px ({r['largeJumpsOnRepeats']} at repeated frames)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
