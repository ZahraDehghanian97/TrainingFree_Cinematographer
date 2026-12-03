#!/usr/bin/env python3
"""Estimate the metres-per-unit factor of a reconstructed scene from the people in it.

Why this exists
  A video reconstruction has an arbitrary length unit. The camera optimizer works in metres, so every scene
  needs one factor `metersPerUnit`. Until now it was typed in by hand. The usual shortcut, "the subject's box is
  1.75 m tall", breaks whenever the subject is cropped by the frame: our test man is cut at the knees, so his
  box is only ~75% of his stature and the factor came out ~10% too large.

What it measures instead
  The reconstruction already fits a floor plane and rotates the scene so the floor is y = 0 and +Y is up.
  The top of a standing person's head therefore sits at  y = (raw box centre.y + raw box size.y / 2).
  That number does not care how much of the body is cropped, because the floor is a separate plane.
  We set it equal to a typical adult height (1.75 m) and take the median over frames:

      metersPerUnit = human_height / median(head-top height above the floor, in scene units)

Details that matter
  * RAW per-frame measurements are used (`rawMeasurementCenter/Size`), not the exported box: the exported box
    is a constant high-quantile proxy with a 10% margin (`--box-size-margin`), which inflates the top by ~5%.
  * Frames where the subject's mask touches the top rows of the picture are dropped (the head may be clipped,
    which would make the person look shorter and the factor too large). Needs the segmentation masks.npz.
  * Only subjects that are human AND in ground contact (subjects.json) are used.
  * No usable floor fit, or no raw measurements -> status "unavailable" (exit 4): the caller must supply a factor.
    Nothing is guessed silently.
  * A spread between frames or between subjects above the limits only produces a warning; the value is still returned.

Usage
  python scripts/scene/estimate_scale.py --tracking <run>/scene/scene.tracking.json \
      [--subjects subjects.json] [--masks <run>/segmentation/masks.npz] [--human-height 1.75] [--output scale.json]
Exit codes: 0 estimate written (possibly with warnings), 4 no estimate possible, 2 bad input.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path

import numpy as np

SCHEMA = "1.0"
DEFAULT_HEIGHT_M = 1.75
FLOOR_OK = "supported-plane-estimate"
MIN_FRAMES = 20           # fewer usable frames than this -> no estimate
MIN_FRACTION = 0.3        # ... or fewer than this share of the observed frames
CLIP_ROWS = 2             # mask touching the first rows = head possibly clipped
FRAME_SPREAD_WARN = 0.15  # (p90 - p10) / 2 relative to the median
SUBJECT_SPREAD_WARN = 0.25


class Unavailable(Exception):
    """No trustworthy estimate can be made; the message says why."""


def quantile(values, p):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(p * len(ordered)))]


def load_masks(path: Path | None):
    """-> (packed [frames, subjects, H, W/8], frame_indices, subject_ids) or None."""
    if path is None:
        return None
    with np.load(path, allow_pickle=False) as saved:
        return saved["masks_packed"], saved["frame_indices"], saved["subject_ids"]


def clipped_frames(masks, subject_id: int) -> set[int]:
    """Source frame indices where the subject's mask touches the top rows of the picture."""
    packed, frames, ids = masks
    found = np.flatnonzero(ids == subject_id)
    if len(found) == 0:
        return set()
    channel = int(found[0])
    return {int(frames[i]) for i in range(len(frames)) if packed[i, channel, :CLIP_ROWS, :].any()}


def pick_subjects(tracks: list[dict], subjects_doc: dict | None) -> tuple[list[dict], list[str]]:
    warnings: list[str] = []
    if subjects_doc is None:
        warnings.append("no subjects.json given: every tracked subject was assumed to be a standing person")
        return tracks, warnings
    wanted = {int(s["id"]) for s in subjects_doc.get("subjects", []) if s.get("kind") == "human" and s.get("ground_contact")}
    chosen = [t for t in tracks if int(t["subjectId"]) in wanted]
    if not chosen:
        raise Unavailable("no subject is both human and in ground contact, so there is nothing of known size standing on the floor")
    return chosen, warnings


