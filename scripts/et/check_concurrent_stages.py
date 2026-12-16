#!/usr/bin/env python3
"""Same-trigger actions that today get different lengths: combined moves or independent layers? Read-only.

The timeline (src/timeline/timing.ts, scheduleActions) gives an action without movement.duration the time
to the next independent start, divided by 1 + the number of actions chained after its end. Two actions with
the same trigger can therefore end at different times: the one with a successor stops at the next stage, the
other runs on. That is right for a layer meant to continue ("a slow pedestal throughout") and wrong for a
combined move ("then a boom bottom-push-in, then a push-in", 2015_sHqb1FwBP2Y_00034_00000).

This lists every cached director draft with such a stage, with its caption, so a sample of them can be read
and classified by hand before deciding how the timeline should size a stage.

    $PY scripts/et/check_concurrent_stages.py --roots $E/scenes-fit $E/scenes --version v13 \
        [--model openai/gpt-6-luna] [--sample 20] [--seed 0] --out $E/suspects/concurrent_stages
"""

import argparse
import json
import random
import re
from pathlib import Path


def model_tag(model):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", model)


def required_end_parents(trigger):
    """Action ids whose END this trigger needs (as timing.ts requiredEnds): AND = union, OR = in every branch."""
    if not isinstance(trigger, dict):
        return set()
    if "triggers" in trigger:
        sets = [required_end_parents(t) for t in trigger["triggers"]]
        if not sets:
            return set()
        if trigger.get("operator") == "and":
            return set().union(*sets)
        return set.intersection(*sets)
    if trigger.get("type") == "relativeTime" and trigger.get("reference") == "end":
        return {trigger.get("actionId")}
    return set()


def chain_depths(actions):
    """Number of actions chained after each action's end (the divisor timing.ts uses, minus one)."""
    children = {}
    for a in actions:
        for parent in required_end_parents(a.get("trigger")):
            children.setdefault(parent, set()).add(a["id"])
    memo = {}

    def depth(i, seen=()):
        if i in memo:
            return memo[i]
        if i in seen:
            return 0
        d = max([1 + depth(c, seen + (i,)) for c in children.get(i, ())], default=0)
        memo[i] = d
        return d

    return {a["id"]: depth(a["id"]) for a in actions}, children


def uneven_stages(draft):
    """Groups of 2+ same-trigger actions, without durations, whose members get different chain depths."""
    found = []
    for section in draft.get("sections", []):
        actions = [a for a in section.get("actions", []) if isinstance(a, dict) and "id" in a]
        depths, children = chain_depths(actions)
        groups = {}
        for a in actions:
            groups.setdefault(json.dumps(a.get("trigger"), sort_keys=True), []).append(a)
        for key, members in groups.items():
            implicit = [m for m in members if (m.get("movement") or {}).get("duration") is None]
            if len(implicit) < 2 or len({depths[m["id"]] for m in implicit}) < 2:
                continue
            found.append({
                "trigger": json.loads(key),
                "members": [{"id": m["id"], "act": (m.get("movement") or {}).get("act"),
                             "duration": (m.get("movement") or {}).get("duration"),
                             "chainAfter": depths[m["id"]],
                             "next": sorted(children.get(m["id"], ()))} for m in members],
            })
    return found


def describe_trigger(t):
    if "triggers" in t:
        return f"{t.get('operator')}(" + ", ".join(describe_trigger(x) for x in t["triggers"]) + ")"
    if t.get("type") == "absoluteTime":
        return f"at {t.get('time')} s"
    if t.get("type") == "relativeTime":
        return f"{t.get('reference')} of {t.get('actionId')}" + (f" {t.get('offset'):+}" if t.get("offset") else "")
    return t.get("type", "?")


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--roots", type=Path, nargs="+", required=True)
    p.add_argument("--version", default="v13")
    p.add_argument("--model", default="openai/gpt-6-luna")
    p.add_argument("--sample", type=int, default=20)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()

    pattern = f"director-cache-*-{model_tag(args.model)}-{args.version}.json"
    seen, rows, drafts, with_groups = set(), [], 0, 0
    for root in args.roots:
        for f in sorted((root / "video").glob(f"et_*/{pattern}")):
            caption = f.name[len("director-cache-"):].split(f"-{model_tag(args.model)}-")[0]
            key = (f.parent.name, caption)
            if key in seen:   # pinned and free share drafts (copied between roots)
                continue
            seen.add(key)
            doc = json.loads(f.read_text())
            result = doc.get("result", {})
            draft = result.get("draft", result)
            drafts += 1
            actions = [a for s in draft.get("sections", []) for a in s.get("actions", [])]
            triggers = [json.dumps(a.get("trigger"), sort_keys=True) for a in actions]
            if len(triggers) != len(set(triggers)):
                with_groups += 1
            for stage in uneven_stages(draft):
                rows.append({"sample": f.parent.name[3:], "caption": caption, "text": doc.get("prompt", ""),
                             "duration": doc.get("duration"), **stage})

    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "stages.json").write_text(json.dumps(rows, indent=1, ensure_ascii=False))
    print(f"{drafts} drafts ({args.version}, {args.model}); {with_groups} have actions sharing a trigger; "
          f"{len(rows)} stages whose members would end at different times today "
          f"({len({(r['sample'], r['caption']) for r in rows})} drafts)")
    by_caption = {}
    for r in rows:
        by_caption[r["caption"]] = by_caption.get(r["caption"], 0) + 1
    print("   by caption field: " + ", ".join(f"{k} {v}" for k, v in sorted(by_caption.items())))

    random.Random(args.seed).shuffle(rows)
    pick = rows[: args.sample]
    lines = ["# Same-trigger stages with uneven lengths: classify each\n",
             "For each: **C** = combined move (members should end together), **L** = independent layer "
             "(the longer member should run on), **?** = unclear.\n"]
    for n, r in enumerate(pick, 1):
        members = "; ".join(f"{m['act']} (`{m['id']}`, {m['chainAfter']} after it"
                            + (f": {', '.join(m['next'])}" if m["next"] else "") + ")" for m in r["members"])
        lines.append(f"{n}. `{r['sample']}` [{r['caption']}] {r['duration']} s: \"{r['text']}\"\n"
                     f"    - stage starts {describe_trigger(r['trigger'])}: {members}\n"
                     f"    - verdict: \n")
    (args.out / "sample.md").write_text("\n".join(lines), encoding="utf-8")
    for line in lines[2:]:
        print(line)
    print(f"-> {args.out}/stages.json (all), {args.out}/sample.md ({len(pick)} to classify)")


if __name__ == "__main__":
    main()
