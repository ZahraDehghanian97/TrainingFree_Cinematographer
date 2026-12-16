#!/usr/bin/env python3
"""Does the director turn a caption word into the right movement? Read straight from cached drafts.

For every sample of the list whose caption contains --word, and every director instructions version
given, count drafts that contain at least one of --acts:

    python3 scripts/et/check_vocabulary.py --scenes $E/scenes --list $E/scenes/lists/pure_n200_s0.txt \
        --word boom --acts pedestalUp pedestalDown --versions v11 v12

A version "v10" reads the unversioned drafts of the first benchmark runs.
"""

import argparse
import json
from pathlib import Path


def draft_file(scene_dir, caption, tag, version):
    if version == "v10":
        for name in (f"director-cache-{caption}-{tag}.json", f"director-cache-{caption}.json"):
            if (scene_dir / name).exists():
                return scene_dir / name
        return None
    path = scene_dir / f"director-cache-{caption}-{tag}-{version}.json"
    return path if path.exists() else None


def acts(draft):
    return [a.get("movement", {}).get("act") for s in draft.get("sections", []) for a in s.get("actions", [])]


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--scenes", type=Path, required=True)
    p.add_argument("--list", type=Path, required=True)
    p.add_argument("--word", required=True)
    p.add_argument("--acts", nargs="+", required=True)
    p.add_argument("--versions", nargs="+", required=True)
    p.add_argument("--model", default="openai/gpt-6-luna")
    p.add_argument("--caption", default="caption")
    p.add_argument("--show", type=int, default=5, help="print this many misses per version")
    args = p.parse_args()

    tag = "".join(c if c.isalnum() or c in "._-" else "_" for c in args.model)
    ids = []
    for sample_id in args.list.read_text().split():
        scene_dir = args.scenes / "video" / f"et_{sample_id}"
        text = (scene_dir / f"{args.caption}.txt").read_text(encoding="utf-8").strip()
        if args.word.lower() in text.lower():
            ids.append((sample_id, scene_dir, text))
    print(f"{len(ids)} captions contain '{args.word}'")
    for version in args.versions:
        hits, misses, missing = 0, [], 0
        for sample_id, scene_dir, text in ids:
            path = draft_file(scene_dir, args.caption, tag, version)
            if path is None:
                missing += 1
                continue
            found = acts(json.loads(path.read_text())["result"]["draft"])
            if any(a in args.acts for a in found):
                hits += 1
            else:
                misses.append((sample_id, text, found))
        have = len(ids) - missing
        print(f"  {version}: {hits}/{have} drafts use {'/'.join(args.acts)}" + (f"   ({missing} without a draft)" if missing else ""))
        for sample_id, text, found in misses[: args.show]:
            print(f"     miss {sample_id}: {found}\n          \"{text}\"")


if __name__ == "__main__":
    main()
