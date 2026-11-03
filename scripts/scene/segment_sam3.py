#!/usr/bin/env python3
"""Segment stage with SAM 3: concept phrases (subjects.json) -> persistent per-subject masks, in the supervisor's format.

Drop-in replacement for the handoff's `pipeline/segment_subjects.py` (SAM 2.1 + hand-drawn box prompts). The files it
writes are byte-for-byte the same *kind* - `masks.npz` (packed bool masks, same keys), `mask_metadata.json`,
`validation.json`, `status.json`, `preview.mp4`, `preview_keyframes.jpg` - so `build_environment.py`,
`verify_scene.py` and `render_scene.py` run unchanged. To keep that true we IMPORT the supervisor's own helpers
(`prepare_frames` with decord, `source_timestamps`, `resolve_logits`, `render_previews`, ...) instead of copying them;
a missing `decord`/`cv2` is a hard error, never replaced by another reader.

How a subject is found
  * Each subject in subjects.json carries a `phrase` ("man in a dark coat walking on rubble") and `instances`.
  * SAM 3 gets the phrase on frame 0 and propagates through the whole clip; it also spawns new tracks for later
    detections, so a subject that enters the frame after frame 0 is still found.
  * If the phrase grounds nothing, the subject's `fallback_phrase` (the plain category, "man") is tried once in the
    same session; which phrase was used is printed and recorded in mask_metadata.json (`phrase_used`, `used_fallback`).
  * No selection UI: `instances: "one"` keeps the track with the highest summed per-frame probability (the most
    confident, longest-lived one); `"all"` takes the union of every track of the phrase.
  * Overlaps between subjects are resolved by `resolve_logits` (strongest score wins, ties go to the lower id) with
    the SAM 3 per-frame probability as the score.
  * Gates (hard errors, with the phrase named): a phrase that grounds nothing; a subject present in fewer than
    `--min-presence` (default 0.6) of the frames. Soft diagnostics (written to mask_metadata.json): empty frames,
    masks covering >80 % of the frame, sudden area jumps (x3 between neighbouring frames).

`mean_positive_logit` holds the SAM 3 probability of the chosen track on that frame (0-1), not a SAM 2 logit.
build_environment only records it as `segmentationLogit`; the definition is spelled out in mask_metadata.json.

Runs under the handoff's `runtime_bootstrap.py` like every other stage. SAM 3 needs CUDA (and ~its own memory).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from pathlib import Path

import numpy as np


class SegmentError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise SegmentError(message)


# ---------------------------------------------------------------- mask packing / selection (pure numpy) ----------
def pack_mask(mask):
    return np.packbits(np.asarray(mask, bool), axis=-1, bitorder="big")


def unpack_mask(packed, width):
    return np.unpackbits(packed, axis=-1, count=width, bitorder="big").astype(bool)


def track_weight(frames):
    """Total confidence of a track: summed per-frame probability (long and sure beats short and sure)."""
    return float(sum(prob for _packed, prob in frames.values()))


def select_track(tracks, instances, phrase):
    """tracks: {obj_id: {frame: (packed_mask, prob)}} -> {frame: (packed_mask, prob)} for one subject.
    `phrase` only appears in the error text (already quoted by the caller when a fallback was tried too)."""
    require(tracks, f"SAM 3 found nothing for {phrase} anywhere in the clip - describe the subject with other words "
                    f"(what it wears, what it does, where it is)")
    if instances == "one":
        best = max(sorted(tracks), key=lambda k: (track_weight(tracks[k]), -k))
        return dict(tracks[best])
    merged = {}
    for obj_id in sorted(tracks):
        for frame, (packed, prob) in tracks[obj_id].items():
            if frame in merged:
                old_packed, old_prob = merged[frame]
                merged[frame] = (np.bitwise_or(old_packed, packed), max(old_prob, prob))
            else:
                merged[frame] = (packed, prob)
    return merged


def presence(selected, width):
    return sorted(f for f, (packed, _p) in selected.items() if unpack_mask(packed, width).any())


# ---------------------------------------------------------------- SAM 3 adapter (mirrors infer/sam3_propose.py) ---
BPE_NAME = "bpe_simple_vocab_16e6.txt.gz"


def find_bpe_path(sam3_module):
    """SAM 3's BPE vocabulary, located explicitly (a vendored namespace package has no usable __file__)."""
    roots = list(getattr(sam3_module, "__path__", []))
    if getattr(sam3_module, "__file__", None):
        roots.append(os.path.dirname(sam3_module.__file__))
    candidates = []
    for root in roots:
        candidates.append(os.path.join(root, "assets", BPE_NAME))
        candidates.append(os.path.join(root, "sam3", "assets", BPE_NAME))
    for path in candidates:
        if os.path.exists(path):
            return path
    raise SegmentError(f"could not find SAM 3's {BPE_NAME}; looked in {candidates}")


