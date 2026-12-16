# Known issue: concurrent movements started together do not end together

Status: open (found Dec 13, 2026 on the E.T. benchmark). Not fixed in the code.

## Summary

When the director writes several movements that start on the same trigger ("push in **and** boom down,
**then** hold"), the timeline gives each movement its own length. Only the movement that the next action is
attached to ends where that next action starts. The other members of the group keep running to the end of their
own window, often the whole shot, underneath the next action.

The camera is then asked to do two incompatible things at once, for example "hold still" (Static holds
position, rotation and lens) while "push in" is still active. The optimizer settles the conflict silently, and
the shot no longer has the structure the caption describes.

## Where it happens

`src/timeline/timing.ts`, `scheduleActions()` and `sequentialDepths()`:

- An action with no explicit `movement.duration` gets
  `duration = (windowEnd - start) / (1 + depth)`, where `depth` counts only the chain of actions that depend on
  **this** action's end (`relativeTime` with reference `end`, or an event's `after`).
- Two actions with the same trigger therefore get different lengths whenever only one of them has a successor.
  The one without a successor keeps the whole window.

## Examples (E.T. test list, full caption, mixed split)

The timeline windows below are from `shots/<shot>/timeline.json` (v17 drafts, pinned start).

| Sample | Caption (short) | Timeline we produce | E.T. labels |
| --- | --- | --- | --- |
| `2015_fIh6HDeXKGY_00000_00004` | moves closer with a boom bottom, then remains static | pedestalDown 0.00–2.84 s, **dollyIn 0.00–5.68 s**, Static 2.84–5.68 s | boom_bottom 0–3.6 s, static 3.6–5.7 s |
| `2015_kS9NLX0pFVs_00014_00000` | boom bottom pull-out, then holds the boom bottom, then trucks left and pushes in with a boom top | pedestalDown 0.00–1.29 s, **dollyOut 0.00–3.88 s**, Static 1.29–2.59 s, truck/push/boom up 2.59–3.88 s | boom_bottom + pull_out 0–1.2 s, boom_bottom 1.2–2.4 s, truck/boom/push 2.4–3.9 s |
| `2017_08zyIFMP-LE_00003_00000` | follows with a boom top and a push-in, then static, then follows lower with a boom bottom and pull-out | dollyIn 0.00–2.49 s, **follow 0.00–7.48 s, pedestalUp 0.00–7.48 s**, Static 2.49–4.99 s, ... | boom_top + push_in 0–2.8 s, static 2.8–6.1 s, boom_bottom + pull_out 6.1–7.5 s |
| `sHqb` (debug set, earlier) | push in, then boom down with a push-in | the boom keeps running after its paired push-in ends | – |

In every case the intended structure is "the whole group ends, then the next part starts", and that is also
exactly E.T.'s structure.

## Impact

- With the current code, such shots score only partially (about 0.3–0.4 frame accuracy in the three examples):
  the overlapping moves and the hold fight each other.
- An experimental contradiction check (a Static overlapping a movement is reported to the timing repair instead
  of being resolved silently; branch/zip `timing_contradiction_direction`, not merged) turns all three into
  failures, because the overlap is real. The repair cannot fix it: the overlap comes from the scheduler, not from
  the director's anchors.
- The same scheduling also affects `2016_204zPTniPrU_00011_00000` after a timing repair (a hold at 2.36 s inside
  a truck scheduled 1.84–2.80 s).

## Proposed fixes (to decide)

1. **A Static ends every movement still running when it starts.** Static means position, rotation and lens are
   held, so it cannot coexist with motion. A movement that started before the Static ends at the Static's start.
   A movement that would get no time at all (the Static starts at or before it) is a real contradiction: report it
   to the timing repair, and fail honestly if unresolved. This fixes the three examples above without touching
   other plans. Risk: "pans throughout while pushing in, then holds" also cuts the pan, which is correct because
   the camera holds.
2. **Same-trigger stage length.** Actions that start on the same trigger form a stage, and a successor of any
   member ends the whole stage. More general (it also covers the `sHqb` case without a Static), but it would cut
   genuinely continuous actions ("pans left **throughout** while it trucks, then pushes in"). It needs either a
   way for the director to mark "throughout" actions (explicit duration, or a separate section), or a check over
   real drafts first: `scripts/et/check_concurrent_stages.py` lists same-trigger stages whose members get
   different lengths, for classifying them as continuous or staged.
3. Director-side only (have the director give the whole group the same successor): not recommended, because
   the scheduler would still be wrong for any draft that omits it.

Option 1 is the smallest change with a clear definition. Option 2 needs the classification of real stages first.

## How to reproduce

```bash
# timeline of one example (any shot run with the current code)
S=$E/scenes-fit/video/et_2015_fIh6HDeXKGY_00000_00004/shots/ours-pinned-caption-v17AM
python3 -c "
import json; t=json.load(open('$S/timeline.json'))
for c in [c for s in t['sections'] for c in s.get('constraints',[])]:
    lf=c.get('lossFunction')
    if lf and lf.get('type')!='minPath': print(lf.get('sourceActionId'), lf['type'], c['startTime'], c['endTime'])"

# all same-trigger stages with unequal member lengths in a run's drafts
python3 scripts/et/check_concurrent_stages.py --help
```

A unit test for the fix should build a plan with `dollyIn` and `pedestalDown` at `absoluteTime 0`, a Static at
`relativeTime end of pedestalDown`, call `resolveActionTimings()`, and expect `dollyIn.endTime` to equal the
Static's `startTime`.
