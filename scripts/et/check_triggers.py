#!/usr/bin/env python3
"""Why do "the character stops" triggers never fire? Our detector vs E.T.'s notion of static.

Our pipeline (src/environment/trigger-events.ts) fires a velocity trigger at the first time
the subject's INSTANTANEOUS speed satisfies the comparison, with a 1e-7 m/s tolerance. The E.T.
scenes give the subject a position key per frame with linear interpolation, so that speed is
simply |p[k+1] - p[k]| x fps: every frame-to-frame wobble of the estimated hip counts as motion.

E.T. labels the character static far more loosely (the-exceptional-trajectories,
configs/captioning/char/segment_char.yaml and src/processing/segmentation.py): a frame is
static when EACH axis of the velocity is at most 0.22 m/s, then labels are majority-smoothed
and short chunks are merged away. So a caption can say "stays still" while our detector never
sees a speed under the director's threshold.

For each sample of the list and each velocity trigger in its cached director draft:
  ours        does our detector fire (same rule: instantaneous speed, linear keys, 1e-7 tolerance)
  min speed   the lowest instantaneous speed in the clip (m/s; projected if the trigger has a direction)
  smoothed    would it fire on speed averaged over --smooth seconds (the first idea; kept for comparison)
  --stop-speed  what-if with the pipeline's rule: net speed (distance covered / time) over a centred
              --smooth window, as src/environment/trigger-events.ts now evaluates "stops" / "starts moving"
  E.T. still  share of frames E.T. itself labels static (char_segments, when the dataset has it),
              else the per-axis 0.22 m/s rule without E.T.'s smoothing (marked ~)

    python3 scripts/et/check_triggers.py --scenes <scene root> --list <ids> [--et .../et-data] [--out x.json]
"""

import argparse
import json
from pathlib import Path

import numpy as np

EPS = 1e-7                 # trigger-events.ts DEFAULT_VALUE_TOLERANCE
ET_CHAR_STATIC = 0.22      # E.T. segment_char.yaml static_threshold (per axis, m/s)
OPS = {
    "lessThan": lambda v, t: v < t - EPS,
    "lessThanOrEqual": lambda v, t: v <= t + EPS,
    "equal": lambda v, t: np.abs(v - t) <= EPS,
    "greaterThanOrEqual": lambda v, t: v >= t - EPS,
    "greaterThan": lambda v, t: v > t + EPS,
    "notEqual": lambda v, t: np.abs(v - t) > EPS,
}


def walk(trigger):
    if isinstance(trigger, dict) and "triggers" in trigger:
        for child in trigger["triggers"]:
            yield from walk(child)
    elif isinstance(trigger, dict):
        yield trigger


def draft_triggers(draft):
    for section in draft.get("sections", []):
        for action in section.get("actions", []):
            for leaf in walk(action.get("trigger", {})):
                yield action.get("id", "?"), leaf


def subject_track(scene_dir):
    env_path = next(p for p in sorted((scene_dir / "environment").glob("*.json")) if p.name != "manifest.json")
    env = json.loads(env_path.read_text())
    subject = next(e for e in env["entities"] if e.get("layout", {}).get("role") == "subject")
    keys = subject["transform"]["position"]["keyframes"]
    return np.array([k["t"] for k in keys], float), np.array([k["value"] for k in keys], float)


def first_held(times, ok, hold_frames):
    """Start of the first run of at least hold_frames consecutive True values (None: never)."""
    run = 0
    for index, flag in enumerate(ok):
        run = run + 1 if flag else 0
        if run >= hold_frames:
            return float(times[index - hold_frames + 1])
    return None


