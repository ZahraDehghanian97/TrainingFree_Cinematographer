#!/usr/bin/env python3
"""Run LAMP's planner on E.T. samples (the same lists and captions as our planner).

Reuses run_planner.py step by step: the model is loaded once, then for each sample
  object phase:  "<caption>. Generate Object Trajectory: "   (E.T.'s caption describes the character)
  camera phase:  "<caption>  Generate Camera Tags: "
and LAMP's own scripts and projection code, exactly as for the pianist runs. Output per
sample: <out-root>/<id>/seed<k>/ with lamp_path.npz and run.json. E.T.'s real character
track replaces LAMP's imagined one when the path is placed (scripts/et/lamp_et_place.py).

    $W/lamp_venv/bin/python scripts/competitors/lamp/run_planner_et.py --lamp-root $W/lamp \
        --scenes /media/external20/arian_fathi/work/et/scenes --list <list> --caption caption \
        --out-root $W/runs/lamp_et/caption [--shard 0/2] [--seeds 0]
"""

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_planner as rp  # noqa: E402


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--lamp-root", type=Path, required=True)
    p.add_argument("--model-path", type=Path, default=None)
    p.add_argument("--scenes", type=Path, required=True, help="the E.T. scene root (et_to_scene.py --root)")
    p.add_argument("--list", type=Path, required=True)
    p.add_argument("--caption", choices=["caption", "caption_cam"], default="caption")
    p.add_argument("--out-root", type=Path, required=True)
    p.add_argument("--seeds", type=int, nargs="+", default=[0])
    p.add_argument("--shard", default=None, help="k/n")
    p.add_argument("--dtype", default="float32", choices=["float32", "bfloat16", "float16"])
    p.add_argument("--threads", type=int, default=16)
    p.add_argument("--overwrite", action="store_true")
    args = p.parse_args()
    args.no_video = True     # run_one's guide video is not needed here

    lamp_root = args.lamp_root.resolve()
    args.model_path = (args.model_path or lamp_root / "src" / "qwen_checkpoints" / "LAMP-Qwen-2.5-VL").resolve()
    ids = args.list.read_text().split()
    if args.shard:
        k, n = (int(v) for v in args.shard.split("/"))
        ids = [x for i, x in enumerate(ids) if i % n == k]
    jobs = [(i, s) for i in ids for s in args.seeds
            if args.overwrite or not (args.out_root / i / f"seed{s}" / "run.json").exists()]
    if not jobs:
        print("nothing to do")
        return
    print(f"loading planner ({args.dtype}, {args.threads} threads) for {len(jobs)} runs ...")
    processor, model = rp.load_planner(lamp_root, args.model_path, args.dtype, args.threads)
    Pipeline = rp.load_projection(lamp_root)
    summary = []
    for n_done, (sample_id, seed) in enumerate(jobs, 1):
        caption = (args.scenes / "video" / f"et_{sample_id}" / f"{args.caption}.txt").read_text(encoding="utf-8").strip()
        d = args.out_root / sample_id / f"seed{seed}"
        t0 = time.time()
        try:
            r = rp.run_one(lamp_root, processor, model, Pipeline, d, caption.rstrip("."), caption, seed, args)
            summary.append({"id": sample_id, "seed": seed, "ok": True, "chain": r["cameraChain"]})
            print(f"[{n_done}/{len(jobs)}] {sample_id} s{seed}: {r['cameraChain']} ({time.time() - t0:.0f} s)")
        except Exception as e:   # one bad reply must not stop the batch
            msg = getattr(e, "stderr", None) or str(e)
            d.mkdir(parents=True, exist_ok=True)
            (d / "error.txt").write_text(str(msg), encoding="utf-8")
            summary.append({"id": sample_id, "seed": seed, "ok": False, "error": str(msg).strip()[-300:]})
            print(f"[{n_done}/{len(jobs)}] {sample_id} s{seed}: FAILED {str(msg).strip()[-200:]}")
    args.out_root.mkdir(parents=True, exist_ok=True)
    name = f"summary-{args.list.stem}" + (f"-shard{args.shard.replace('/', 'of')}" if args.shard else "") + ".json"
    (args.out_root / name).write_text(json.dumps(summary, indent=1))
    print(f"\n{sum(x['ok'] for x in summary)}/{len(summary)} ok -> {args.out_root / name}")


if __name__ == "__main__":
    main()