def estimate_subject(track: dict, height_m: float, masks) -> dict:
    observed = [s for s in track["samples"] if s.get("state") == "observed"]
    raw = [s for s in observed if s.get("rawMeasurementCenter") is not None and s.get("rawMeasurementSize") is not None]
    if not raw:
        raise Unavailable(f"subject {track['subjectId']} has no raw per-frame measurements "
                          "(the scene was built by an older pipeline version)")
    skipped_clipped = 0
    kept = []
    clipped = clipped_frames(masks, int(track["subjectId"])) if masks is not None else set()
    for s in raw:
        if int(s["sourceFrameIndex"]) in clipped:
            skipped_clipped += 1
        else:
            kept.append(s)
    if len(kept) < MIN_FRAMES or len(kept) < MIN_FRACTION * len(observed):
        raise Unavailable(f"subject {track['subjectId']}: only {len(kept)} of {len(observed)} observed frames are usable "
                          f"({skipped_clipped} dropped because the head touches the top of the picture)")
    top = [s["rawMeasurementCenter"][1] + s["rawMeasurementSize"][1] / 2 for s in kept]
    bottom = [s["rawMeasurementCenter"][1] - s["rawMeasurementSize"][1] / 2 for s in kept]
    median_top = statistics.median(top)
    if median_top <= 0:
        raise Unavailable(f"subject {track['subjectId']}: the head is at or below the floor plane (floor fit is wrong)")
    scale = height_m / median_top
    low, high = height_m / quantile(top, 0.9), height_m / quantile(top, 0.1)
    median_bottom = statistics.median(bottom)
    return {"subjectId": int(track["subjectId"]), "label": track.get("label"), "framesUsed": len(kept),
            "framesObserved": len(observed), "framesDroppedHeadClipped": skipped_clipped,
            "headTopAboveFloorUnits": round(median_top, 5), "feetOrCropEdgeAboveFloorUnits": round(median_bottom, 5),
            "visibleShareOfHeadHeight": round((median_top - median_bottom) / median_top, 3),
            "metersPerUnit": scale, "low": low, "high": high}


def estimate(tracking: dict, subjects_doc: dict | None = None, masks=None, height_m: float = DEFAULT_HEIGHT_M) -> dict:
    gravity = tracking["coordinates"]["gravityAlignment"]
    floor = {"status": gravity.get("status"), "identification": gravity.get("identification")}
    if floor["status"] != FLOOR_OK:
        raise Unavailable(f"no usable floor plane (status: {floor['status']}); head height above the floor cannot be measured")
    tracks, warnings = pick_subjects(tracking["tracks"], subjects_doc)
    if masks is None:
        warnings.append("no masks given: frames where the head is clipped by the top of the picture were not excluded")
    per_subject = [estimate_subject(t, height_m, masks) for t in tracks]
    values = [p["metersPerUnit"] for p in per_subject]
    value = statistics.median(values)
    if len(values) > 1 and (max(values) - min(values)) / value > SUBJECT_SPREAD_WARN:
        warnings.append("the subjects disagree about the scale by more than "
                        f"{int(SUBJECT_SPREAD_WARN * 100)}% ({', '.join(f'{v:.2f}' for v in values)}); the median was used")
    for p in per_subject:
        if (p["high"] - p["low"]) / 2 / p["metersPerUnit"] > FRAME_SPREAD_WARN:
            warnings.append(f"subject {p['subjectId']}: head height varies a lot between frames "
                            f"({p['low']:.2f}..{p['high']:.2f} m/unit); the person may not be standing upright on the floor")
        if p["feetOrCropEdgeAboveFloorUnits"] < -0.05 * p["headTopAboveFloorUnits"]:
            warnings.append(f"subject {p['subjectId']}: the bottom of the measurement is below the floor plane; the floor fit may be off")
    return {"schemaVersion": SCHEMA, "kind": "sceneScaleEstimate", "metersPerUnit": round(value, 4),
            "method": "head-top-above-floor", "assumedAdultHeightMeters": height_m, "floor": floor,
            "subjects": per_subject, "warnings": warnings}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tracking", type=Path, required=True, help="scene.tracking.json of the run")
    ap.add_argument("--subjects", type=Path, help="subjects.json (to use only human, ground-contact subjects)")
    ap.add_argument("--masks", type=Path, help="segmentation/masks.npz (to drop frames with a clipped head)")
    ap.add_argument("--human-height", type=float, default=DEFAULT_HEIGHT_M, help="assumed stature in metres")
    ap.add_argument("--output", type=Path, help="write the full estimate here (JSON)")
    args = ap.parse_args(argv)
    if not 1.4 <= args.human_height <= 2.1:
        print("--human-height must be between 1.4 and 2.1 m", file=sys.stderr)
        return 2
    try:
        tracking = json.loads(args.tracking.read_text())
        subjects_doc = json.loads(args.subjects.read_text()) if args.subjects else None
        masks = load_masks(args.masks)
        result = estimate(tracking, subjects_doc, masks, args.human_height)
    except Unavailable as error:
        print(f"scale: unavailable - {error}", file=sys.stderr)
        return 4
    except (OSError, KeyError, ValueError) as error:
        print(f"scale: cannot read the inputs - {error!r}", file=sys.stderr)
        return 2
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, indent=2) + "\n")
    for p in result["subjects"]:
        print(f"subject {p['subjectId']} '{p['label']}': {p['metersPerUnit']:.2f} m/unit "
              f"(range {p['low']:.2f}..{p['high']:.2f}), {p['framesUsed']}/{p['framesObserved']} frames, "
              f"visible share of head height {p['visibleShareOfHeadHeight']:.0%}")
    print(f"metersPerUnit = {result['metersPerUnit']}")
    for warning in result["warnings"]:
        print(f"WARNING: {warning}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