class Sam3Backend:
    """Everything that touches the SAM 3 API lives here; segment code only sees `track()` results."""

    def __init__(self, source, checkpoint, version, score_threshold=None, new_det_threshold=None):
        self.source, self.checkpoint, self.version = source, checkpoint, version
        self.score_threshold, self.new_det_threshold = score_threshold, new_det_threshold
        self.model = None
        self.session = None
        self.size = None

    def load(self):
        sys.path.append(str(self.source))
        try:
            import sam3
            from sam3.model_builder import build_sam3_predictor
        except ImportError as err:
            raise SegmentError(f"SAM 3 is not importable from {self.source}: {err}") from err
        require(Path(self.checkpoint).is_file(), f"SAM 3 checkpoint not found: {self.checkpoint}")
        print(f"[sam3] loading {self.version} from {self.checkpoint}", flush=True)
        self.model = build_sam3_predictor(checkpoint_path=str(self.checkpoint), version=self.version,
                                          bpe_path=find_bpe_path(sam3), use_fa3=False)
        owner, node = None, self.model
        for _ in range(4):
            if node is None:
                break
            if hasattr(node, "score_threshold_detection"):
                owner = node
                break
            node = getattr(node, "model", None)
        if self.score_threshold is not None or self.new_det_threshold is not None:
            require(owner is not None, "this SAM 3 build exposes no detection thresholds to change")
            if self.score_threshold is not None:
                owner.score_threshold_detection = self.score_threshold
            if self.new_det_threshold is not None and hasattr(owner, "new_det_thresh"):
                owner.new_det_thresh = self.new_det_threshold
        if owner is not None:
            print(f"[sam3] detection thresholds: score {owner.score_threshold_detection}, "
                  f"new-object {getattr(owner, 'new_det_thresh', None)}", flush=True)

    def open(self, frames_dir, size):
        self.size = tuple(size)                          # (height, width) of the source video
        self.session = self.model.handle_request(
            dict(type="start_session", resource_path=str(frames_dir)))["session_id"]

    def track(self, phrase):
        """One phrase over the whole clip -> {obj_id: {frame: (packed_mask, prob)}} (empty masks dropped)."""
        self.model.handle_request(dict(type="reset_session", session_id=self.session))
        first = self.model.handle_request(dict(type="add_prompt", session_id=self.session, frame_index=0, text=phrase))
        per_frame = {0: first["outputs"]}
        for response in self.model.handle_stream_request(dict(type="propagate_in_video", session_id=self.session)):
            per_frame[int(response["frame_index"])] = response["outputs"]
        tracks = {}
        for frame, out in per_frame.items():
            ids = np.asarray(out["out_obj_ids"]).reshape(-1)
            masks = np.asarray(out["out_binary_masks"])
            probs = np.asarray(out["out_probs"]).reshape(-1)
            for i, obj_id in enumerate(ids.tolist()):
                mask = masks[i].astype(bool)
                if mask.ndim == 3:
                    mask = mask[0]
                if not mask.any():
                    continue
                require(mask.shape == self.size, f"SAM 3 mask {mask.shape} does not match the video {self.size}")
                prob = float(probs[i]) if i < len(probs) else 1.0
                tracks.setdefault(int(obj_id), {})[int(frame)] = (pack_mask(mask), max(prob, 1e-6))
        return tracks

    def close(self):
        if self.model is None:
            return
        try:
            if self.session is not None:
                self.model.handle_request(dict(type="close_session", session_id=self.session))
        except Exception as err:                         # noqa: BLE001 - best effort
            print(f"[sam3] could not close session: {err}")
        try:
            self.model.shutdown()
        except Exception:                                # noqa: BLE001
            pass


