#!/usr/bin/env python3
"""Diagnostic: copy cached director drafts with one change, under a --draft-tag, so et-batch replays them.

  --variant no-move-subject   remove `targets` from translation moves (dolly, truck, pedestal); triggers,
                              constraints, follow/track/static and every other field stay as written.

Reads  <root>/video/et_<id>/director-cache-<caption>-<model>-<ver>.json   (never changed)
Writes <root>/video/et_<id>/director-cache-<caption>-<model>-<ver>-<tag>.json  only for drafts the change touches,
and the touched ids to --out-list. Then:
  npx ts-node --transpile-only scripts/et-batch.ts --root <root> --list <out-list> --caption <caption> \
      --shot <shot> --draft-tag <tag>
Only listed ids are run, so no fresh director call is made (each has its tagged copy).
"""
import argparse, copy, glob, json, os

MOVES = {"dollyIn", "dollyOut", "truckLeft", "truckRight", "pedestalUp", "pedestalDown"}

def strip_move_subjects(draft):
    changed = False
    for section in draft.get("sections", []):
        for action in section.get("actions", []):
            movement = action.get("movement", {})
            if movement.get("act") in MOVES and movement.get("targets"):
                del movement["targets"]
                changed = True
    return changed

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--root", required=True)
    p.add_argument("--list", required=True)
    p.add_argument("--caption", default="caption")
    p.add_argument("--version", default="v16")
    p.add_argument("--variant", choices=["no-move-subject"], default="no-move-subject")
    p.add_argument("--tag", default="nosubj")
    p.add_argument("--out-list", required=True)
    a = p.parse_args()
    touched = []
    for i in open(a.list).read().split():
        files = [f for f in glob.glob(f"{a.root}/video/et_{i}/director-cache-{a.caption}-*-{a.version}.json")]
        if len(files) != 1:
            print(f"skip {i}: {len(files)} base drafts"); continue
        data = json.load(open(files[0]))
        variant = copy.deepcopy(data)
        if not strip_move_subjects(variant["result"]["draft"]):
            continue
        out = files[0][: -len(".json")] + f"-{a.tag}.json"
        with open(out, "w") as f:
            json.dump(variant, f, indent=2); f.write("\n")
        touched.append(i)
    open(a.out_list, "w").write("\n".join(touched) + "\n")
    print(f"{len(touched)} drafts changed -> {a.out_list}")

if __name__ == "__main__":
    main()
