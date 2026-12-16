#!/usr/bin/env python3
"""E.T.'s CLaTr score (100 x cosine of trajectory and caption embeddings), as DIRECTOR computes it.

What is reused from DIRECTOR, not re-implemented:
  - the encoders: clatr/src/models/actor.py ACTORStyleEncoder, built with the sizes in
    configs/diffuser/clatr/temos.yaml, weights from the official clatr-e100.ckpt
    (only the trajectory and text encoders are needed; CLaTr's training code is not)
  - the trajectory feature: TrajectoryDataset.get_feature (6D rotation + translation,
    first position and velocities standardized with configs/dataset/standardization/0300.yaml),
    padded to 300 frames with a mask
  - the text: the dataset's precomputed CLIP sequence features, caption_clip/seq/<id>.npy
    (DIRECTOR always scores against this camera + character caption), padded to 77
  - the score: CLaTrScore = max(0, mean over samples of 100 x cosine), sample_mean encoding

    $PY_ET scripts/et/evaluate_clatr.py --et .../et-data --director .../DIRECTOR \
        --checkpoint .../checkpoints/clatr-e100.ckpt --list <list> --pred gt|<folder>
"""

import argparse
import json
import sys
from pathlib import Path

import numpy as np

NUM_CAMS = 300
MAX_TEXT = 77
ENCODER = dict(vae=True, latent_dim=256, ff_size=1024, num_layers=6, num_heads=4, dropout=0.1, activation="gelu")


def read_poses(path):
    rows = np.loadtxt(path, ndmin=2).reshape(-1, 3, 4)
    c2w = np.tile(np.eye(4), (len(rows), 1, 1))
    c2w[:, :3, :4] = rows
    return c2w


def load_standardization(director):
    import yaml
    cfg = yaml.safe_load((Path(director) / "configs/dataset/standardization/0300.yaml").read_text())
    return {k: np.asarray(cfg[k], float) for k in ("norm_mean", "norm_std", "shift_mean", "shift_std")}, bool(cfg["velocity"])


def trajectory_feature(c2w, std, velocity=True):
    """DIRECTOR TrajectoryDataset.get_feature, in numpy: (9, frames)."""
    trans = c2w[:, :3, 3].copy()
    if velocity:
        trans = np.concatenate([trans[:1], trans[1:] - trans[:-1]])
    trans[0] = (trans[0] - std["shift_mean"]) / std["shift_std"]
    trans[1:] = (trans[1:] - std["norm_mean"]) / std["norm_std"]
    rot6d = np.transpose(c2w[:, :3, :2], (0, 2, 1)).reshape(-1, 6)
    return np.hstack([rot6d, trans]).T


def load_encoders(director, checkpoint):
    import torch
    sys.path.insert(0, str(director))
    from clatr.src.models.actor import ACTORStyleEncoder
    traj_enc = ACTORStyleEncoder(num_feats=9, **ENCODER)
    text_enc = ACTORStyleEncoder(num_feats=512, **ENCODER)
    state = torch.load(checkpoint, map_location="cpu", weights_only=False)["state_dict"]
    for prefix, enc in (("traj_encoder.", traj_enc), ("text_encoder.", text_enc)):
        part = {k[len(prefix):]: v for k, v in state.items() if k.startswith(prefix)}
        missing, unexpected = enc.load_state_dict(part, strict=False)
        real_missing = [k for k in missing if not k.endswith("pe")]   # the positional table is not stored
        if real_missing or unexpected:
            raise RuntimeError(f"{prefix}: missing {real_missing}, unexpected {unexpected}")
        enc.eval()
    return traj_enc, text_enc


def encode(encoder, x, mask):
    import torch
    with torch.no_grad():
        out = encoder(torch.tensor(x, dtype=torch.float32)[None], torch.tensor(mask)[None])
    return out[0, 0].numpy()            # VAE: token 0 is the mean (sample_mean)


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--et", type=Path, required=True)
    p.add_argument("--director", type=Path, required=True)
    p.add_argument("--checkpoint", type=Path, required=True)
    p.add_argument("--list", type=Path, required=True)
    p.add_argument("--pred", required=True, help="'gt' or a folder of <id>.txt trajectories")
    p.add_argument("--out", type=Path, default=None)
    args = p.parse_args()

    std, velocity = load_standardization(args.director)
    traj_enc, text_enc = load_encoders(args.director, args.checkpoint)
    per_sample, skipped = {}, []
    for sample_id in args.list.read_text().split():
        path = (args.et / "traj" if args.pred == "gt" else Path(args.pred)) / f"{sample_id}.txt"
        if not path.exists():
            skipped.append(sample_id)
            continue
        c2w = read_poses(path)[:NUM_CAMS]
        feat = trajectory_feature(c2w, std, velocity)
        x = np.zeros((NUM_CAMS, 9), np.float32)
        x[: feat.shape[1]] = feat.T
        mask = np.zeros(NUM_CAMS, bool)
        mask[: feat.shape[1]] = True
        text = np.load(args.et / "caption_clip" / "seq" / f"{sample_id}.npy").astype(np.float32)[:MAX_TEXT]
        t = np.zeros((MAX_TEXT, text.shape[1]), np.float32)
        t[: len(text)] = text
        tmask = np.zeros(MAX_TEXT, bool)
        tmask[: len(text)] = True
        a, b = encode(traj_enc, x, mask), encode(text_enc, t, tmask)
        per_sample[sample_id] = float(100 * a @ b / (np.linalg.norm(a) * np.linalg.norm(b)))
    scores = np.array(list(per_sample.values()))
    result = {"pred": args.pred, "list": str(args.list), "samples": len(scores), "skipped": len(skipped),
              "clatrScore": float(max(0.0, scores.mean())) if len(scores) else None,
              "clatrScoreStd": float(scores.std()) if len(scores) else None}
    print(json.dumps(result, indent=2))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps({**result, "perSample": per_sample, "skippedIds": skipped}, indent=2))


if __name__ == "__main__":
    main()