# ---------------------------------------------------------------- stage ----------------------------------------
def load_subjects(path):
    config = json.loads(Path(path).read_text(encoding="utf-8"))
    raw = config.get("subjects") if isinstance(config, dict) else config
    require(isinstance(raw, list) and raw, "subjects.json must contain a nonempty subjects list")
    subjects, ids = [], set()
    for item in raw:
        sid = item.get("id")
        require(isinstance(sid, int) and not isinstance(sid, bool) and sid > 0, "Subject IDs must be positive integers")
        require(sid not in ids, f"Repeated subject ID {sid}")
        ids.add(sid)
        phrase = " ".join(str(item.get("phrase", "")).split())
        require(phrase, f"Subject {sid} has no 'phrase' (this stage is concept-prompted)")
        instances = item.get("instances", "one")
        require(instances in ("one", "all"), f"Subject {sid}: instances must be 'one' or 'all'")
        fallback = " ".join(str(item.get("fallback_phrase") or "").split())
        subjects.append(dict(item, id=sid, phrase=phrase, fallback_phrase=fallback, instances=instances,
                             name=str(item.get("name", item.get("label", f"subject_{sid}"))),
                             label=str(item.get("label", item.get("name", f"subject_{sid}")))))
    return sorted(subjects, key=lambda s: s["id"])


def link_frames(frame_dir, link_dir, count):
    """A clean folder holding only the numbered frames (SAM 3 lists the whole directory it is given)."""
    link_dir.mkdir(parents=True, exist_ok=True)
    for index in range(count):
        name = f"{index:06d}.jpg"
        target = link_dir / name
        if not target.exists():
            os.symlink(os.path.relpath(frame_dir / name, link_dir), target)
    extra = {p.name for p in link_dir.iterdir()} - {f"{i:06d}.jpg" for i in range(count)}
    require(not extra, f"unexpected files in {link_dir}: {sorted(extra)[:3]}")