def first_fire(times, values, op, threshold):
    hit = OPS[op](values, threshold)
    idx = np.flatnonzero(hit)
    return float(times[idx[0]]) if len(idx) else None


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--scenes", type=Path, required=True)
    p.add_argument("--list", type=Path, required=True)
    p.add_argument("--et", type=Path, default=None, help="et-data, for E.T.'s own char_segments")
    p.add_argument("--caption", default="caption")
    p.add_argument("--smooth", type=float, default=0.5, help="seconds of moving average for the 'smoothed' column")
    p.add_argument("--model", default="openai/gpt-6-luna",
                   help="whose cached draft to read (the batch runs used Luna); a scene may also hold an Astra draft")
    p.add_argument("--prompt-version", default=None,
                   help="director instructions version of the draft, e.g. v11 (default: the newest draft of that model)")
    p.add_argument("--stop-speed", type=float, default=None,
                   help="what-if: 'speed = / <= / < below this' reads as stopped (smoothed speed <= this), "
                        "'speed > / >= below this' as moving (smoothed speed > this)")
    p.add_argument("--stop-hold", type=float, default=0.0,
                   help="what-if: the stopped / moving state must last this many seconds before it counts")
    p.add_argument("--window-edge", choices=["shrink", "shift"], default="shift",
                   help="what-if net-speed window at the clip ends: shift = full length, moved inside the clip "
                        "(trigger-events.ts since v17); shrink = cut short (before v17)")
    p.add_argument("--out", type=Path, default=None)
    args = p.parse_args()

    rows, no_velocity, no_draft = [], [], []
    for sample_id in args.list.read_text().split():
        scene_dir = args.scenes / "video" / f"et_{sample_id}"
        tag = "".join(c if c.isalnum() or c in "._-" else "_" for c in args.model)   # et-batch.ts modelTag
        if args.prompt_version:
            caches = [scene_dir / f"director-cache-{args.caption}-{tag}-{args.prompt_version}.json"]
        else:   # versioned drafts (et-batch.ts) and the older unversioned ones; newest first
            caches = sorted(scene_dir.glob(f"director-cache-{args.caption}-{tag}-v*.json"))
            caches += [scene_dir / f"director-cache-{args.caption}-{tag}.json"]
            if args.model == "openai/gpt-6-luna":
                caches.append(scene_dir / f"director-cache-{args.caption}.json")
            caches = sorted((c for c in caches if c.exists()), key=lambda c: -c.stat().st_mtime)
        caches = [c for c in caches if c.exists()]
        if not caches:
            no_draft.append(sample_id)
            continue
        cache = json.loads(caches[0].read_text())
        draft = cache["result"]["draft"]
        times, pos = subject_track(scene_dir)
        dt = np.diff(times)
        vel = np.diff(pos, axis=0) / dt[:, None]            # linear keys: constant velocity per frame
        mid = times[:-1]                                    # value holds from each key to the next
        speed = np.linalg.norm(vel, axis=1)
        k = max(1, int(round(args.smooth / float(np.median(dt)))))
        smooth = np.convolve(speed, np.ones(k) / k, mode="valid") if len(speed) >= k else speed
        et_static = None
        if args.et is not None and (args.et / "char_segments" / f"{sample_id}.npy").exists():
            et_static = float((np.load(args.et / "char_segments" / f"{sample_id}.npy") == 0).mean())
        approx_static = float((np.abs(vel).max(axis=1) <= ET_CHAR_STATIC).mean())
        found = False
        for action_id, trig in draft_triggers(draft):
            if trig.get("type") != "velocity":
                continue
            found = True
            direction = trig.get("direction")
            if direction:
                d = np.array([direction["x"], direction["y"], direction["z"]], float)
                values, svalues = vel @ (d / np.linalg.norm(d)), None
            else:
                values, svalues = speed, smooth
            op, thr = trig.get("operator"), float(trig.get("speed", np.nan))
            rows.append({
                "id": sample_id, "action": action_id, "operator": op, "threshold": thr,
                "direction": direction, "duration": float(times[-1]), "onset": bool(trig.get("onset")),
                "oursFiresAt": first_fire(mid, values, op, thr),
                "minSpeed": float(values.min()), "p10Speed": float(np.percentile(values, 10)),
                "medianSpeed": float(np.median(values)),
                "smoothedFiresAt": None if svalues is None else first_fire(mid[: len(svalues)], svalues, op, thr),
                "kind": ("stopped" if direction is None and op in ("equal", "lessThan", "lessThanOrEqual")
                         and args.stop_speed is not None and thr < args.stop_speed
                         else "moving" if direction is None and op in ("greaterThan", "greaterThanOrEqual")
                         and args.stop_speed is not None and thr < args.stop_speed else "literal"),
                "whatIfFiresAt": None,
                "etStatic": et_static, "etStaticApprox": approx_static,
                "caption": (scene_dir / f"{args.caption}.txt").read_text(encoding="utf-8").strip(),
            })
        hold = max(1, int(round(args.stop_hold / float(np.median(dt))))) if args.stop_hold > 0 else 1
        # As in trigger-events.ts createNetSpeed: distance covered across a centred window / its length.
        # Jitter that goes back and forth cancels. At the clip ends the window is either cut short (shrink,
        # before v17) or kept at full length and moved inside the clip (shift, v17).
        half = max(1, int(round(args.smooth / 2 / float(np.median(dt)))))
        n = len(times) - 1
        if args.window_edge == "shift":
            span = min(n, 2 * half)
            lo = np.clip(np.arange(n + 1) - half, 0, n - span)
            hi = lo + span
        else:
            lo = np.clip(np.arange(n + 1) - half, 0, n)
            hi = np.clip(np.arange(n + 1) + half, 0, n)
        net = np.linalg.norm(pos[hi] - pos[lo], axis=1) / (times[hi] - times[lo])
        for r in rows:
            if r["id"] == sample_id and r["kind"] != "literal":
                literal_ok = OPS[r["operator"]](np.r_[speed, speed[-1:]], r["threshold"]) if r["kind"] == "stopped" else False
                ok = (net <= args.stop_speed) | literal_ok if r["kind"] == "stopped" else net > args.stop_speed
                if r["onset"]:   # as resolveEventSceneTime: the first time it holds after it has not held
                    first_false = first_held(times, ~ok, 1)
                    later = None if first_false is None else first_held(times[times >= first_false], ok[times >= first_false], hold)
                    r["whatIfFiresAt"] = later
                else:
                    r["whatIfFiresAt"] = first_held(times, ok, hold)
        if not found:
            no_velocity.append(sample_id)

    print(f"{len(rows)} velocity triggers in {len({r['id'] for r in rows})} samples;"
          f" {len(no_velocity)} samples without one; {len(no_draft)} without a cached draft\n")
    print(f"{'sample':32s} {'rule':>16s} {'ours':>6s} {'min':>5s} {'p10':>5s} {'med':>5s} {'smooth':>6s} {'E.T. still':>10s}")
    for r in rows:
        rule = f"{'<=' if 'OrEqual' in str(r['operator']) else '<' if r['operator'] == 'lessThan' else str(r['operator'])[:6]} {r['threshold']:.3g}"
        fire = lambda t: "never" if t is None else f"{t:.2f}s"
        still = f"{100 * r['etStatic']:.0f}%" if r["etStatic"] is not None else f"~{100 * r['etStaticApprox']:.0f}%"
        print(f"{r['id']:32s} {rule:>16s} {fire(r['oursFiresAt']):>6s} {r['minSpeed']:5.2f} {r['p10Speed']:5.2f}"
              f" {r['medianSpeed']:5.2f} {fire(r['smoothedFiresAt']):>6s} {still:>10s}")
    if args.stop_speed is not None:
        print(f"\nwhat-if: stopped = net speed over a {args.smooth:g} s centred window ({args.window_edge} at the ends)"
              f" <= {args.stop_speed:g} m/s, moving = above it, held for {args.stop_hold:g} s; onset = after it has not held")
        for r in rows:
            if r["kind"] != "literal":
                f = lambda t: "never" if t is None else f"{t:.2f}s"
                print(f"   {r['id']:32s} {r['action'][:28]:28s} {r['kind']:8s}{' onset' if r['onset'] else '      '} ours {f(r['oursFiresAt']):>6s}"
                      f" -> what-if {f(r['whatIfFiresAt']):>6s} of {r['duration']:.2f}s")
    early = [r for r in rows if r["operator"] in ("greaterThan", "greaterThanOrEqual") and r["oursFiresAt"] == 0.0
             and r["threshold"] < 0.3 and not r["direction"]]
    if early:
        print(f"\n'moving' triggers that fire at 0.00 s on track noise alone (silently): {len(early)}")
    never = [r for r in rows if r["oursFiresAt"] is None]
    if never:
        thr = np.array([r["threshold"] for r in never])
        mins = np.array([r["minSpeed"] for r in never])
        print(f"\nnever fire: {len(never)}.  thresholds used: {sorted({float(x) for x in np.round(thr, 3)})}")
        print(f"  lowest speed reached vs threshold: median {np.median(mins):.2f} m/s against median {np.median(thr):.2f} m/s")
        print(f"  would fire with {args.smooth:g} s smoothing: {sum(r['smoothedFiresAt'] is not None for r in never)}/{len(never)}")
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps({"triggers": rows, "noVelocityTrigger": no_velocity, "noDraft": no_draft}, indent=1))


if __name__ == "__main__":
    main()
