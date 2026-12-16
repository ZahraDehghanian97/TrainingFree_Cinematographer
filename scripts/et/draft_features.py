"""Which draft features go with the drop from the camera-only caption to the full caption (pinned, one split)."""
import glob, json, os, sys
E = os.environ["E"]
split = sys.argv[1] if len(sys.argv) > 1 else "mixed"
rep = json.load(open(f"{E}/suspects/final-caption-{split}/report.json"))
CAMERA_ONLY = {"follow", "track", "static"}

def draft(i, cap):
    files = [f for f in glob.glob(f"{E}/scenes-fit/video/et_{i}/director-cache-{cap}-*-v16*.json") if "timing-repair" not in f]
    return json.load(open(files[0]))["result"]["draft"] if files else None

def actions(d):
    return [a for s in d.get("sections", []) for a in s.get("actions", [])]

def feats(i):
    dc, dp = draft(i, "caption_cam"), draft(i, "caption")
    if not dc or not dp: return None
    ac, ap = actions(dc), actions(dp)
    acts = lambda xs: {a.get("movement", {}).get("act") for a in xs}
    moves = lambda xs: acts(xs) - CAMERA_ONLY - {None}
    rep_files = glob.glob(f"{E}/scenes-fit/video/et_{i}/director-cache-caption-*timing-repair*.json")
    return {
        "follow/track added": bool(acts(ap) & {"follow", "track"}) and not (acts(ac) & {"follow", "track"}),
        "static/hold added": "static" in acts(ap) and "static" not in acts(ac),
        "keepInFrame/constraint": any(a.get("constraints") for a in ap),
        "event trigger": any(a.get("trigger", {}).get("type") not in (None, "absoluteTime") for a in ap),
        "move has a subject": any(a.get("movement", {}).get("targets") for a in ap
                                  if a.get("movement", {}).get("act") not in CAMERA_ONLY),
        "move set differs from cam draft": moves(ap) != moves(ac),
        "more actions than cam draft": len(ap) > len(ac),
        "timing repaired": bool(rep_files),
    }

rows = []
for i, v in rep.items():
    m = v["methods"]
    if "accuracy" not in m.get("cam", {}) or "accuracy" not in m.get("cap", {}): continue
    f = feats(i)
    if f is None: continue
    rows.append((i, f, m["cam"]["accuracy"], m["cap"]["accuracy"], m.get("lamp", {}).get("accuracy")))

n = len(rows)
mean = lambda xs: sum(xs) / len(xs) if xs else float("nan")
print(f"{split}: {n} samples planned by both runs   cam acc {mean([r[2] for r in rows]):.3f}   cap acc {mean([r[3] for r in rows]):.3f}")
print(f"{'feature of the full-caption draft':34s} {'n':>4s} {'cap acc':>8s} {'drop':>6s} | {'n':>4s} {'cap acc':>8s} {'drop':>6s}   (with | without)")
for k in rows[0][1]:
    w = [r for r in rows if r[1][k]]; wo = [r for r in rows if not r[1][k]]
    fmt = lambda g: f"{len(g):4d} {mean([r[3] for r in g]):8.3f} {mean([r[2]-r[3] for r in g]):6.3f}"
    print(f"{k:34s} {fmt(w)} | {fmt(wo)}")
same = [r for r in rows if not any(r[1].values())]
print(f"\nnone of these features: {len(same)} samples, cam {mean([r[2] for r in same]):.3f}, cap {mean([r[3] for r in same]):.3f}")
out = f"{E}/suspects/final-caption-{split}/draft_features.json"
json.dump({i: {"features": f, "cam": c, "cap": p, "lamp": l} for i, f, c, p, l in rows}, open(out, "w"), indent=1)
print("per sample ->", out)