def run(args, backend, base):
    """`base` is the supervisor's segment_subjects module; `backend` provides load/open/track/close."""
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    started = time.time()

    def status(stage, **fields):
        value = dict(stage=stage, elapsed_seconds=round(time.time() - started, 2), **fields)
        base.write_json(output / "status.json", value)
        print(json.dumps(value), flush=True)

    try:
        for path in (args.video, args.subjects):
            require(Path(path).is_file(), f"Missing input: {path}")
        status("caching_source_frames")
        frame_dir, source, indices, actual_times, fps = base.prepare_frames(Path(args.video), output)
        height, width, count = source["source_height"], source["source_width"], source["source_frames"]
        subjects = load_subjects(args.subjects)
        time_config = {"timestamps_npz": str(Path(args.tracks).resolve())} if args.tracks else {}
        timestamps, time_reference = base.source_timestamps(time_config, Path(args.subjects), indices, actual_times)
        ids = np.asarray([s["id"] for s in subjects], dtype=np.int64)
        channels = len(ids)
        link_frames(frame_dir, output / "sam3_frames", count)

        status("loading_sam3", subjects=ids.tolist(), frames=count)
        backend.load()
        backend.open(output / "sam3_frames", (height, width))
        selected, summaries = {}, {}
        try:
            for subject in subjects:
                status("tracking_concept", subject=subject["id"], phrase=subject["phrase"])
                phrase_used, used_fallback = subject["phrase"], False
                tracks = backend.track(phrase_used)
                fallback = subject["fallback_phrase"]
                if not tracks and fallback and fallback != phrase_used:
                    print(f"[sam3] subject {subject['id']}: {phrase_used!r} found nothing; trying fallback {fallback!r}",
                          flush=True)
                    status("tracking_concept", subject=subject["id"], phrase=fallback, fallback=True)
                    phrase_used, used_fallback = fallback, True
                    tracks = backend.track(phrase_used)
                tried = repr(subject["phrase"]) if not used_fallback else f"{subject['phrase']!r} and then {fallback!r}"
                chosen = select_track(tracks, subject["instances"], tried)
                present = presence(chosen, width)
                fraction = len(present) / count
                require(fraction >= args.min_presence,
                        f"subject {subject['id']} ({subject['phrase']!r}) is present in {len(present)} of {count} frames "
                        f"({fraction:.0%} < {args.min_presence:.0%}); the phrase probably matched the wrong thing or "
                        f"SAM 3 lost the subject - describe it more specifically")
                selected[subject["id"]] = chosen
                summaries[str(subject["id"])] = dict(phrase=subject["phrase"], phrase_used=phrase_used,
                                                     used_fallback=used_fallback, instances=subject["instances"],
                                                     candidate_tracks=len(tracks), present_frames=len(present),
                                                     first_frame=present[0], last_frame=present[-1],
                                                     mean_probability=float(np.mean([chosen[f][1] for f in present])))
                print(f"[sam3] subject {subject['id']} {phrase_used!r}: {len(tracks)} track(s), "
                      f"present {len(present)}/{count}", flush=True)
        finally:
            backend.close()

        packed_path = output / ".masks_packed.npy"
        packed = np.lib.format.open_memmap(packed_path, mode="w+", dtype=np.uint8,
                                           shape=(count, channels, height, (width + 7) // 8))
        packed[:] = 0
        available = np.zeros((count, channels), dtype=bool)
        valid = np.zeros((count, channels), dtype=bool)
        areas = np.zeros((count, channels), dtype=np.int64)
        mean_score = np.full((count, channels), np.nan, dtype=np.float32)
        diagnostics = []
        allowed = np.ones(channels, dtype=bool)
        status("assembling_masks", frames=count)
        for frame in range(count):
            scores = np.full((channels, height, width), -1.0, dtype=np.float32)
            frame_available = np.zeros(channels, dtype=bool)
            for channel, subject in enumerate(subjects):
                entry = selected[subject["id"]].get(frame)
                if entry is None:
                    continue
                mask = unpack_mask(entry[0], width)
                scores[channel][mask] = entry[1]
                frame_available[channel] = True
            masks = base.resolve_logits(scores, ids, frame_available, allowed)
            packed[frame] = np.packbits(masks, axis=-1, bitorder="big")
            available[frame] = frame_available
            areas[frame] = masks.sum(axis=(1, 2))
            valid[frame] = available[frame] & (areas[frame] > 0)
            for channel, subject in enumerate(subjects):
                if valid[frame, channel]:
                    mean_score[frame, channel] = selected[subject["id"]][frame][1]
                fraction = areas[frame, channel] / (width * height)
                if available[frame, channel] and (fraction == 0 or fraction > 0.8):
                    diagnostics.append(dict(frame=frame, subject_id=subject["id"],
                                            flag="empty_mask" if fraction == 0 else "mask_covers_over_80_percent",
                                            area_fraction=float(fraction)))
        for channel, subject in enumerate(subjects):
            previous = None
            for frame in range(count):
                if not valid[frame, channel]:
                    continue
                if previous is not None and frame - previous[0] == 1:
                    ratio = areas[frame, channel] / max(1, previous[1])
                    if ratio > 3 or ratio < 1 / 3:
                        diagnostics.append(dict(frame=frame, subject_id=subject["id"], flag="area_jump",
                                                ratio=float(ratio)))
                previous = (frame, areas[frame, channel])

        packed.flush()
        status("saving_masks", frames=count, subjects=channels)
        target = output / "masks.npz"
        temporary = output / ".masks.npz.tmp"
        with temporary.open("wb") as stream:
            np.savez_compressed(stream, masks_packed=packed,
                                mask_shape=np.asarray([count, channels, height, width], dtype=np.int64),
                                frame_indices=indices, timestamps=timestamps, subject_ids=ids,
                                mask_valid=valid, prediction_available=available,
                                areas_px=areas, mean_positive_logit=mean_score)
        temporary.replace(target)
        with np.load(target, allow_pickle=False) as saved:
            require(np.array_equal(saved["frame_indices"], indices) and np.array_equal(saved["subject_ids"], ids),
                    "Serialized mask IDs/frames changed")
            require(np.array_equal(saved["areas_px"], areas), "Serialized mask areas changed")
            serialized = saved["masks_packed"]
            require(np.array_equal(serialized, packed), "Serialized packed mask changed")
            del serialized

        status("rendering_previews", frames=count)
        import cv2
        original_put_text = cv2.putText

        def put_text(image, text, *a, **k):               # the supervisor's caption names SAM2
            return original_put_text(image, text.replace("SAM2 selected-subject video propagation",
                                                         "SAM3 concept-prompted video tracking"), *a, **k)

        cv2.putText = put_text
        # render_previews picks its contact-sheet frames from each subject's prompt anchors; ours have none, so
        # the first frame each subject appears on plays that role.
        preview_subjects = [dict(s, prompts=[dict(frame=summaries[str(s["id"])]["first_frame"])]) for s in subjects]
        try:
            preview = base.render_previews(Path(args.video), packed, preview_subjects, indices, timestamps, fps,
                                           output, width, height)
        finally:
            cv2.putText = original_put_text

        ckpt = Path(args.checkpoint)
        metadata = dict(
            schema_version=1, method="SAM 3 concept-prompted video tracking; one phrase per subject",
            model=f"SAM3 ({args.version})", source_video=str(Path(args.video).resolve()), **source,
            subjects=subjects, subjects_json_sha256=base.sha256(Path(args.subjects)),
            sam3_source=str(Path(args.sam3_source).resolve()), checkpoint=str(ckpt.resolve()),
            checkpoint_sha256=base.sha256(ckpt), sam3_summaries=summaries, min_presence=args.min_presence,
            mask_file="masks.npz", mask_sha256=base.sha256(target), mask_shape=[count, channels, height, width],
            mask_width=width, mask_height=height, pixel_space="source", source_to_mask_transform="identity",
            masks_packing="np.packbits(bool_masks, axis=-1, bitorder='big')",
            masks_unpacking="np.unpackbits(masks_packed, axis=-1, count=mask_shape[3], bitorder='big').astype(bool)",
            overlap_policy="Exclusive pixel winner is the greatest SAM 3 track probability; exact ties go to lower subject ID; otherwise background zero",
            mask_valid_definition="SAM 3 produced a track mask for the subject on this frame and the exclusive mask is nonempty; does not establish semantic accuracy",
            identity_scope="One subject per concept phrase; 'one' keeps the track with the highest summed probability, 'all' the union of tracks",
            mean_positive_logit_definition="SAM 3 probability (0-1) of the chosen track on that frame - NOT a SAM2 logit; NaN where the mask is empty or unavailable",
            frame_indices=indices.tolist(), timestamps=timestamps.tolist(), timestamps_reference=time_reference,
            total_predicted_frames=int(available.any(axis=1).sum()),
            empty_mask_frames={str(s["id"]): int((areas[:, i] == 0).sum()) for i, s in enumerate(subjects)},
            diagnostics=diagnostics, preview=preview,
            quality_status="Awaiting visual review of full-video identity and boundaries",
            elapsed_seconds=time.time() - started)
        base.write_json(output / "mask_metadata.json", metadata)
        base.write_json(output / "validation.json", dict(
            valid=True, source_frames=count, predicted_frames=int(count), subjects=channels,
            all_source_frames_present=True, persistent_configured_ids=True, packed_mask_serialization_equal=True,
            source_resolution=[height, width], pixel_overlap_policy="max_sam3_probability",
            no_sparse_temporal_sampling=True, semantic_accuracy_verified=False))
        del packed
        packed_path.unlink()
        status("complete", mask_file=str(target), frames=count, subjects=channels)
        return 0
    except Exception as error:
        status("failed", error=repr(error))
        raise


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--video", type=Path, required=True)
    ap.add_argument("--subjects", type=Path, required=True)
    ap.add_argument("--tracks", type=Path, help="exported tracks.npz, for the exact source timestamps")
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--handoff-pipeline", type=Path, required=True, help="the handoff's pipeline/ folder (segment_subjects.py)")
    ap.add_argument("--sam3-source", type=Path, required=True, help="folder holding the sam3 package, e.g. CoT-RVS/sam3")
    ap.add_argument("--checkpoint", type=Path, required=True, help="sam3.pt")
    ap.add_argument("--version", default="sam3", choices=["sam3", "sam3.1"])
    ap.add_argument("--device", default="cuda")
    ap.add_argument("--memory-gb", type=float, default=32)
    ap.add_argument("--min-presence", type=float, default=0.6)
    ap.add_argument("--score-threshold", type=float, default=None)
    ap.add_argument("--new-det-threshold", type=float, default=None)
    args = ap.parse_args(argv)
    require(args.device.startswith("cuda"), "SAM 3 runs on CUDA only (set sam_device to \"cuda\" in the config)")
    require(math.isfinite(args.memory_gb) and args.memory_gb > 0, "memory-gb must be positive")
    require(0 < args.min_presence <= 1, "min-presence must be in (0, 1]")
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(args.handoff_pipeline.resolve()))
    import segment_subjects as base                       # the supervisor's helpers (decord, cv2 - no fallbacks)
    import torch
    require(torch.cuda.is_available(), "CUDA device requested but not available")
    device = torch.device(args.device)
    index = device.index if device.index is not None else torch.cuda.current_device()
    total = torch.cuda.get_device_properties(index).total_memory
    torch.cuda.set_per_process_memory_fraction(min(0.95, args.memory_gb * 2**30 / total), index)
    backend = Sam3Backend(args.sam3_source, args.checkpoint, args.version, args.score_threshold, args.new_det_threshold)
    return run(args, backend, base)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SegmentError as err:
        print(f"segment_sam3 FAILED: {err}", file=sys.stderr)
        sys.exit(1)
