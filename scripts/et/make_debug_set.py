#!/usr/bin/env python3
"""Build a fixed debug set: a few dozen E.T. samples that each fix is checked on before a full rerun.

Groups, taken from find_suspects.py's report.json of each split (methods named pinned and free):
  trigger      runs that failed with "trigger was never reached"      (up to --per-split-cap per split)
  grounding    runs that failed with the grounding schema error        (all)
  pullout      pinned runs with the most false pull-out frames         (--pullout)
  boom         captions that say "boom" (E.T.'s camera-height words)   (--boom)
  free_worst   free runs with the lowest frame accuracy                (--free-worst)
  clean        both runs planned, accuracy >= --clean-accuracy, no unframed/floating flag (--clean, a regression check)
A sample can be in several groups. Choices are seeded, so the same inputs give the same set.

Writes <out>.txt (ids, one per line, for et-batch.ts and tfc_to_et.py) and <out>.json
({id: {"split": ..., "groups": [...]}}, for score_debug.py).

    python3 scripts/et/make_debug_set.py --report pure=$E/suspects/pure/report.json \
        --report mixed=$E/suspects/mixed/report.json --out $E/scenes/lists/debug_v1
"""

import argparse
import json
import random
from pathlib import Path


def failed_with(row, method, text):
    error = row["methods"].get(method, {}).get("error", "")
    return text in error


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--report", action="append", required=True, help="split=<find_suspects report.json>")
    p.add_argument("--out", type=Path, required=True, help="path without extension")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--per-split-cap", type=int, default=10, help="trigger failures kept per split")
    p.add_argument("--pullout", type=int, default=6)
    p.add_argument("--boom", type=int, default=8)
    p.add_argument("--free-worst", type=int, default=5)
    p.add_argument("--clean", type=int, default=15)
    p.add_argument("--clean-accuracy", type=float, default=0.8)
    args = p.parse_args()

    rng = random.Random(args.seed)
    rows = {}
    for spec in args.report:
        split, path = spec.split("=", 1)
        for sample_id, row in json.loads(Path(path).read_text()).items():
            rows[sample_id] = {**row, "split": split}
    groups = {}

    def add(group, ids):
        for sample_id in ids:
            groups.setdefault(sample_id, []).append(group)

    for split in sorted({r["split"] for r in rows.values()}):
        trig = sorted(i for i, r in rows.items() if r["split"] == split
                      and any(failed_with(r, m, "trigger was never reached") for m in r["methods"]))
        add("trigger", rng.sample(trig, min(len(trig), args.per_split_cap)))
    add("grounding", sorted(i for i, r in rows.items()
                            if any(failed_with(r, m, "environment_subject_bindings_v1") for m in r["methods"])))
    pinned = {i: r["methods"]["pinned"] for i, r in rows.items() if "accuracy" in r["methods"].get("pinned", {})}
    add("pullout", sorted((i for i in pinned if pinned[i]["falsePullOut"] > 0), key=lambda i: -pinned[i]["falsePullOut"])[: args.pullout])
    boom = sorted(i for i, r in rows.items() if "boom" in r["caption"].lower())
    add("boom", rng.sample(boom, min(len(boom), args.boom)))
    free = {i: r["methods"]["free"] for i, r in rows.items() if "accuracy" in r["methods"].get("free", {})}
    add("free_worst", sorted((i for i in free if i not in groups), key=lambda i: free[i]["accuracy"])[: args.free_worst])
    clean = sorted(i for i, r in rows.items() if i not in groups
                   and all("accuracy" in r["methods"].get(m, {}) and r["methods"][m]["accuracy"] >= args.clean_accuracy
                           for m in ("pinned", "free"))
                   and r["firstFrame"]["box"] is not None and r["track"]["hipVerticalRange"] < 0.25)
    add("clean", rng.sample(clean, min(len(clean), args.clean)))

    args.out.parent.mkdir(parents=True, exist_ok=True)
    ordered = sorted(groups, key=lambda i: (rows[i]["split"], i))
    args.out.with_suffix(".txt").write_text("\n".join(ordered) + "\n")
    args.out.with_suffix(".json").write_text(json.dumps(
        {i: {"split": rows[i]["split"], "groups": groups[i]} for i in ordered}, indent=1))
    counts = {}
    for i in ordered:
        for g in groups[i]:
            counts[g] = counts.get(g, 0) + 1
    print(f"{len(ordered)} samples -> {args.out.with_suffix('.txt')}")
    for g in ("trigger", "grounding", "pullout", "boom", "free_worst", "clean"):
        print(f"   {g:11s} {counts.get(g, 0):3d}")


if __name__ == "__main__":
    main()
